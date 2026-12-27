"""Console entry: ``agents-workspace``."""

from __future__ import annotations

import argparse
import getpass
import json
import re
import shutil
import sys
import time
import warnings
from pathlib import Path

from .secrets import (
    delete_secret,
    doctor,
    list_secret_names,
    secret_inventory,
    write_secret,
)
from .workspace import ALL_DOMAINS, Host, Workspace


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def _select(args: argparse.Namespace) -> Workspace:
    ws_id = getattr(args, "id", "") or ""
    if not ws_id:
        return Workspace.from_env()
    host = Host.from_env()
    if not host.workspace_exists(ws_id):
        raise ValueError(f"unknown workspace id: {ws_id!r}")
    return host.workspace(ws_id)


def cmd_info(args: argparse.Namespace) -> int:
    ws = Workspace.from_env()
    if args.json:
        _print(ws.to_dict())
        return 0
    print(f"host      {ws.host.dir}")
    print(f"dir       {ws.dir}")
    print(f"workdir   {ws.workdir}")
    print(f"id        {ws.id or '-'}")
    print(f"label     {ws.label or '-'}")
    print(f"persona   {ws.default_persona}")
    for name in ALL_DOMAINS:
        print(f"{name:<10}{ws.domain(name)}")
    return 0


def cmd_apps(args: argparse.Namespace) -> int:
    from .apps import list_apps, set_connected

    rows = (list_apps() if args.action == "list"
            else set_connected(args.app, args.action == "connect"))
    _print({"apps": rows})
    return 1 if any(row["error"] for row in rows) else 0


