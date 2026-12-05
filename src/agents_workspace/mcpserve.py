"""Stdlib MCP stdio server — zero-dependency subset of the FastMCP surface.

Implements the MCP server side over stdio with nothing but the Python
standard library: newline-delimited JSON-RPC 2.0 (the current MCP stdio
framing) with Content-Length header framing tolerated on read for older
clients. Covered surface: ``initialize``, ``notifications/initialized``,
``ping``, ``tools/list``, ``tools/call``. Everything else gets a JSON-RPC
``-32601``; malformed frames are logged to stderr (stdout is protocol).

Tools are plain python functions. The input schema is derived from the
signature exactly like FastMCP does it: type hints map to JSON Schema
types, parameters without defaults are required, the docstring becomes
the tool description. Return values shape into MCP content blocks:

- ``str``                     -> one text block
- ``Image``                   -> one base64 image block
- ``list``/``tuple`` of those -> one block per item
- anything else               -> JSON-encoded text block
- exceptions                  -> ``isError: true`` result, never a crash

Usage mirrors the FastMCP idioms the suite already uses::

    from agents_workspace.mcpserve import MCPServer

    mcp = MCPServer("my-server", instructions="…")

    @mcp.tool()
    def search(query: str, limit: int = 10) -> str:
        '''Search things.'''
        …

    mcp.run()  # stdio loop
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import sys
import threading
import typing
from typing import Any, BinaryIO, Callable

PROTOCOL_VERSION = "2024-11-05"

_TYPE_MAP = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
    tuple: "array",
    bytes: "string",
}


class Image:
    """FastMCP-compatible image return value."""

    def __init__(self, data: bytes, format: str = "png") -> None:
        self.data = data
        self.format = format

    def to_block(self) -> dict[str, Any]:
        return {
            "type": "image",
            "data": base64.b64encode(self.data).decode("ascii"),
            "mimeType": f"image/{self.format}",
        }


def _json_type(annotation: Any) -> dict[str, Any]:
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}
    origin = typing.get_origin(annotation)
    import types as _types
    if origin is typing.Union or origin is getattr(_types, "UnionType", None):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _json_type(args[0])
        return {}
    if origin in (list, tuple):
        return {"type": "array"}
    if origin is dict:
        return {"type": "object"}
    if isinstance(annotation, type) and annotation in _TYPE_MAP:
        return {"type": _TYPE_MAP[annotation]}
    return {}


def schema_from_callable(fn: Callable[..., Any]) -> dict[str, Any]:
    """Derive the MCP inputSchema for a tool function from its signature."""
    try:
        sig = inspect.signature(fn)
        hints = typing.get_type_hints(fn)
    except Exception:
        return {"type": "object", "properties": {}}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if name.startswith("_"):
            continue
        schema = _json_type(hints.get(name, param.annotation))
        if param.default is not inspect.Parameter.empty:
            schema = dict(schema)
            try:
                json.dumps(param.default)
                schema["default"] = param.default
            except (TypeError, ValueError):
                pass
        else:
            required.append(name)
        properties[name] = schema
    out: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        out["required"] = required
    return out


def description_of(fn: Callable[..., Any]) -> str:
    doc = inspect.getdoc(fn) or ""
    return doc.strip()


def _coerce_blocks(result: Any) -> list[dict[str, Any]]:
    if result is None:
        return [{"type": "text", "text": ""}]
    if isinstance(result, Image):
        return [result.to_block()]
    if hasattr(result, "to_block") and callable(result.to_block):
        return [result.to_block()]
    if isinstance(result, str):
        return [{"type": "text", "text": result}]
    if isinstance(result, (list, tuple)):
        blocks: list[dict[str, Any]] = []
        for item in result:
            blocks.extend(_coerce_blocks(item))
        return blocks or [{"type": "text", "text": ""}]
    if isinstance(result, dict) and result.get("type") in ("text", "image", "resource", "audio"):
        return [result]
    return [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}]


def encode_message(message: dict[str, Any]) -> bytes:
    """One newline-terminated JSON-RPC frame (MCP stdio framing)."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def read_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one JSON-RPC message. Accepts newline framing and
    Content-Length header framing. Returns None on clean EOF."""
    first = stream.readline()
    if not first:
        return None
    stripped = first.strip()
    if not stripped:
        return read_message(stream)
    if stripped.lower().startswith(b"content-length:"):
        try:
            length = int(stripped.split(b":", 1)[1].strip())
        except ValueError:
            print("[!] mcpserve: bad Content-Length header", file=sys.stderr)
            return read_message(stream)
        # consume the blank line separating headers from the body
        while True:
            line = stream.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
        body = stream.read(length)
        if len(body) < length:
            return None
        try:
            msg = json.loads(body)
        except json.JSONDecodeError:
            print("[!] mcpserve: undecodable header-framed body", file=sys.stderr)
            return read_message(stream)
        return msg if isinstance(msg, dict) else read_message(stream)
    try:
        msg = json.loads(stripped)
    except json.JSONDecodeError:
        print("[!] mcpserve: undecodable newline frame", file=sys.stderr)
        return read_message(stream)
    return msg if isinstance(msg, dict) else None


class ToolRow:
    """FastMCP-shaped tool object: mutable .fn so interceptors like
    agents_traces.auto_trace_mcp can wrap tool callables in place."""

    def __init__(self, fn: Callable[..., Any], description: str, input_schema: dict[str, Any],
                 name: str = "") -> None:
        self.fn = fn
        self.name = name or getattr(fn, "__name__", "")
        self.description = description
        self.inputSchema = input_schema


class _ToolManager:
    """FastMCP internals compat: exposes ._tools for suite interceptors."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolRow] = {}

    def get_tool(self, name: str) -> ToolRow | None:
        return self._tools.get(name)

    def list_tools(self) -> list[ToolRow]:
        return [self._tools[name] for name in sorted(self._tools)]


