"""Shared user-plane resolution helpers.

The user plane is the per-human store under ``<host>/users/<uid>``.  This
module deliberately contains no sync worker logic; it is the small common
resolution layer used by onboarding, prompt construction, management API
routes, and user-store replication.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping


def is_shared_workspace(ws) -> bool:
    """Fail-closed shared-workspace check used for every private-memory read."""
    try:
        fn = getattr(ws, "is_shared", None)
        return bool(callable(fn) and fn())
    except Exception:  # noqa: BLE001 - privacy gate fails closed
        return True


def is_container_workspace(ws, *, env: Mapping[str, str] | None = None) -> bool:
    """Effective container boundary, fail-closed on policy-resolution errors."""
    if ws is None:
        return False
    try:
        from agents_workspace.runtime import isolation_of

        return isolation_of(ws, env) == "container"
    except Exception:  # noqa: BLE001 - older runtime: use the raw manifest field
        return str(getattr(ws, "isolation", "") or "").strip().lower() == "container"


def user_plane_memory(
    ws,
    *,
    env: Mapping[str, str] | None = None,
    actor: object = None,
) -> Path | None:
    """Initialized memory dir for the explicitly resolved actor plane.

    An actor never inherits or falls back to the host owner.  Explicit
    ``AGENTS_USER_DIR``/``AGENTS_USER`` env wins only when no actor was
    supplied (legacy solo inspection paths); per-actor turns pass ``actor``
    and resolve exactly that uid on this host.  Containers remain planeless.
    """
    env_map = os.environ if env is None else env
    if ws is None or is_container_workspace(ws, env=env_map):
        return None
    host = getattr(ws, "host", None)
    if host is None:
        return None
    try:
        from .actorplane import resolve_actor_plane_uid

        uid = resolve_actor_plane_uid(ws, actor)
        if uid:
            try:
                return Path(host.resolve_user(uid, create=False).memory)
            except Exception:  # noqa: BLE001 - unknown/nonlocal plane is no plane
                return None
        if actor is not None:
            # A supplied but unresolvable actor is planeless, never owner.
            return None
        if is_shared_workspace(ws):
            return None
        raw_dir = str(env_map.get("AGENTS_USER_DIR") or "").strip()
        if raw_dir:
            udir = Path(raw_dir).expanduser()
            return udir / "memory" if (udir / "user.json").is_file() else None
        raw_user = str(env_map.get("AGENTS_USER") or "").strip()
        if raw_user:
            try:
                user = host.resolve_user(raw_user, create=False)
                return Path(user.memory)
            except Exception:  # noqa: BLE001 - explicit bad user is not owner
                return None
        owner_fn = getattr(host, "owner_user_id", None)
        exists_fn = getattr(host, "user_exists", None)
        user_fn = getattr(host, "user", None)
        if not (callable(owner_fn) and callable(exists_fn) and callable(user_fn)):
            return None
        owner = str(owner_fn(create=False) or "").strip()
        if owner and exists_fn(owner):
            return Path(user_fn(owner).memory)
    except Exception:  # noqa: BLE001 - profile lookup must never break a turn
        return None
    return None


def _resolved_actor_user(ws, actor: object):
    """Resolve actor input to an initialized local user object, or None."""
    try:
        from .actorplane import resolve_actor_plane_uid

        uid = resolve_actor_plane_uid(ws, actor)
    except Exception:  # noqa: BLE001
        uid = ""
    if not uid:
        # A User object is already resolved and needs no registry lookup.
        if hasattr(actor, "id") and hasattr(actor, "dir"):
            return actor
        return None
    try:
        return ws.host.resolve_user(uid, create=False)
    except Exception:  # noqa: BLE001 - unresolved actor means no user plane
        return None


def hardened_workspace_env(
    ws,
    base: Mapping[str, str] | None = None,
    *,
    actor: object = None,
    **kwargs,
) -> dict[str, str]:
    """``ws.env(...)`` plus the per-actor user-plane boundary.

    ``actor`` is the already-resolved user-plane uid (or actor tuple carrying
    ``uid``).  A resolvable actor is passed explicitly as ``ws.env(user=uid)``;
    when agents-workspace's legacy shared-room zero-exception gate drops the
    vars, klanker restores exactly that initialized local plane because the
    execution-locality ruling makes this host the actor's own device.  No
    actor — or an actor that does not resolve locally — means no user plane
    at all, never owner fallback.  Containers stay planeless unconditionally.
    Multi-party workspaces remain workdir-locked fail-closed.
    """
    user = _resolved_actor_user(ws, actor)
    if user is not None:
        kwargs["user"] = user
    env = ws.env(base, **kwargs) if base is not None else ws.env(**kwargs)
    if is_shared_workspace(ws):
        env["AGENTS_WORKDIR_LOCK"] = "1"
    role = str(kwargs.get("role") or "").strip().lower()
    container = role == "container" or is_container_workspace(ws, env=base)
    if user is None or container:
        env.pop("AGENTS_USER", None)
        env.pop("AGENTS_USER_DIR", None)
    else:
        env["AGENTS_USER"] = str(user.id)
        env["AGENTS_USER_DIR"] = str(user.dir)
    return env


def user_memory_candidates(ws, *, actor: object = None) -> list[Path]:
    """Private USER/profile candidates in precedence order for ``ws``.

    With an actor tuple/uid, that actor's initialized local plane leads.
    Owner actors in solo workspaces keep the one-release legacy mirror
    fallback; non-owner/shared actors never inherit workspace residue.
    Without an actor the legacy solo-only inspection order is preserved for
    non-turn callers; shared and container workspaces still return empty.
    """
    out: list[Path] = []
    explicit_actor = actor is not None
    if explicit_actor:
        try:
            from .actorplane import resolve_actor_plane_uid

            if not resolve_actor_plane_uid(ws, actor):
                return []
        except Exception:  # noqa: BLE001
            return []
    plane = user_plane_memory(ws, actor=actor)
    if plane is not None:
        out.extend((Path(plane) / "USER.md", Path(plane) / "profile.md"))
    elif explicit_actor:
        return []
    if ws is None or is_shared_workspace(ws) or is_container_workspace(ws):
        return out if explicit_actor else []
    if explicit_actor:
        # Migration-era owner installs may still carry the owner's profile in
        # the solo workspace/host mirrors.  That compatibility fallback is
        # owner-only; a non-owner actor never inherits workspace residue.
        try:
            host = getattr(ws, "host", None)
            owner = str(host.owner_user_id(create=False) or "") if host is not None else ""
            if not owner or resolve_actor_plane_uid(ws, actor) != owner:
                return out
        except Exception:  # noqa: BLE001 - unproven owner compatibility is no fallback
            return out
    memory = getattr(ws, "memory", None)
    if memory is not None:
        root = Path(memory)
        out.extend((root / "USER.md", root / "profile.md", root / "user" / "USER.md"))
    host = getattr(ws, "host", None)
    host_dir = getattr(host, "dir", None)
    if host_dir:
        out.append(Path(host_dir) / "memory" / "USER.md")
    # Exact-path dedupe while preserving precedence (a user dir can be a
    # legacy memory path in very old test fixtures).
    deduped: list[Path] = []
    seen: set[str] = set()
    for path in out:
        key = str(path)
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


MAIN_CLIENT_ID = "main_client"
MAIN_CLIENT_NAME = "Klanker"
MAIN_CLIENT_MUTABLE_FIELDS = frozenset(
    {"name", "avatar", "default_model", "system_prompt", "voice_profile"}
)


def _json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_json(path: Path, data: Mapping) -> None:
    from .workspace import _atomic_json_write

    _atomic_json_write(path, dict(data))


def _main_client_text(value, field: str, *, allow_empty: bool = True) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"main_client.{field} must be a string")
    clean = " ".join(value.split()) if field == "name" else value.strip()
    if not allow_empty and not clean:
        raise ValueError(f"main_client.{field} must not be empty")
    return clean


def _normalize_main_client(data: Mapping) -> dict:
    if str(data.get("id") or "") != MAIN_CLIENT_ID:
        raise ValueError("main_client.id must be 'main_client'")
    created_at = str(data.get("created_at") or "").strip()
    if not created_at:
        raise ValueError("main_client.created_at is required")
    voice = data.get("voice_profile")
    if voice is None:
        voice = {}
    if not isinstance(voice, dict):
        raise ValueError("main_client.voice_profile must be an object")
    try:
        json.dumps(voice)
    except (TypeError, ValueError) as exc:
        raise ValueError("main_client.voice_profile must be JSON serializable") from exc
    out = dict(data)
    out.update(
        {
            "id": MAIN_CLIENT_ID,
            "name": _main_client_text(data.get("name") or MAIN_CLIENT_NAME, "name", allow_empty=False),
            "avatar": _main_client_text(data.get("avatar"), "avatar"),
            "default_model": _main_client_text(data.get("default_model"), "default_model"),
            "system_prompt": _main_client_text(data.get("system_prompt"), "system_prompt"),
            "voice_profile": dict(voice),
            "created_at": created_at,
        }
    )
    return out


def read_main_client(user) -> dict | None:
    """Read the singular main-client profile; malformed state fails closed."""
    path = Path(user.main_client_file)
    if not path.is_file():
        return None
    data = _json_object(path)
    if data is None:
        return None
    try:
        return _normalize_main_client(data)
    except ValueError:
        return None


def ensure_main_client(user, *, seed_persona: Mapping | None = None) -> dict:
    """Idempotently create ``<host>/users/<uid>/main_client.json``.

    The entity id is fixed, so exactly one default client exists per user
    plane. An existing valid profile always wins; a seed only fills the first
    creation. There is deliberately no delete API.
    """
    path = Path(user.main_client_file)
    if path.is_file():
        data = _json_object(path)
        if data is None:
            raise ValueError(f"corrupt main client profile: {path}")
        return _normalize_main_client(data)
    seed = dict(seed_persona or {})
    prompt = seed.get("system_append")
    if not isinstance(prompt, str) or not prompt.strip():
        prompt = seed.get("prompt")
    voice = seed.get("voice_profile") if isinstance(seed.get("voice_profile"), dict) else {}
    data = {
        "id": MAIN_CLIENT_ID,
        "name": _main_client_text(seed.get("name") or MAIN_CLIENT_NAME, "name", allow_empty=False),
        "avatar": _main_client_text(seed.get("avatar"), "avatar"),
        "default_model": _main_client_text(seed.get("model") or seed.get("default_model"), "default_model"),
        "system_prompt": _main_client_text(prompt, "system_prompt"),
        "voice_profile": dict(voice),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, data)
    return dict(data)


def update_main_client(user, updates: Mapping) -> dict:
    """Patch mutable main-client fields atomically.

    ``id`` and ``created_at`` are immutable and unknown keys are rejected so
    clients cannot invent peer-incompatible profile shapes.
    """
    if not isinstance(updates, Mapping):
        raise ValueError("main_client updates must be an object")
    unknown = sorted(str(key) for key in updates if key not in MAIN_CLIENT_MUTABLE_FIELDS)
    if unknown:
        raise ValueError(f"unknown or immutable main_client fields: {', '.join(unknown)}")
    current = ensure_main_client(user)
    data = dict(current)
    for key, value in updates.items():
        if key == "voice_profile":
            if not isinstance(value, dict):
                raise ValueError("main_client.voice_profile must be an object")
            data[key] = dict(value)
        else:
            data[key] = _main_client_text(value, key, allow_empty=key != "name")
    data = _normalize_main_client(data)
    _atomic_write_json(Path(user.main_client_file), data)
    return data


RESERVED_USER_SPECIALIST_SLUGS = frozenset({"default", MAIN_CLIENT_ID})


def _user_for_specialists(host, uid: str):
    """Resolve an initialized local user plane without owner inference."""
    raw = str(uid or "").strip()
    if not raw:
        raise ValueError("user specialist uid is required")
    return host.resolve_user(raw, create=False)


def _user_specialist_slug(slug) -> str:
    if not isinstance(slug, str):
        raise ValueError("user specialist slug must be a string")
    clean = slug.strip()
    try:
        from .workspace import _valid_id

        clean = _valid_id(clean)
    except ValueError as exc:
        raise ValueError(f"invalid user specialist slug: {slug!r}") from exc
    if clean.lower() in RESERVED_USER_SPECIALIST_SLUGS:
        raise ValueError(f"reserved user specialist slug: {slug!r}")
    return clean


def _user_specialist_path(host, uid: str, slug: str) -> Path:
    user = _user_for_specialists(host, uid)
    return Path(user.specialists_dir) / f"{_user_specialist_slug(slug)}.json"


def _normalize_user_specialist(slug: str, data: Mapping) -> dict:
    if not isinstance(data, Mapping):
        raise ValueError("user specialist data must be an object")
    row = dict(data)
    existing = row.get("id")
    if existing not in (None, "") and str(existing) != slug:
        raise ValueError("user specialist id must match its slug")
    existing_slug = row.get("slug")
    if existing_slug not in (None, "") and str(existing_slug) != slug:
        raise ValueError("user specialist slug field must match its slug")
    if row.get("role") not in (None, "", "specialist"):
        raise ValueError("user specialist role must be 'specialist'")
    row["id"] = slug
    row["role"] = "specialist"
    try:
        json.dumps(row)
    except (TypeError, ValueError) as exc:
        raise ValueError("user specialist data must be JSON serializable") from exc
    return row


def _read_user_specialist(path: Path, slug: str) -> dict | None:
    data = _json_object(path)
    if data is None or str(data.get("id") or "") != slug:
        return None
    if data.get("role") not in (None, "", "specialist"):
        return None
    out = dict(data)
    out["role"] = "specialist"
    return out


def list_user_specialists(host, uid: str) -> list[dict]:
    """List valid personal specialist manifests for one initialized user.

    Rows are sorted by slug. Reserved ids, malformed JSON, wrong shapes, and
    id/slug mismatches fail closed by omission rather than being surfaced as
    specialists.
    """
    user = _user_for_specialists(host, uid)
    root = Path(user.specialists_dir)
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for path in sorted(root.glob("*.json")):
        slug = path.stem
        try:
            slug = _user_specialist_slug(slug)
        except ValueError:
            continue
        row = _read_user_specialist(path, slug)
        if row is not None:
            rows.append(row)
    return rows


def write_user_specialist(host, uid: str, slug: str, data: Mapping) -> dict:
    """Create or replace one personal specialist manifest atomically."""
    clean = _user_specialist_slug(slug)
    row = _normalize_user_specialist(clean, data)
    path = _user_specialist_path(host, uid, clean)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, row)
    return dict(row)


def delete_user_specialist(host, uid: str, slug: str) -> bool:
    """Delete one personal specialist manifest; missing rows return False."""
    path = _user_specialist_path(host, uid, slug)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _persona_manifest_rows(ws) -> list[tuple[str, Path, dict]]:
    root = Path(ws.personas)
    if not root.is_dir():
        return []
    try:
        from .workspace import _is_valid_id
    except Exception:  # noqa: BLE001
        return []
    rows: list[tuple[str, Path, dict]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or not _is_valid_id(entry.name):
            continue
        manifest = entry / "persona.json"
        data = _json_object(manifest) if manifest.is_file() else None
        if data is not None:
            rows.append((entry.name, manifest, data))
    return rows


def ensure_specialist_roles(ws) -> list[str]:
    """Mark every local workspace persona manifest as ``role='specialist'``.

    Legacy free-text role descriptions move to ``role_description`` once; the
    persona itself and every other manifest field remain intact. Corrupt or
    non-canonical persona directories are untouched and reported only by
    absence from the returned changed-id list.
    """
    changed: list[str] = []
    for persona_id, manifest, data in _persona_manifest_rows(ws):
        old_role = data.get("role")
        if isinstance(old_role, str) and old_role.strip() == "specialist":
            continue
        row = dict(data)
        if isinstance(old_role, str) and old_role.strip() and not str(row.get("role_description") or "").strip():
            row["role_description"] = old_role.strip()
        row["id"] = persona_id
        row["role"] = "specialist"
        _atomic_write_json(manifest, row)
        changed.append(persona_id)
    return changed


def default_persona_manifest(ws) -> dict:
    """Default-persona manifest used as the first main-client seed."""
    persona_id = str(getattr(ws, "default_persona", "") or "default")
    for row_id, _manifest, data in _persona_manifest_rows(ws):
        if row_id == persona_id:
            return dict(data)
    return {}


def seed_main_client_from_workspace(user, ws) -> dict:
    """Seed the user's main client from ``ws``'s default persona once."""
    return ensure_main_client(user, seed_persona=default_persona_manifest(ws))


def _ordered_host_workspaces(host) -> list:
    rows = list(host.list_workspaces())
    try:
        from .workspace import host_config

        cfg = host_config(host)
    except Exception:  # noqa: BLE001
        cfg = {}
    preferred = str(cfg.get("default_workspace") or cfg.get("home_workspace") or "")
    return sorted(rows, key=lambda ws: (str(ws.id) != preferred, str(ws.id)))


def migrate_main_client_plane(host, *, user=None, workspaces: Iterable | None = None) -> dict:
    """Wave-A user-plane migration for one host.

    Creates exactly one fixed-id main client for the target user, seeded by
    the preferred workspace's default persona when possible, then marks every
    local persona manifest in every supplied/known workspace as a specialist.
    The operation is idempotent and never deletes personas or profiles.
    """
    target = user if user is not None else host.ensure_owner_user()
    rows = list(workspaces) if workspaces is not None else _ordered_host_workspaces(host)
    existed = Path(target.main_client_file).is_file()
    if rows:
        seed_main_client_from_workspace(target, rows[0])
    else:
        ensure_main_client(target)
    specialists: dict[str, list[str]] = {}
    for ws in rows:
        changed = ensure_specialist_roles(ws)
        if changed:
            specialists[str(ws.id)] = changed
    return {
        "user_id": str(target.id),
        "main_client": read_main_client(target),
        "created": not existed,
        "specialists": specialists,
    }


class UserPlaneUnavailable(ValueError):
    """The installed agents-workspace has no initialized user-plane API."""


def resolve_or_create_user(host, raw: str = ""):
    """Resolve ``raw`` through agents-workspace, creating the owner by default."""
    if not callable(getattr(host, "resolve_user", None)) or not callable(
            getattr(host, "ensure_owner_user", None)):
        raise UserPlaneUnavailable("agents-workspace user plane unavailable")
    text = str(raw or "").strip()
    if text and text not in ("local", "web"):
        return host.resolve_user(text, create=True)
    return host.ensure_owner_user()


def workspace_from_dir(workspace_dir: str | Path | None):
    """Best-effort Host/Workspace reconstruction from a ``<host>/workspaces/<id>`` path."""
    if workspace_dir is None:
        return None
    try:
        ws_dir = Path(workspace_dir)
        if ws_dir.name == "work":
            ws_dir = ws_dir.parent
        if ws_dir.parent.name != "workspaces":
            return None
        from agents_workspace import Host

        host = Host.open(ws_dir.parent.parent)
        if host.workspace_exists(ws_dir.name):
            return host.workspace(ws_dir.name)
    except Exception:  # noqa: BLE001 - path-only probes stay best-effort
        return None
    return None
