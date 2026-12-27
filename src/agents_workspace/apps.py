"""Give other agent apps on this computer the tools of the suite, or take them back.

Every app keeps its MCP servers in a settings file of its own. Only the
entries of the suite are written or removed there. Other servers, settings,
comments and formatting stay as they are.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

# name -> arguments after ``python -m``
TOOLS: dict[str, tuple[str, ...]] = {
    "agents-memory": ("agents_memory.mcp_server",),
    "agents-browser": ("agents_browser", "serve"),
    "agents-calendar": ("agents_calendar", "serve"),
    "agents-traces": ("agents_traces", "serve"),
    "agents-design": ("agents_design.mcp.server",),
}


@dataclass(frozen=True)
class App:
    id: str
    name: str
    path: Path
    key: str = "mcpServers"

    @property
    def installed(self) -> bool:
        # A settings file directly in the home folder proves the app itself.
        return self.path.is_file() or (
            self.path.parent != Path.home() and self.path.parent.is_dir())


def known_apps() -> list[App]:
    home = Path.home()
    if sys.platform == "win32":
        config = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        zed = config / "Zed"
    elif sys.platform == "darwin":
        config = home / "Library" / "Application Support"
        zed = home / ".config" / "zed"
    else:
        config = home / ".config"
        zed = config / "zed"
    extensions = config / "Code" / "User" / "globalStorage"
    return [
        App("claude-code", "Claude Code", home / ".claude.json"),
        App("claude-desktop", "Claude Desktop",
            config / "Claude" / "claude_desktop_config.json"),
        App("cline", "Cline", extensions / "saoudrizwan.claude-dev" / "settings"
            / "cline_mcp_settings.json"),
        App("codex", "Codex", home / ".codex" / "config.toml", "mcp_servers"),
        App("cursor", "Cursor", home / ".cursor" / "mcp.json"),
        App("gemini", "Gemini CLI", home / ".gemini" / "settings.json"),
        App("antigravity", "Antigravity",
            home / ".gemini" / "config" / "mcp_config.json"),
        App("roo", "Roo Code", extensions / "rooveterinaryinc.roo-cline" / "settings"
            / "mcp_settings.json"),
        App("vscode", "VS Code", config / "Code" / "User" / "mcp.json", "servers"),
        App("windsurf", "Windsurf",
            home / ".codeium" / "windsurf" / "mcp_config.json"),
        App("zed", "Zed", zed / "settings.json", "context_servers"),
    ]


def tool_entries() -> dict[str, dict]:
    """The servers of the suite that this Python can start."""
    return {name: {"command": sys.executable, "args": ["-m", *args]}
            for name, args in TOOLS.items() if find_spec(args[0].split(".")[0])}


def list_apps() -> list[dict]:
    """Installed apps and which tools of the suite each one has."""
    rows = []
    for app in known_apps():
        if not app.installed:
            continue
        row = {"id": app.id, "name": app.name, "tools": [], "error": ""}
        try:
            row["tools"] = sorted(set(_servers(app, _read(app.path))) & set(TOOLS))
        except ValueError as exc:
            row["error"] = str(exc)
        row["connected"] = bool(row["tools"])
        rows.append(row)
    return rows


def set_connected(app_id: str, connected: bool,
                  tools: tuple[str, ...] = tuple(TOOLS)) -> list[dict]:
    """Add or remove the suite's tools in one app, or in ``all`` apps.

    A package that registers only itself names itself in ``tools``.

    One unreadable settings file does not stop the others; its row carries
    the error. The file itself is left alone then.
    """
    chosen = [a for a in known_apps() if a.installed and app_id in (a.id, "all")]
    if not chosen:
        raise KeyError(f"no such agent app on this computer: {app_id}")
    entries = tool_entries() if connected else {}
    changes = {name: entries.get(name) for name in tools}
    failed = {}
    for app in chosen:
        try:
            _write(app, changes)
        except (OSError, ValueError) as exc:
            failed[app.id] = str(exc)
    ids = {a.id for a in chosen}
    return [{**row, "error": failed.get(row["id"], row["error"])}
            for row in list_apps() if row["id"] in ids]


def _write(app: App, changes: dict[str, dict | None]) -> None:
    before = text = _read(app.path)
    edit = _edit_toml if app.path.suffix == ".toml" else _edit_json
    for name, entry in changes.items():
        if entry or name in _servers(app, text):
            text = edit(text, app.key, name, entry)
    _servers(app, text)  # never store something the app cannot read
    if text == before:
        return
    path = app.path.resolve()  # keep a linked settings file linked
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        tmp.chmod(path.stat().st_mode & 0o777)
    tmp.replace(path)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _servers(app: App, text: str) -> dict:
    try:
        if app.path.suffix == ".toml":
            try:
                import tomllib
            except ModuleNotFoundError as exc:
                raise ValueError("needs Python 3.11 or newer") from exc

            data = tomllib.loads(text)
        else:
            data = json.loads(_plain(text)) if text.strip() else {}
    except ValueError as exc:
        raise ValueError(f"{app.path.name} is not readable: {exc}") from exc
    servers = data.get(app.key, {}) if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise ValueError(f"{app.path.name}: {app.key} is not a table of servers")
    return servers


# --- TOML: one table per server -------------------------------------------------

def _edit_toml(text: str, key: str, name: str, entry: dict | None) -> str:
    # The table, its sub tables, and everything up to the next other table.
    table = rf'{re.escape(key)}\."?{re.escape(name)}"?'
    text = re.sub(rf"(?m)^\[{table}(?:\.[^\]\n]*)?\][^\n]*\n(?:(?!\[)[^\n]*(?:\n|\Z))*",
                  "", text)
    if entry is None:
        return text
    head = text.rstrip("\n") + "\n\n" if text.strip() else ""
    return (f"{head}[{key}.{name}]\ncommand = {json.dumps(entry['command'])}\n"
            f"args = {json.dumps(entry['args'])}\n")


# --- JSON with comments: change one value, keep the rest of the text ------------

_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/|[{}\[\],:]|[^\s{}\[\],:"/]+',
                    re.S)


def _tokens(text: str) -> list[tuple[str, int, int]]:
    return [(m.group(), m.start(), m.end()) for m in _TOKEN.finditer(text)
            if not m.group().startswith(("//", "/*"))]


def _plain(text: str) -> str:
    """``text`` without comments and without commas before a closing bracket."""
    words = [t for t, _s, _e in _tokens(text)]
    return " ".join(w for i, w in enumerate(words)
                    if not (w == "," and words[i + 1:i + 2] in (["}"], ["]"])))


def _members(text: str, start: int) -> tuple[list[tuple[str, int, int, int]], int]:
    """Members of the object at ``start`` as (key, key start, value start,
    value end), and the position of its closing brace."""
    out, depth, key, key_at, value_at, last = [], 0, None, 0, None, 0
    for word, s, e in _tokens(text):
        if s < start:
            continue
        if depth == 1 and word in (",", "}"):
            if key is not None and value_at is not None:
                out.append((key, key_at, value_at, last))
            key = value_at = None
            if word == "}":
                return out, s
            continue
        if depth == 1 and key is None:
            key, key_at = json.loads(word), s
        elif depth == 1 and value_at is None and word != ":":
            value_at = s
        depth += (word in "{[") - (word in "}]")
        last = e
    raise ValueError("unclosed object")


def _edit_json(text: str, key: str, name: str, entry: dict | None) -> str:
    if not text.strip():
        text = "{}\n"
    root = _tokens(text)[0][1]
    top, _end = _members(text, root)
    found = next((m for m in top if m[0] == key), None)
    if found is None:
        if entry is None:
            return text
        return _put(text, root, key, {name: entry}, 1)
    if entry is None:
        return _drop(text, found[2], name)
    return _put(text, found[2], name, entry, 2)


def _put(text: str, at: int, name: str, value: dict, depth: int) -> str:
    members, end = _members(text, at)
    pad = "  " * depth
    body = json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n" + pad)
    for key, _key_at, start, stop in members:
        if key == name:
            if json.loads(_plain(text[start:stop])) == value:
                return text
            return text[:start] + body + text[stop:]
    item = f"\n{pad}{json.dumps(name)}: {body}"
    if members:
        return text[:at + 1] + item + "," + text[at + 1:]
    return text[:at + 1] + item + "\n" + "  " * (depth - 1) + text[end:]


def _drop(text: str, at: int, name: str) -> str:
    members, _end = _members(text, at)
    for i, (key, start, _value, stop) in enumerate(members):
        if key != name:
            continue
        if i + 1 < len(members):
            return text[:start] + text[members[i + 1][1]:]
        # The last member takes the comma before it along.
        return text[:members[i - 1][3] if i else at + 1] + text[stop:]
    return text