def cmd_path(args: argparse.Namespace) -> int:
    ws = Workspace.from_env()
    try:
        print(ws.domain(args.domain))
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    # Universal minting (board #263): the positional is the LABEL, never
    # the id — the server-side Host always mints a collision-free ws_<hex>.
    name = (args.name or "").strip()
    flag = (args.label or "").strip()
    if name and flag and name != flag:
        print(
            "label given twice: positional and --label disagree",
            file=sys.stderr,
        )
        return 2
    ws = Host.from_env().create(
        "", label=flag or name, persona=args.persona or "default"
    )
    _print(ws.to_dict())
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    host = Host.from_env()
    if not host.workspace_exists(args.id):
        print(f"unknown workspace id: {args.id!r}", file=sys.stderr)
        return 2
    if not args.force:
        if not sys.stdin.isatty():
            print("refusing without --force in non-interactive mode",
                  file=sys.stderr)
            return 2
        typed = input(f"Type {args.id} to confirm: ").strip()
        if typed != args.id:
            print("aborted", file=sys.stderr)
            return 2
    try:
        out = host.delete(args.id, hard=args.hard)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.hard:
        print(f"deleted {args.id}")
    else:
        print(f"archived {args.id} -> {out}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    rows = [ws.to_dict() for ws in Host.from_env().list_workspaces()]
    if args.json:
        _print(rows)
        return 0
    for row in rows:
        print(f"{row['id'] or '-':<20}{row['label'] or '-':<20}{row['dir']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    try:
        ws = _select(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.json:
        _print(ws.to_dict())
        return 0
    print(f"host      {ws.host.dir}")
    print(f"dir       {ws.dir}")
    print(f"workdir   {ws.workdir}")
    print(f"id        {ws.id or '-'}")
    print(f"label     {ws.label or '-'}")
    print(f"persona   {ws.default_persona}")
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    try:
        ws = _select(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    child = ws.env({})
    for key in sorted(child):
        print(f"{key}={child[key]}")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    warnings.warn(
        "agents-workspace init is deprecated; use 'create <label>' "
        "(alias removed after one release)",
        DeprecationWarning,
    )
    host = Host.from_env()
    if args.root:
        root = Path(args.root).expanduser().resolve()
        try:
            root.relative_to(host.workspaces_dir)
        except ValueError:
            print(
                f"init --root must be inside {host.workspaces_dir}; "
                "use 'create <label>' instead",
                file=sys.stderr,
            )
            return 2
        ws = host.workspace(root.name)
    else:
        ws = Workspace.from_env()
    ws = ws.init(label=args.label, default_persona=args.persona)
    _print(ws.to_dict())
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    from .migrate import execute_user_split, rollback, run_cli

    host = Host.from_env()
    if args.rollback:
        restored = rollback(Path(args.rollback))
        print(f"restored {restored} entries")
        return 0
    if args.user_split:
        from .migrate import plan_user_split

        user_id = getattr(args, "user", "") or ""
        ws_id = args.workspace or ""
        moves = plan_user_split(host, ws_id=ws_id, user_id=user_id)
        if not moves:
            print("nothing to split")
            return 0
        verb = "would move" if args.dry_run else "move"
        for m in moves:
            print(f"{verb} (user) {m.src} -> {m.dst}")
        if args.dry_run:
            return 0
        if not args.yes:
            if not sys.stdin.isatty():
                print("refusing without --yes in non-interactive mode",
                      file=sys.stderr)
                return 2
            answer = input("apply? [y/N] ").strip().lower()
            if answer != "y":
                print("aborted")
                return 2
        _, log_path = execute_user_split(
            host, ws_id=ws_id, user_id=user_id, dry_run=False
        )
        if log_path:
            print(f"log: {log_path}")
        return 0
    return run_cli(
        host,
        ws_id=args.workspace or "default",
        dry_run=args.dry_run,
        yes=args.yes,
    )


def cmd_user(args: argparse.Namespace) -> int:
    host = Host.from_env()
    sub = args.user_cmd
    if sub == "info":
        try:
            user = host.resolve_user(args.id or "", create=False)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            _print(user.to_dict())
            return 0
        print(f"id        {user.id}")
        print(f"dir       {user.dir}")
        print(f"did       {user.did or '-'}")
        print(f"name      {user.display_name or '-'}")
        print(f"policy    {user.sync_policy}")
        return 0
    if sub == "list":
        rows = [u.to_dict() for u in host.list_users()]
        if args.json:
            _print(rows)
            return 0
        for row in rows:
            print(f"{row['id']:<20}{row['display_name'] or '-':<20}{row['dir']}")
        return 0
    if sub == "init":
        if args.id:
            uid = args.id.strip()
            if host.user_exists(uid):
                user = host.user(uid)
            else:
                user = host.user(uid).init(
                    did=args.did or "", display_name=args.name or ""
                )
        else:
            user = host.ensure_owner_user(
                did=args.did or "", display_name=args.name or ""
            )
        _print(user.to_dict() if args.json else {"status": "ok", "id": user.id, "dir": str(user.dir)})
        return 0
    if sub == "set-owner":
        try:
            uid = host.set_owner_user(args.uid)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        _print({"status": "ok", "owner_user": uid})
        return 0
    return 2


def _resolve_cli_ws(host: Host, ws_id: str) -> Workspace | None:
    if ws_id:
        if not host.workspace_exists(ws_id):
            raise ValueError(f"unknown workspace id: {ws_id!r}")
        return host.workspace(ws_id)
    try:
        return host.select_workspace()
    except ValueError:
        return None


def cmd_secrets(args: argparse.Namespace) -> int:
    host = Host.from_env()
    sub = args.secrets_cmd
    ws_id = getattr(args, "workspace", "") or ""
    if sub == "list":
        try:
            ws = _resolve_cli_ws(host, ws_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            _print(secret_inventory(host=host, ws=ws))
            return 0
        for name in list_secret_names(host=host, ws=ws, scope=args.scope):
            print(name)
        return 0
    scope = args.scope
    ws = None
    if scope == "workspace" or ws_id:
        try:
            ws = host.workspace(ws_id) if ws_id and host.workspace_exists(ws_id) else (
                Workspace.from_env() if not ws_id else None
            )
            if ws is None:
                raise ValueError(f"unknown workspace id: {ws_id!r}")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if sub == "set":
        raw = args.value
        if raw is None:
            if args.stdin or not sys.stdin.isatty():
                raw = sys.stdin.read().rstrip("\r\n")
            else:
                raw = getpass.getpass(f"Value for {args.key}: ")
        try:
            out = write_secret(args.key, raw, host=host, ws=ws, scope=scope)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        _print({"status": "ok", "key": args.key, "scope": scope, "path": str(out)})
        return 0
    if sub == "unset":
        try:
            removed = delete_secret(args.key, host=host, ws=ws, scope=scope)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        _print({"status": "ok" if removed else "missing", "key": args.key, "removed": removed})
        return 0
    return 2


def _parse_age_seconds(raw: str) -> float:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", raw or "", re.IGNORECASE)
    if not m:
        raise ValueError(f"invalid duration: {raw!r} (expected e.g. 30d, 12h, 60m)")
    num = float(m.group(1))
    unit = (m.group(2) or "d").lower()
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}[unit]
    if num <= 0:
        raise ValueError(f"duration must be positive: {raw!r}")
    return num * mult


def _gc_candidates(host: Host) -> list[Path]:
    out: list[Path] = []
    for base in (host.dir / "archive", host.dir / "conflicts"):
        if not base.is_dir():
            continue
        for item in sorted(base.iterdir()):
            if base.name == "archive" and item.name == "unclassified" and item.is_dir():
                out.extend(sorted(item.iterdir()))
            else:
                out.append(item)
    return out


def cmd_gc(args: argparse.Namespace) -> int:
    try:
        max_age = _parse_age_seconds(args.older_than)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    host = Host.from_env()
    cutoff = time.time() - max_age
    removed: list[str] = []
    for item in _gc_candidates(host):
        try:
            mtime = item.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            continue
        removed.append(str(item))
        if not args.dry_run:
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink(missing_ok=True)
    report = {
        "host": str(host.dir),
        "older_than": args.older_than,
        "dry_run": bool(args.dry_run),
        "count": len(removed),
        "removed": removed,
    }
    if args.json:
        _print(report)
    else:
        verb = "would remove" if args.dry_run else "removed"
        print(f"gc ({args.older_than}): {verb} {len(removed)} entries")
        for path in removed:
            print(f"  {path}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    report = doctor(Host.from_env())
    if args.json:
        _print(report)
    else:
        print(f"host   {report['host']}")
        print(f"status {report['status']} ({len(report['issues'])} issues)")
        for issue in report["issues"]:
            print(f"[{issue['severity']}] {issue['path']}: {issue['message']}")
    if args.strict and report["issues"]:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agents-workspace",
        description="Host > Workspace > Persona > Session path resolver.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    info = sub.add_parser("info", help="Show the resolved workspace and every domain path.")
    info.add_argument("--json", action="store_true")
    info.set_defaults(func=cmd_info)

    path = sub.add_parser("path", help="Print one domain path.")
    path.add_argument("domain", choices=sorted(ALL_DOMAINS))
    path.set_defaults(func=cmd_path)

    create = sub.add_parser(
        "create",
        help="Create a workspace with a minted unique id plus its first persona.",
    )
    create.add_argument(
        "name", nargs="?", default="",
        help="Workspace label (free-form; the id is always minted, never chosen)",
    )
    create.add_argument("--label", default="",
                        help="Display label (same as the positional name)")
    create.add_argument("--persona", default="")
    create.set_defaults(func=cmd_create)

    delete = sub.add_parser(
        "delete",
        help="Archive <host>/workspaces/<id> to workspaces/.trash (or --hard remove).",
    )
    delete.add_argument("id")
    delete.add_argument("--force", action="store_true",
                        help="Skip the type-to-confirm prompt.")
    delete.add_argument("--hard", action="store_true",
                        help="Permanently delete instead of archiving.")
    delete.set_defaults(func=cmd_delete)

    list_p = sub.add_parser("list", help="List every workspace on the host.")
    list_p.add_argument("--json", action="store_true")
    list_p.set_defaults(func=cmd_list)

    show = sub.add_parser("show", help="Show one workspace (default: env-selected).")
    show.add_argument("id", nargs="?", default="")
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_show)

    env_p = sub.add_parser("env", help="Print resolver-owned KEY=VALUE lines for a workspace.")
    env_p.add_argument("id", nargs="?", default="")
    env_p.set_defaults(func=cmd_env)

    init = sub.add_parser(
        "init", help="Deprecated alias for create (one release)."
    )
    init.add_argument("--root", default="")
    init.add_argument("--label", default="")
    init.add_argument("--persona", default="")
    init.set_defaults(func=cmd_init)

    migrate = sub.add_parser("migrate", help="Migrate a legacy ~/.agents layout to Host/Workspace.")
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--yes", action="store_true", help="Apply without asking.")
    migrate.add_argument("--workspace", default="",
                         help="Workspace id (default: 'default' for legacy migrate, "
                              "entry workspace for --user-split).")
    migrate.add_argument("--rollback", default="", metavar="LOG",
                         help="Reverse a previous run using its JSON log.")
    migrate.add_argument("--user-split", action="store_true",
                         help="Move user-plane artifacts from a workspace to <host>/users/<uid>/.")
    migrate.add_argument("--user", default="",
                         help="Target user id for --user-split (default: host owner).")
    migrate.set_defaults(func=cmd_migrate)

    user = sub.add_parser("user", help="Manage the user plane (<host>/users/<uid>/).")
    user_sub = user.add_subparsers(dest="user_cmd", required=True)

    user_info = user_sub.add_parser("info", help="Show the resolved user and domain paths.")
    user_info.add_argument("id", nargs="?", default="")
    user_info.add_argument("--json", action="store_true")
    user_info.set_defaults(func=cmd_user)

    user_list = user_sub.add_parser("list", help="List every initialized user on the host.")
    user_list.add_argument("--json", action="store_true")
    user_list.set_defaults(func=cmd_user)

    user_init = user_sub.add_parser("init", help="Initialize the owner (or given) user lazily.")
    user_init.add_argument("--id", default="")
    user_init.add_argument("--name", default="")
    user_init.add_argument("--did", default="")
    user_init.add_argument("--json", action="store_true")
    user_init.set_defaults(func=cmd_user)

    user_owner = user_sub.add_parser("set-owner", help="Persist agents.json owner_user.")
    user_owner.add_argument("uid")
    user_owner.set_defaults(func=cmd_user)

    sec = sub.add_parser("secrets", help="Manage host-only secrets vault.")
    sec_sub = sec.add_subparsers(dest="secrets_cmd", required=True)

    sec_set = sec_sub.add_parser("set", help="Store a secret in host or ws vault.")
    sec_set.add_argument("key")
    sec_set.add_argument("--scope", choices=("host", "workspace"), default="host")
    sec_set.add_argument("--workspace", default="")
    sec_set.add_argument("--value", default=None)
    sec_set.add_argument("--stdin", action="store_true")
    sec_set.set_defaults(func=cmd_secrets)

    sec_unset = sec_sub.add_parser("unset", help="Remove a secret from vault.")
    sec_unset.add_argument("key")
    sec_unset.add_argument("--scope", choices=("host", "workspace"), default="host")
    sec_unset.add_argument("--workspace", default="")
    sec_unset.set_defaults(func=cmd_secrets)

    sec_list = sec_sub.add_parser("list", help="List secret key names (never values).")
    sec_list.add_argument("--scope", choices=("all", "host", "workspace"), default="all")
    sec_list.add_argument("--workspace", default="")
    sec_list.add_argument("--json", action="store_true")
    sec_list.set_defaults(func=cmd_secrets)

    apps = sub.add_parser(
        "apps", help="Give other agent apps the suite's tools, or take them back.")
    apps.add_argument("action", nargs="?", default="list",
                      choices=("list", "connect", "disconnect"))
    apps.add_argument("app", nargs="?", default="all", help="App id, or all.")
    apps.set_defaults(func=cmd_apps)

    doc = sub.add_parser("doctor", help="Audit secret hygiene, permissions, and legacy state.")
    doc.add_argument("--json", action="store_true")
    doc.add_argument("--strict", action="store_true")
    doc.set_defaults(func=cmd_doctor)

    gc_p = sub.add_parser("gc", help="Prune aged entries from archive/ and conflicts/.")
    gc_p.add_argument("--older-than", default="30d", help="Age threshold (e.g. 30d, 12h; default 30d).")
    gc_p.add_argument("--dry-run", action="store_true")
    gc_p.add_argument("--json", action="store_true")
    gc_p.set_defaults(func=cmd_gc)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))
