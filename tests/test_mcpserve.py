"""agents_workspace.mcpserve tests: schema derivation, protocol, framing, e2e."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agents_workspace.mcpserve import (  # noqa: E402
    Image,
    MCPServer,
    encode_message,
    read_message,
    schema_from_callable,
)


def make_server() -> MCPServer:
    server = MCPServer("test-server", instructions="test instructions", version="1.2.3")

    @server.tool()
    def echo(text: str) -> str:
        """Echo the input text."""
        return text

    @server.tool()
    def add(a: int, b: int = 5) -> str:
        """Add two numbers."""
        return str(a + b)

    @server.tool()
    def shot() -> Image:
        """Return a fake screenshot."""
        return Image(data=b"\x89PNG-fake", format="png")

    @server.tool()
    def boom() -> str:
        """Always fails."""
        raise RuntimeError("kaboom")

    @server.tool()
    def slowish() -> str:
        """Async tool."""

        async def _inner() -> str:
            return "async-result"

        return _inner()

    return server


class TestSchema(unittest.TestCase):
    def test_type_hints_and_required(self):
        def fn(query: str, limit: int = 10, flag: bool = False) -> str:
            return ""

        schema = schema_from_callable(fn)
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["properties"]["query"], {"type": "string"})
        self.assertEqual(schema["properties"]["limit"]["type"], "integer")
        self.assertEqual(schema["properties"]["limit"]["default"], 10)
        self.assertEqual(schema["properties"]["flag"]["type"], "boolean")
        self.assertEqual(schema["required"], ["query"])

    def test_optional_unwrapped(self):
        def fn(maybe: str | None = None) -> str:
            return ""

        schema = schema_from_callable(fn)
        self.assertEqual(schema["properties"]["maybe"]["type"], "string")
        self.assertNotIn("required", schema)

    def test_private_and_varargs_skipped(self):
        def fn(_hidden: str, *args: str, **kwargs: str) -> str:
            return ""

        schema = schema_from_callable(fn)
        self.assertEqual(schema["properties"], {})


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.server = make_server()

    def rpc(self, method: str, params: dict | None = None, msg_id: int = 1) -> dict:
        return self.server.handle({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})

    def test_initialize_echoes_version_and_instructions(self):
        res = self.rpc("initialize", {"protocolVersion": "2025-06-18", "clientInfo": {}})
        result = res["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "test-server")
        self.assertEqual(result["instructions"], "test instructions")
        self.assertIn("tools", result["capabilities"])

    def test_initialize_default_version(self):
        res = self.rpc("initialize")
        self.assertEqual(res["result"]["protocolVersion"], "2024-11-05")

    def test_tools_list_sorted_with_schemas(self):
        res = self.rpc("tools/list")
        tools = {t["name"]: t for t in res["result"]["tools"]}
        self.assertIn("echo", tools)
        self.assertEqual(tools["echo"]["description"], "Echo the input text.")
        self.assertEqual(tools["echo"]["inputSchema"]["required"], ["text"])
        self.assertEqual(tools["add"]["inputSchema"]["properties"]["b"]["default"], 5)

    def test_call_success(self):
        res = self.rpc("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
        self.assertFalse(res["result"]["isError"])
        self.assertEqual(res["result"]["content"], [{"type": "text", "text": "hi"}])

    def test_call_defaults_applied(self):
        res = self.rpc("tools/call", {"name": "add", "arguments": {"a": 3}})
        self.assertEqual(res["result"]["content"][0]["text"], "8")

    def test_call_error_is_iserror_result(self):
        res = self.rpc("tools/call", {"name": "boom"})
        self.assertTrue(res["result"]["isError"])
        self.assertIn("kaboom", res["result"]["content"][0]["text"])

    def test_call_unknown_tool_is_error_response(self):
        res = self.rpc("tools/call", {"name": "nope"})
        self.assertEqual(res["error"]["code"], -32602)

    def test_image_block_base64(self):
        res = self.rpc("tools/call", {"name": "shot"})
        block = res["result"]["content"][0]
        self.assertEqual(block["type"], "image")
        self.assertEqual(block["mimeType"], "image/png")
        import base64
        self.assertEqual(base64.b64decode(block["data"]), b"\x89PNG-fake")

    def test_async_tool_result_awaited(self):
        res = self.rpc("tools/call", {"name": "slowish"})
        self.assertEqual(res["result"]["content"][0]["text"], "async-result")

    def test_async_tools_share_one_persistent_loop(self):
        """Loop-bound state (CDP websockets etc.) must survive across calls —
        regression guard against asyncio.run-per-call."""
        server = MCPServer("loop-check")

        @server.tool()
        def loop_id() -> str:
            async def _inner() -> str:
                import asyncio
                return str(id(asyncio.get_running_loop()))
            return _inner()

        first = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "loop_id", "arguments": {}}})
        second = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": "loop_id", "arguments": {}}})
        a = first["result"]["content"][0]["text"]
        b = second["result"]["content"][0]["text"]
        self.assertEqual(a, b)
        self.assertNotEqual(a, "")

    def test_tool_manager_fn_mutation_intercepts_dispatch(self):
        """agents_traces.auto_trace_mcp shape: _tool_manager._tools rows with
        mutable .fn must affect dispatch — interceptor compat regression guard."""
        manager = getattr(self.server, "_tool_manager", None)
        self.assertIsNotNone(manager)
        row = manager._tools["echo"]
        original = row.fn

        def traced(*a, **kw):
            return "traced:" + original(*a, **kw)

        row.fn = traced
        res = self.rpc("tools/call", {"name": "echo", "arguments": {"text": "x"}})
        self.assertEqual(res["result"]["content"][0]["text"], "traced:x")

    def test_mcp_server_compat_shim(self):
        """memory-style refresh_instructions pokes server._mcp_server.instructions."""
        low = getattr(self.server, "_mcp_server", None)
        self.assertIsNotNone(low)
        self.assertTrue(hasattr(low, "instructions"))
        low.instructions = "refreshed"
        res = self.rpc("initialize")
        self.assertEqual(res["result"]["instructions"], "refreshed")

    def test_unknown_method(self):
        res = self.rpc("resources/list")
        self.assertEqual(res["error"]["code"], -32601)

    def test_ping(self):
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_notifications_no_response(self):
        for method in ("notifications/initialized", "notifications/cancelled"):
            out = self.server.handle({"jsonrpc": "2.0", "method": method})
            self.assertIsNone(out)


class TestFraming(unittest.TestCase):
    def test_newline_roundtrip(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        frame = encode_message(msg)
        self.assertTrue(frame.endswith(b"\n"))
        self.assertNotIn(b"\n", frame[:-1])
        out = read_message(io.BytesIO(frame))
        self.assertEqual(out, msg)

    def test_content_length_framing_accepted(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode()
        wire = b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        out = read_message(io.BytesIO(wire))
        self.assertEqual(out["method"], "ping")

    def test_eof_returns_none(self):
        self.assertIsNone(read_message(io.BytesIO(b"")))

    def test_garbage_frame_skipped_not_crash(self):
        good = encode_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        wire = b"this is not json\n" + good
        out = read_message(io.BytesIO(wire))
        self.assertIsNotNone(out)
        self.assertEqual(out["method"], "ping")


class TestEndToEnd(unittest.TestCase):
    def test_subprocess_roundtrip(self):
        """Real stdio server in a child process: initialize + list + call."""
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        server_script = (
            "import sys\n"
            f"sys.path.insert(0, {src_dir!r})\n"
            "from agents_workspace.mcpserve import MCPServer\n"
            "mcp = MCPServer('e2e', version='0.1')\n"
            "@mcp.tool()\n"
            "def echo(text: str) -> str:\n"
            "    '''Echo.'''\n"
            "    return text\n"
            "mcp.run()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", server_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(proc.kill)

        def send(obj: dict) -> None:
            assert proc.stdin is not None
            proc.stdin.write(encode_message(obj))
            proc.stdin.flush()

        def recv() -> dict:
            assert proc.stdout is not None
            line = proc.stdout.readline()
            self.assertTrue(line, "server closed stdout unexpectedly")
            return json.loads(line)

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
        init = recv()
        self.assertEqual(init["result"]["serverInfo"]["name"], "e2e")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = recv()
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(names, ["echo"])
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "wire-ok"}}})
        called = recv()
        self.assertEqual(called["result"]["content"][0]["text"], "wire-ok")
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=10)
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