class MCPServer:
    """Minimal MCP stdio server with a FastMCP-shaped registration API."""

    def __init__(self, name: str, instructions: str = "", version: str = "0.0.0") -> None:
        self.name = name
        self.instructions = instructions
        self.version = version
        self._tool_manager = _ToolManager()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

    @property
    def _tools(self) -> dict[str, ToolRow]:
        return self._tool_manager._tools

    @property
    def _mcp_server(self) -> "MCPServer":
        """FastMCP compat shim: suite code pokes ``server._mcp_server.instructions``
        to refresh instructions before serving. Here that is just self."""
        return self

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """One persistent event loop in a daemon thread for the server's life.

        Async tools run there via run_coroutine_threadsafe so loop-bound state
        (e.g. agents-browser's CDP websocket client) survives across calls —
        asyncio.run per call would close the loop and kill that state."""
        if self._loop is None or self._loop.is_closed():
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=loop.run_forever, daemon=True, name="mcpserve-loop")
            thread.start()
            self._loop = loop
            self._loop_thread = thread
        return self._loop

    def _run_async(self, awaitable: Any) -> Any:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(awaitable, loop)
        return future.result()

    # -- registration ----------------------------------------------------

    def add_tool(self, fn: Callable[..., Any], name: str | None = None,
                 description: str | None = None) -> Callable[..., Any]:
        tool_name = (name or getattr(fn, "__name__", "")).strip()
        if not tool_name:
            raise ValueError("tool needs a name")
        self._tools[tool_name] = ToolRow(
            fn=fn,
            description=(description if description is not None else description_of(fn)),
            input_schema=schema_from_callable(fn),
            name=tool_name,
        )
        return fn

    def tool(self, name: str | None = None, description: str | None = None,
             **_ignored: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """FastMCP-style decorator: ``@mcp.tool()``. Returns the original
        function unchanged (FastMCP semantics) — registration wrappers must
        not leak into module-level callables, even when add_tool is patched."""
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.add_tool(fn, name=name, description=description)
            return fn
        return decorator

    # -- protocol ---------------------------------------------------------

    def _initialize_result(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "").strip()
        result: dict[str, Any] = {
            "protocolVersion": requested or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": self.version},
        }
        if self.instructions:
            result["instructions"] = self.instructions
        return result

    def _list_tools(self) -> dict[str, Any]:
        tools = [
            {
                "name": name,
                "description": row.description,
                "inputSchema": row.inputSchema,
            }
            for name, row in sorted(self._tools.items())
        ]
        return {"tools": tools}

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        row = self._tools.get(name)
        if row is None:
            raise KeyError(f"unknown tool: {name}")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        result = row.fn(**arguments)
        if inspect.isawaitable(result):
            result = self._run_async(result)
        return {"content": _coerce_blocks(result), "isError": False}

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """One JSON-RPC message in, one response out (None for notifications)."""
        method = str(message.get("method") or "")
        msg_id = message.get("id")
        is_notification = "id" not in message
        if method.startswith("notifications/"):
            return None
        if is_notification:
            return None

        def respond(result: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}

        def fail(code: int, text: str) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": text}}

        try:
            if method == "initialize":
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                return respond(self._initialize_result(params))
            if method == "ping":
                return respond({})
            if method == "tools/list":
                return respond(self._list_tools())
            if method == "tools/call":
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                try:
                    return respond(self._call_tool(params))
                except KeyError as exc:
                    return fail(-32602, str(exc).strip("'"))
                except Exception as exc:  # tool failure is a result, not a crash
                    return respond({
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                        "isError": True,
                    })
            return fail(-32601, f"method not found: {method}")
        except Exception as exc:
            return fail(-32603, f"{type(exc).__name__}: {exc}")

    # -- serving ----------------------------------------------------------

    def serve(self, instream: BinaryIO | None = None, outstream: BinaryIO | None = None) -> int:
        """Blocking stdio loop. Returns 0 on clean EOF."""
        src = instream if instream is not None else sys.stdin.buffer
        dst = outstream if outstream is not None else sys.stdout.buffer
        while True:
            try:
                message = read_message(src)
            except Exception as exc:
                print(f"[!] mcpserve: frame read failed: {exc}", file=sys.stderr)
                continue
            if message is None:
                return 0
            response = self.handle(message)
            if response is not None:
                try:
                    dst.write(encode_message(response))
                    dst.flush()
                except (BrokenPipeError, OSError):
                    return 0

    def run(self, **_ignored: Any) -> int:
        """FastMCP-compatible entry: ``mcp.run()``."""
        return self.serve()


def main_demo() -> int:  # pragma: no cover - manual smoke surface
    server = MCPServer("mcpserve-demo", version="0.0.0")

    @server.tool()
    def echo(text: str) -> str:
        """Echo the input text."""
        return text

    return server.run()
