"""Temporary chats: everything a chat writes goes into one folder that closing deletes.

The session id itself says that a chat is temporary. No caller has to pass a
flag along, so no later answer can store something by accident.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Iterable

PREFIX = "ses_tmp"
_ID = re.compile(r"ses_tmp[A-Za-z0-9_-]{4,80}")
_FILES = "copies.json"


def is_temporary(session_id: Any) -> bool:
    return bool(_ID.fullmatch(str(session_id or "")))


def folder(ws: Any, session_id: str) -> Path:
    if not is_temporary(session_id):
        raise ValueError(f"not a temporary chat: {session_id!r}")
    return Path(ws.relay_state) / "temporary" / str(session_id)


def traces(ws: Any, session_id: str) -> Path:
    """Where the messages of this chat are, for temporary and normal chats."""
    return folder(ws, session_id) / "traces" if is_temporary(session_id) else Path(ws.traces)


def environment(ws: Any, session_id: str) -> dict[str, str]:
    """What the process of one answer needs so that it writes nowhere else."""
    root = folder(ws, session_id)
    (root / "traces").mkdir(parents=True, exist_ok=True)
    return {
        "AGENTS_TEMPORARY": "1",
        "AGENTS_TRACES_DIR": str(root / "traces"),
        "AGENTS_STORE_DB": str(root / "store.db"),
        "AGENTS_TRACE_SYNC_SCOPE": "none",
    }


def _copies(root: Path) -> list[str]:
    try:
        rows = json.loads((root / _FILES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(row) for row in rows] if isinstance(rows, list) else []


def note_copies(ws: Any, session_id: str, paths: Iterable[str | Path]) -> None:
    """Remember copies made outside the folder, so closing removes them too."""
    root = folder(ws, session_id)
    rows = list(dict.fromkeys([*_copies(root), *(str(path) for path in paths)]))
    if rows:
        root.mkdir(parents=True, exist_ok=True)
        (root / _FILES).write_text(json.dumps(rows), encoding="utf-8")


def close(ws: Any, session_id: str) -> bool:
    """Delete everything this chat wrote. True when there was something."""
    root = folder(ws, session_id)
    found = root.is_dir()
    for name in _copies(root):
        Path(name).unlink(missing_ok=True)
    for meta in (Path(ws.relay_state) / "runs").glob("*/meta.json"):
        try:
            mine = json.loads(meta.read_text(encoding="utf-8")).get("session_id") == session_id
        except (OSError, ValueError, AttributeError):
            continue
        if mine:
            found = True
            shutil.rmtree(meta.parent, ignore_errors=True)
    shutil.rmtree(root, ignore_errors=True)
    return found


def _last_write(root: Path) -> float:
    times = [root.stat().st_mtime]
    for base, _dirs, names in os.walk(root):
        for name in names:
            try:
                times.append((Path(base) / name).stat().st_mtime)
            except OSError:
                continue
    return max(times)


def sweep(ws: Any, *, idle_hours: float = 24) -> list[str]:
    """Close chats nobody closed, for example after a crash of the browser."""
    base = Path(ws.relay_state) / "temporary"
    gone: list[str] = []
    for root in sorted(base.iterdir()) if base.is_dir() else []:
        if is_temporary(root.name) and _last_write(root) < time.time() - idle_hours * 3600:
            close(ws, root.name)
            gone.append(root.name)
    return gone
