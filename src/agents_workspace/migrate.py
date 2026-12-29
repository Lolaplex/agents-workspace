"""One-shot host migration: legacy ``~/.agents`` layout -> Host/Workspace.

Planner is pure; executor takes a lock, moves entries, and appends one JSON
log per run under ``<host>/logs/``. ``--rollback <log>`` reverses it.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

from .fileoverlay import is_projection_part
from .workspace import DIR_DOMAINS, INFRA_SECRET_KEYS, Host, Workspace, _read_meta, default_host_dir

# Legacy entries that belong to a workspace's data tree.
_WS_FILES = (
    "calendar.json",
    "store.db",
    "workspace.json",
    ".tombstones.json",
    "sync_config.json",
)

# Legacy entries that stay on (or move to) host infrastructure.
# "archive"/"conflicts" are produced by migration runs themselves; listing
# them here keeps later runs from sweeping them into a workspace.
_HOST_DIRS = ("keys", "secrets", "run", "cache", "logs", "clients", "browser",
              "providers", "mcp", "archive", "conflicts", "users")
_HOST_FILES = (
    "agents.json",
    "host_paths.json",
    "users.json",
    "identity.json",
    "mcp.json",
    "voice.json",
    "known-dids.jsonl",
    "approval-allowlist.json",
    # root injection targets stay host-level (NAMING C62)
    "AGENTS.md",
    "CLAUDE.md",
)
# Legacy browser/chromium profile dirs stay host-level (they are profiles,
# not the new <ws>/browser artifacts domain).
_PROFILE_PREFIXES = ("browser-", "browser_", "chromium")
# Legacy dirs that move under a host dir instead of staying top-level.
_HOST_DIR_REMAP = {"repl": "clients", "voice_inbox": "run"}
# Legacy dirs that merge into a workspace domain (old aliases for the domain).
_WS_DIR_REMAP = {"harness-content": "content"}
# Legacy host files that move into a host subdir.
_HOST_FILE_REMAP = {
    "mcp-tools-cache.json": "cache",
}
# Host files whose destination may already exist and which are regenerable;
# a stale legacy copy is deleted rather than merged or flagged.
_REGENERABLE = {"mcp-tools-cache.json"}

_EXT_WS_GLOBS = (".agents-workspaces", ".agents-relay", ".client", ".klanker")

# Names that mark disposable or archivable leftovers at the host root.
_ARCHIVE_MARK = ".bak-"        # memory.bak-<ts>, rules.bak-<tag>, ...
_STALE_EMPTY_DIRS = ("workspace",)  # pre-workspaces/ singular leftover

# User-split migration (migrate --user-split): user-plane artifacts move
# from a workspace into <host>/users/<uid>/. Everything NOT listed here —
# traces/, personas/, store.db, memory/projection/, .index/, sync state —
# is workspace-scoped and stays put.
_USER_SPLIT_MEMORY_ENTRIES = (
    "USER.md", "PROJECTS.md", "scan.json", "chats-index.md", "ingest.json",
    "active_skills.json", "LAYOUT.md", "concepts", "entities", "workflows",
    "notes", "projects", "staging", "orphans", "rituals", "ingest",
)
_USER_SPLIT_WS_DIRS = ("rules", "skills")
_USER_SPLIT_WS_FILES = ("calendar.json",)


@dataclass
class Move:
    src: Path
    dst: Path
    kind: str  # "ws" | "host" | "external" | "delete" | "merge-*"
               # executor-generated: "merge" (leaf) | "conflict" (quarantined)
    # populated during execution for merge-* kinds (enables exact rollback)
    merge_src_backup: str = ""
    merge_backup: str = ""
    merge_had_dst: bool = True
    extra_dst: str = ""
    extra_backup: str = ""
    extra_had_dst: bool = True

    def to_dict(self) -> dict:
        d = {"src": str(self.src), "dst": str(self.dst), "kind": self.kind}
        if self.kind.startswith("merge-"):
            d["merge_src_backup"] = self.merge_src_backup
            d["merge_backup"] = self.merge_backup
            d["merge_had_dst"] = self.merge_had_dst
        if self.extra_dst:
            d["extra_dst"] = self.extra_dst
            d["extra_backup"] = self.extra_backup
            d["extra_had_dst"] = self.extra_had_dst
        return d


def _safe_json_dict(raw: str) -> dict:
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _write_vault_dict(path: Path, data: dict) -> None:
    from .secrets import _atomic_write_json

    clean = {k: v for k, v in data.items() if isinstance(v, str) and v}
    _atomic_write_json(path, clean)


def _merge_vault_file(m: Move, *, skip_keys: frozenset[str] = frozenset()) -> None:
    src_body = m.src.read_text(encoding="utf-8")
    m.merge_src_backup = src_body
    m.merge_had_dst = m.dst.exists()
    m.merge_backup = m.dst.read_text(encoding="utf-8") if m.merge_had_dst else ""
    src_dict = _safe_json_dict(src_body)
    dst_dict = _safe_json_dict(m.merge_backup) if m.merge_had_dst else {}
    added = False
    for k, v in src_dict.items():
        if k in skip_keys or not isinstance(v, str) or not v:
            continue
        if k not in dst_dict:
            dst_dict[k] = v
            added = True
    if added or m.merge_had_dst:
        _write_vault_dict(m.dst, dst_dict)
    m.src.unlink()


def _merge_relay_secret_file(m: Move) -> None:
    src_body = m.src.read_text(encoding="utf-8")
    m.merge_src_backup = src_body
    m.merge_had_dst = m.dst.exists()
    m.merge_backup = m.dst.read_text(encoding="utf-8") if m.merge_had_dst else ""
    token = src_body.strip()
    if token:
        dst_dict = _safe_json_dict(m.merge_backup) if m.merge_had_dst else {}
        dst_dict.setdefault("RELAY_WEB_TOKEN", token)
        _write_vault_dict(m.dst, dst_dict)
    m.src.unlink()


def _merge_remotes_file(m: Move) -> None:
    src_body = m.src.read_text(encoding="utf-8")
    m.merge_src_backup = src_body
    m.merge_had_dst = m.dst.exists()
    m.merge_backup = m.dst.read_text(encoding="utf-8") if m.merge_had_dst else ""

    src_data = _safe_json_dict(src_body)
    src_remotes = src_data.get("remotes")
    if not isinstance(src_remotes, dict):
        src_remotes = {
            k: v for k, v in src_data.items() if isinstance(v, dict)
        }
    dst_data = _safe_json_dict(m.merge_backup) if m.merge_had_dst else {}
    dst_remotes = dst_data.get("remotes")
    if not isinstance(dst_remotes, dict):
        dst_remotes = {}

    vault_path = Path(m.extra_dst)
    m.extra_had_dst = vault_path.exists()
    m.extra_backup = vault_path.read_text(encoding="utf-8") if m.extra_had_dst else ""
    vault_dict = _safe_json_dict(m.extra_backup) if m.extra_had_dst else {}
    vault_changed = False

    for rid, info in src_remotes.items():
        if not isinstance(info, dict):
            continue
        dst_remotes.setdefault(
            rid,
            {
                "base_url": str(info.get("base_url") or ""),
                "label": str(info.get("label") or ""),
            },
        )
        sec = str(info.get("secret") or info.get("token") or "").strip()
        if sec:
            clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(rid).strip()).upper()
            vkey = f"REMOTE_{clean}_TOKEN"
            if vkey not in vault_dict:
                vault_dict[vkey] = sec
                vault_changed = True

    if dst_remotes or m.merge_had_dst:
        m.dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = m.dst.with_name(f".{m.dst.name}.tmp")
        tmp.write_text(
            json.dumps({"remotes": dst_remotes}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, m.dst)
    if vault_changed:
        _write_vault_dict(vault_path, vault_dict)
    m.src.unlink()


def _merge_instance_file(m: Move) -> None:
    src_body = m.src.read_text(encoding="utf-8")
    m.merge_src_backup = src_body
    m.merge_had_dst = m.dst.exists()
    m.merge_backup = m.dst.read_text(encoding="utf-8") if m.merge_had_dst else ""

    inst = _safe_json_dict(src_body)
    inst_id = str(inst.get("id") or m.src.parent.name).strip()
    if inst_id:
        inst["id"] = inst_id
    inst.pop("secret", None)
    if isinstance(inst.get("endpoint"), dict):
        inst["endpoint"].pop("secret", None)

    items: list[dict] = []
    if m.merge_had_dst:
        try:
            prev = json.loads(m.merge_backup)
            if isinstance(prev, list):
                items = [x for x in prev if isinstance(x, dict)]
        except json.JSONDecodeError:
            items = []

    if not any(str(x.get("id") or "") == inst_id for x in items):
        items.append(inst)

    m.dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = m.dst.with_name(f".{m.dst.name}.tmp")
    tmp.write_text(
        json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp, m.dst)
    m.src.unlink()


def _merge_users_file(m: Move) -> None:
    """Union-merge legacy identity.json (src) into users.json (dst).

    Existing dst rows win on key collision. Both original file bodies are
    kept on the Move so the run log supports a byte-exact rollback.
    """
    src_body = m.src.read_text(encoding="utf-8")
    dst_body = m.dst.read_text(encoding="utf-8")
    m.merge_src_backup = src_body
    m.merge_backup = dst_body
    src = json.loads(src_body)
    dst = json.loads(dst_body)
    src_users = src.get("users") if isinstance(src, dict) else None
    dst_users = dst.get("users") if isinstance(dst, dict) else None
    if not isinstance(src_users, dict) or not isinstance(dst_users, dict):
        raise RuntimeError(f"cannot merge users: bad schema in {m.src} or {m.dst}")
    for key, row in src_users.items():
        dst_users.setdefault(key, row)
    tmp = m.dst.with_suffix(m.dst.suffix + ".tmp")
    tmp.write_text(json.dumps(dst, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    os.replace(tmp, m.dst)
    m.src.unlink()


def _pid_file_live(path: Path) -> bool:
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return False
    return pid > 0 and _pid_alive(pid)


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                encoding="utf-8", errors="replace",
            )
        except Exception:
            return False
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def plan_migration(host: Host, ws_id: str = "default",
                   home: Path | None = None) -> list[Move]:
    """Pure plan: legacy host dir + external dirs -> new layout."""
    moves: list[Move] = []
    host_dir = host.dir
    ws_dir = host_dir / "workspaces" / ws_id
    if not host_dir.is_dir():
        return moves

    # 1. workspace domain dirs (legacy top-level "browser" is a profile, not
    # the <ws>/browser artifacts domain -> handled with host dirs below)
    for name in DIR_DOMAINS:
        if name == "browser":
            continue
        src = host_dir / name
        if src.is_dir():
            moves.append(Move(src, ws_dir / name, "ws"))
    # 2. workspace files
    for name in _WS_FILES:
        src = host_dir / name
        if src.is_file():
            moves.append(Move(src, ws_dir / name, "ws"))
    # 3. host infra (identity.json -> users.json, known-dids -> keys/)
    for name in _HOST_DIRS:
        src = host_dir / name
        if src.is_dir():
            moves.append(Move(src, host_dir / name, "host"))
    # legacy aliases for ws domain dirs merge their children into the domain
    for name, domain in _WS_DIR_REMAP.items():
        src = host_dir / name
        if not src.is_dir():
            continue
        dst_dir = ws_dir / domain
        for child in sorted(src.iterdir()):
            dst = dst_dir / child.name
            if dst.exists() and child.is_file() and dst.is_file() \
                    and child.read_bytes() == dst.read_bytes():
                moves.append(Move(child, Path(""), "delete"))
            else:
                moves.append(Move(child, dst, "ws"))
        moves.append(Move(src, Path(""), "delete"))
    for name, sub in _HOST_DIR_REMAP.items():
        src = host_dir / name
        if src.is_dir():
            moves.append(Move(src, host_dir / sub / name, "host"))
    for entry in sorted(host_dir.iterdir()):
        if entry.is_dir() and entry.name.startswith(_PROFILE_PREFIXES):
            moves.append(Move(entry, entry, "host"))
    for name in _HOST_FILES:
        src = host_dir / name
        if not src.is_file():
            continue
        if name == "identity.json":
            dst = host_dir / "users.json"
            kind = "merge-users" if dst.is_file() else "host"
        elif name == "known-dids.jsonl":
            dst = host_dir / "keys" / name
            kind = "host"
        else:
            dst = host_dir / name
            kind = "host"
        moves.append(Move(src, dst, kind))
    for name, sub in _HOST_FILE_REMAP.items():
        src = host_dir / name
        if not src.is_file():
            continue
        dst = host_dir / sub / name
        if name in _REGENERABLE and dst.is_file():
            moves.append(Move(src, Path(""), "delete"))
        else:
            moves.append(Move(src, dst, "host"))
    prompt = host_dir / "klanker_prompt.txt"
    if prompt.is_file():
        dst = host_dir / "run" / f"klanker_prompt_{ws_id}.txt"
        # regenerated on every serve; a stale copy is deleted, not kept
        moves.append(Move(prompt, Path("") if dst.is_file() else dst,
                          "delete" if dst.is_file() else "host"))

    # Legacy host/secrets.json -> <host>/secrets/host.json
    if (host_dir / "secrets.json").is_file():
        moves.append(Move(
            host_dir / "secrets.json",
            host_dir / "secrets" / "host.json",
            "merge-vault-host",
        ))

    # Relocate legacy relay credentials/remotes & ws secrets across legacy & existing ws
    _plan_relay_and_ws_secrets(moves, host_dir, ws_dir)

    # 4. external roots (only when explicit home given or migrating default host)
    archive = host_dir / "archive"
    resolved_home = home or (
        Path.home() if _norm(host_dir) == _norm(default_host_dir()) else None
    )
    if resolved_home is not None:
        _plan_external_roots(moves, host_dir, ws_dir, archive, resolved_home)

    # 5. catch-all: backups archive, stale empties die, rest goes to archive/unclassified
    planned_srcs = {m.src for m in moves}
    for entry in sorted(host_dir.iterdir()):
        if entry.name == "workspaces" or entry in planned_srcs:
            continue
        if _ARCHIVE_MARK in entry.name or entry.name.endswith(".bak"):
            moves.append(Move(entry, archive / entry.name, "host"))
        elif entry.name in _STALE_EMPTY_DIRS and entry.is_dir():
            if any(entry.iterdir()):
                moves.append(Move(entry, archive / entry.name, "host"))
            else:
                moves.append(Move(entry, Path(""), "delete"))
        else:
            moves.append(Move(entry, archive / "unclassified" / entry.name, "host"))

    # Keep parent relay moves AFTER leaf relay file extractions above
    moves = [m for m in moves
             if m.kind == "delete" or _norm(m.src) != _norm(m.dst)]
    return moves


def _plan_relay_files(moves: list[Move], host_dir: Path, relay_dir: Path) -> None:
    if not relay_dir.is_dir():
        return
    mapping = (
        ("vapid.json", host_dir / "keys" / "vapid.json", "host"),
        ("push.json", host_dir / "secrets" / "push.json", "host"),
        ("chat_prefs.json", host_dir / "clients" / "telegram.json", "host"),
    )
    for fname, dst, kind in mapping:
        src = relay_dir / fname
        if src.is_file():
            moves.append(Move(src, dst, kind))
    remotes_src = relay_dir / "remotes.json"
    if remotes_src.is_file():
        moves.append(Move(
            remotes_src,
            host_dir / "clients" / "remotes.json",
            "merge-remotes",
            extra_dst=str(host_dir / "secrets" / "host.json"),
        ))


def _plan_relay_and_ws_secrets(moves: list[Move], host_dir: Path, ws_dir: Path) -> None:
    seen_ws: set[Path] = set()
    # Prepend leaf relay/secrets extractions ahead of parent directory moves
    pre: list[Move] = []
    _plan_relay_files(pre, host_dir, host_dir / "relay")
    ws_roots = [ws_dir]
    if (host_dir / "workspaces").is_dir():
        for child in sorted((host_dir / "workspaces").iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                ws_roots.append(child)
    for wroot in ws_roots:
        res = wroot.resolve()
        if res in seen_ws:
            continue
        seen_ws.add(res)
        sec = wroot / "secrets.json"
        if sec.is_file():
            target_ws_id = str(_read_meta(wroot).get("id") or "").strip() or wroot.name
            pre.append(Move(
                sec,
                host_dir / "secrets" / f"ws-{target_ws_id}.json",
                "merge-vault-ws",
            ))
        _plan_relay_files(pre, host_dir, wroot / "relay")
    # Place pre moves before step 1 whole-dir moves of host_dir/relay
    moves[:0] = pre


def _plan_external_roots(
    moves: list[Move],
    host_dir: Path,
    ws_dir: Path,
    archive: Path,
    home: Path,
) -> None:
    for pattern in _EXT_WS_GLOBS:
        ext = home / pattern
        if pattern == ".agents-workspaces" and ext.is_dir():
            for child in sorted(ext.iterdir()):
                if child.is_dir():
                    moves.append(
                        Move(child, host_dir / "workspaces" / child.name, "external"))
        elif pattern == ".agents-relay" and ext.is_dir():
            pre_relay: list[Move] = []
            _plan_relay_files(pre_relay, host_dir, ext)
            moves[:0] = pre_relay
            moves.append(Move(ext, ws_dir / "relay", "external"))
        elif pattern == ".client" and ext.is_dir():
            moves.append(Move(ext, host_dir / "clients", "external"))
        elif pattern == ".klanker" and ext.is_dir():
            pid_file = ext / "daemon.pid"
            if pid_file.is_file() and not _pid_file_live(pid_file):
                moves.append(Move(pid_file, Path(""), "delete"))
            if (ext / "relay-secret").is_file():
                moves.append(Move(
                    ext / "relay-secret",
                    host_dir / "secrets" / "host.json",
                    "merge-relay-secret",
                ))
            if (ext / "settings.json").is_file():
                moves.append(Move(
                    ext / "settings.json",
                    host_dir / "clients" / "desktop" / "settings.json",
                    "external",
                ))
            if (ext / "serve.json").is_file():
                moves.append(Move(
                    ext / "serve.json",
                    host_dir / "run" / "serve.json",
                    "external",
                ))
            if (ext / "serve.log").is_file():
                moves.append(Move(
                    ext / "serve.log",
                    host_dir / "logs" / "serve.log",
                    "external",
                ))
            inst_root = ext / "instances"
            if inst_root.is_dir():
                for inst in sorted(inst_root.iterdir()):
                    if not inst.is_dir():
                        continue
                    for entry in sorted(inst.iterdir()):
                        if entry.name == "instance.json":
                            moves.append(Move(
                                entry,
                                host_dir / "clients" / "desktop" / "instances.json",
                                "merge-instances",
                            ))
                        elif entry.name == "workspaces" and entry.is_dir():
                            for ws in sorted(entry.iterdir()):
                                if ws.is_dir():
                                    moves.append(Move(
                                        ws,
                                        host_dir / "workspaces" / ws.name,
                                        "external"))
                            moves.append(Move(entry, Path(""), "delete"))
                        elif entry.name == "daemon.pid":
                            if not _pid_file_live(entry):
                                moves.append(Move(entry, Path(""), "delete"))
                        else:
                            moves.append(Move(
                                entry,
                                archive / "klanker" / inst.name / entry.name,
                                "external"))


def _norm(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve()))


def _conflicts(moves: Iterable[Move]) -> list[Move]:
    """Moves whose dst already exists — merged at execution, never fatal."""
    return [m for m in list(moves)
            if m.kind not in ("delete", "merge-users") and m.dst.exists()]


def _conflict_path(conflicts_root: Path, host_dir: Path, dst: Path,
                   name: str) -> Path:
    """Quarantine path for a colliding entry, mirroring the dst layout."""
    try:
        rel = dst.relative_to(host_dir)
    except ValueError:
        rel = Path(dst.name)
    base = conflicts_root / rel / name
    final = base
    n = 1
    while final.exists():
        final = base.with_name(f"{base.name}.{n}")
        n += 1
    return final


def _move(src: str, dst: str) -> None:
    """Rename. Copy only to another drive: ``shutil.move`` also copies a folder
    that is in use on Windows, and then deletes the half of it that it can."""
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", 0) != 17:
            raise
        shutil.move(src, dst)


def _drop_empty_workspaces(root: Path) -> None:
    """An empty ``workspaces/`` would look like a host that was migrated."""
    for base, _folders, _files in os.walk(root, topdown=False):
        try:
            os.rmdir(base)
        except OSError:
            pass  # holds something


def _merge_tree(src: Path, dst: Path, conflicts_root: Path,
                host_dir: Path, done: List[Move]) -> None:
    """Merge src dir into dst: free entries move, identical files are
    dropped, colliding files/dirs move to <host>/conflicts/<stamp>/."""
    for child in sorted(src.iterdir()):
        target = dst / child.name
        if child.is_dir() and target.is_dir():
            _merge_tree(child, target, conflicts_root, host_dir, done)
            continue
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            _move(str(child), str(target))
            done.append(Move(child, target, "merge"))
            continue
        if child.is_file() and target.is_file() \
                and child.read_bytes() == target.read_bytes():
            child.unlink()
            done.append(Move(child, Path(""), "delete"))
            continue
        cpath = _conflict_path(conflicts_root, host_dir, dst, child.name)
        cpath.parent.mkdir(parents=True, exist_ok=True)
        _move(str(child), str(cpath))
        done.append(Move(child, cpath, "conflict"))
    src.rmdir()


def _resolve_collision(m: Move, conflicts_root: Path, host_dir: Path,
                       done: List[Move]) -> None:
    """dst exists: merge trees, drop byte-identical dupes, quarantine the rest."""
    if m.src.is_dir() and m.dst.is_dir():
        _merge_tree(m.src, m.dst, conflicts_root, host_dir, done)
        return
    if m.src.is_file() and m.dst.is_file() \
            and m.src.read_bytes() == m.dst.read_bytes():
        m.src.unlink()
        done.append(Move(m.src, Path(""), "delete"))
        return
    cpath = _conflict_path(conflicts_root, host_dir, m.dst.parent, m.src.name)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    _move(str(m.src), str(cpath))
    done.append(Move(m.src, cpath, "conflict"))


def _user_split_target_dir(host: Host, user_id: str) -> Path:
    uid = (user_id or "").strip()
    if not uid:
        uid = host.owner_user_id(create=False) or "<owner>"
    return host.users_dir / uid


def _user_split_dir_moves(src: Path, dst: Path) -> list[Move]:
    """Leaf moves for one migrated domain, excluding generated overlays.

    ``<domain>/projection`` is derived store state, not user-authored data.
    Moving it would both leak stale generated copies into the user plane and
    make rollback/merge treat cache material as source truth. Leaf moves keep
    the visible tree shape while empty dirs remain lazily created.
    """
    moves: list[Move] = []
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if rel.parts and is_projection_part(rel.parts[0]):
            continue
        if path.is_symlink() or path.is_file():
            moves.append(Move(path, dst / rel, "user"))
    return moves


def plan_user_split(
    host: Host, *, ws_id: str = "", user_id: str = ""
) -> list[Move]:
    """Pure planner: user-plane artifacts <ws> -> <host>/users/<uid>/.

    Never mutates disk (safe under ``--dry-run``): when no user id is
    configured yet the target renders as ``users/<owner>`` and the real
    owner id is materialized by :func:`execute_user_split`.
    """
    ws_id = (ws_id or "").strip()
    if ws_id:
        if not host.workspace_exists(ws_id):
            raise ValueError(f"unknown workspace id: {ws_id!r}")
        ws = host.workspace(ws_id)
    else:
        ws = host.resolve_entry_workspace()
    target = _user_split_target_dir(host, user_id)
    moves: list[Move] = []
    for name in _USER_SPLIT_MEMORY_ENTRIES:
        src = ws.memory / name
        if src.exists():
            moves.append(Move(src, target / "memory" / name, "user"))
    for name in _USER_SPLIT_WS_DIRS:
        src = ws.dir / name
        if src.is_dir():
            moves.extend(_user_split_dir_moves(src, target / name))
    for name in _USER_SPLIT_WS_FILES:
        src = ws.dir / name
        if src.is_file():
            moves.append(Move(src, target / name, "user"))
    return moves


def execute_user_split(
    host: Host,
    *,
    ws_id: str = "",
    user_id: str = "",
    dry_run: bool = False,
) -> tuple[list[Move], "Optional[Path]"]:
    """Run the user-split plan. Returns ``(moves, log_path)`` — the log feeds
    ``--rollback`` exactly like the legacy host migration."""
    if dry_run:
        return plan_user_split(host, ws_id=ws_id, user_id=user_id), None
    # Resolve (and lazily initialize) the target user FIRST so the plan is
    # built against the real <uid> dir, never the dry-run <owner> placeholder.
    uid = (user_id or "").strip()
    if uid:
        if not host.user_exists(uid):
            host.user(uid).init()
        real_uid = uid
    else:
        real_uid = host.ensure_owner_user().id
    # MAIN-1 wave A: profile/role separation is user-plane metadata, not a
    # byte move, so it cannot ride the rollback log. Apply it before the
    # artifact move and keep it idempotent across repeated migration runs.
    selected = host.workspace(ws_id) if ws_id else host.resolve_entry_workspace()
    others = [ws for ws in host.list_workspaces() if str(ws.id) != str(selected.id)]
    from .userplane import migrate_main_client_plane

    migrate_main_client_plane(
        host,
        user=host.user(real_uid),
        workspaces=[selected, *others],
    )
    moves = plan_user_split(host, ws_id=ws_id, user_id=real_uid)
    if not moves:
        return moves, None
    log_path = execute_migration(moves, host, dry_run=dry_run)
    return moves, log_path


def already_migrated(host: Host) -> bool:
    """No legacy markers and a workspaces/ tree exists."""
    ws_root = host.dir / "workspaces"
    if not ws_root.is_dir():
        return False
    if any(
        (host.dir / name).exists()
        for name in (*DIR_DOMAINS, *_WS_FILES, "identity.json", "known-dids.jsonl", "secrets.json")
    ):
        return False
    for child in ws_root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / "secrets.json").is_file():
            return False
        relay_dir = child / "relay"
        if any(
            (relay_dir / rel).is_file()
            for rel in ("vapid.json", "push.json", "remotes.json", "chat_prefs.json")
        ):
            return False
    return True


def _lock(host: Host):
    host.run.mkdir(parents=True, exist_ok=True)
    lock_path = host.run / "migrate.lock"
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            return fd, lock_path
        except FileExistsError:
            try:
                pid = int(lock_path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                break
            if pid > 0 and _pid_alive(pid):
                break
            try:
                lock_path.unlink()
            except OSError:
                break
    raise RuntimeError(f"migration lock held: {lock_path}")


def _rollback_merge(src: Path, dst: Path, m: dict) -> None:
    if m.get("extra_dst"):
        edst = Path(m["extra_dst"])
        if m.get("extra_had_dst", True):
            edst.parent.mkdir(parents=True, exist_ok=True)
            edst.write_text(m.get("extra_backup", ""), encoding="utf-8")
        else:
            edst.unlink(missing_ok=True)
    if m.get("merge_had_dst", True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(m.get("merge_backup", ""), encoding="utf-8")
    else:
        dst.unlink(missing_ok=True)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(m.get("merge_src_backup", ""), encoding="utf-8")


def _dispatch_merge(m: Move) -> bool:
    if m.kind == "merge-users":
        _merge_users_file(m)
        return True
    if m.kind == "merge-vault-host":
        _merge_vault_file(m)
        return True
    if m.kind == "merge-vault-ws":
        _merge_vault_file(m, skip_keys=INFRA_SECRET_KEYS)
        return True
    if m.kind == "merge-relay-secret":
        _merge_relay_secret_file(m)
        return True
    if m.kind == "merge-remotes":
        _merge_remotes_file(m)
        return True
    if m.kind == "merge-instances":
        _merge_instance_file(m)
        return True
    return False


def execute_migration(moves: list[Move], host: Host, *,
                      dry_run: bool = False) -> Optional[Path]:
    """Apply the plan. Returns the JSON log path (or None for dry-run).

    Existing destinations merge instead of aborting: directory trees merge
    leaf-by-leaf, byte-identical duplicates are dropped, and anything still
    colliding lands under ``<host>/conflicts/<stamp>/`` for inspection.
    """
    if dry_run or not moves:
        return None

    fd, lock_path = _lock(host)
    try:
        host.logs.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log_path = host.logs / f"migrate-{stamp}.json"
        conflicts_root = host.dir / "conflicts" / stamp
        done: list[Move] = []
        try:
            for m in moves:
                if m.kind == "delete":
                    if m.src.is_dir():
                        try:
                            m.src.rmdir()
                        except OSError:
                            pass  # non-empty: children stayed behind
                    else:
                        m.src.unlink(missing_ok=True)
                    done.append(m)
                    continue
                if _dispatch_merge(m):
                    done.append(m)
                    continue
                if not m.src.exists():
                    continue
                if m.dst.exists():
                    _resolve_collision(m, conflicts_root, host.dir, done)
                    continue
                m.dst.parent.mkdir(parents=True, exist_ok=True)
                _move(str(m.src), str(m.dst))
                done.append(m)
        except Exception:
            # best-effort reverse what already moved, then re-raise
            for m in reversed(done):
                try:
                    if m.kind == "delete":
                        continue
                    if m.kind.startswith("merge-"):
                        _rollback_merge(m.src, m.dst, m.to_dict())
                        continue
                    m.src.parent.mkdir(parents=True, exist_ok=True)
                    _move(str(m.dst), str(m.src))
                except OSError:
                    pass
            _drop_empty_workspaces(host.dir / "workspaces")
            raise
        log_path.write_text(
            json.dumps(
                {"host": str(host.dir), "moves": [m.to_dict() for m in done]},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return log_path
    finally:
        os.close(fd)
        lock_path.unlink(missing_ok=True)


def rollback(log_path: Path) -> int:
    """Reverse a migration log. Returns the number of restored entries."""
    data = json.loads(Path(log_path).read_text(encoding="utf-8"))
    restored = 0
    for m in reversed(data.get("moves") or []):
        src = Path(m["src"])
        dst = Path(m["dst"])
        if m["kind"] == "delete":
            continue  # cannot un-delete a dead pid file; it was stale anyway
        if str(m["kind"]).startswith("merge-"):
            _rollback_merge(src, dst, m)
            restored += 1
            continue
        if not dst.exists():
            continue
        src.parent.mkdir(parents=True, exist_ok=True)
        _move(str(dst), str(src))
        restored += 1
    return restored


def run_cli(host: Host, *, ws_id: str = "default", dry_run: bool = False,
            yes: bool = False, home: Path | None = None) -> int:
    if already_migrated(host):
        print("already migrated")
        return 0
    moves = plan_migration(host, ws_id=ws_id, home=home)
    if not moves:
        print("nothing to migrate")
        return 0
    verb = "would move" if dry_run else "move"
    for m in moves:
        if m.kind == "delete":
            print(f"{verb} (delete stale) {m.src}")
        elif m.kind == "merge-users":
            print(f"{verb} (merge users) {m.src} -> {m.dst}")
        else:
            print(f"{verb} {m.src} -> {m.dst}")
    conflicts = _conflicts(moves)
    if conflicts:
        print("will merge (colliding files -> <host>/conflicts/<stamp>/):")
        for m in conflicts:
            print(f"  {m.src} -> {m.dst}")
    if dry_run:
        return 0
    if not yes and sys.stdin.isatty():
        answer = input("apply? [y/N] ").strip().lower()
        if answer != "y":
            print("aborted")
            return 2
    try:
        log_path = execute_migration(moves, host)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if log_path:
        print(f"log: {log_path}")
    return 0
