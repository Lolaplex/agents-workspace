"""Workspace member registry: ``<ws>/members.json`` (D-members).

``<host>/users.json`` (agents-keys) binds aliases and DIDs to user ids;
``<ws>/members.json`` is the per-workspace authz list the relay checks.
Rows may additionally carry a first-class ``user_id`` binding to the
orthogonal ``<host>/users/<uid>`` plane; member principal and user-plane
identity are deliberately separate keys. Sync only merges the registry —
membership is authored here.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .workspace import Workspace, _valid_id

__all__ = [
    "read_members",
    "read_members_strict",
    "MembersCorruptError",
    "write_members",
    "member_role",
    "validate_member_user_id",
    "member_user_id",
    "find_member",
    "resolve_member_user_id",
    "set_member_user_id",
    "add_member",
    "remove_member",
    "migrate_members",
    "validate_known_as_binding",
    "did_web_known_as_envelope",
    "find_member_by_known_as",
    "upsert_known_as",
    "revoke_known_as",
    "can_approve",
    "can_manage_room",
    "ALLOWED_PROFILE_TONES",
    "validate_member_profile",
    "set_member_profile",
]


class MembersCorruptError(ValueError):
    """``members.json`` exists but is not a well-formed registry.

    Raised by :func:`read_members_strict` when the file is unreadable, is
    not valid JSON, is not shaped as ``{"members": [...]}``, or carries a
    row that is not a dict with a truthy id. Corruption can conceal member
    rows the tolerant reader would silently drop, so privacy gates must
    treat it as shared (fail closed) — never as an empty registry.
    """


_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TEXT_CLAIM_KEYS = ("username", "display_name", "server_nick")
_ADMIN_ROLES = frozenset({"owner", "admin"})

ALLOWED_PROFILE_TONES = frozenset({"normal", "concise", "terse"})
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{2,8})*$")
_PROFILE_KEYS = ("display_name", "language", "tone", "style_note")


def validate_member_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate a bounded typed speaker-profile card.

    Only ``display_name``, ``language``, ``tone`` and ``style_note`` are
    lawful — unknown keys (``system_prompt`` et al.) raise so guests can
    never smuggle free-form prompt text through a member row. Empty values
    are dropped.
    """
    if not isinstance(raw, dict):
        raise ValueError("member profile must be an object")
    unknown = sorted(set(raw) - set(_PROFILE_KEYS))
    if unknown:
        raise ValueError(f"unknown member profile keys: {unknown!r}")
    out: dict[str, Any] = {}
    for key in ("display_name", "style_note"):
        text = str(raw.get(key) or "").strip()
        if any(ch in text for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"member profile {key} must be one line")
        limit = 80 if key == "display_name" else 120
        if len(text) > limit:
            raise ValueError(f"member profile {key} exceeds {limit} chars")
        if text:
            out[key] = text
    language = str(raw.get("language") or "").strip()
    if language:
        if len(language) > 16 or not _LANGUAGE_RE.fullmatch(language):
            raise ValueError(f"invalid member profile language: {language!r}")
        out["language"] = language
    tone = str(raw.get("tone") or "").strip().lower()
    if tone:
        if tone not in ALLOWED_PROFILE_TONES:
            raise ValueError(
                f"invalid member profile tone: {tone!r} "
                f"(must be one of {sorted(ALLOWED_PROFILE_TONES)!r})"
            )
        out["tone"] = tone
    return out


def _member_id(raw: str) -> str:
    try:
        return _valid_id(raw)
    except ValueError:
        raise ValueError(f"invalid member id: {raw!r}") from None


def _clean_claim_text(raw: Any, key: str) -> str:
    text = str(raw or "").strip()
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"known_as {key} must be one line")
    return text[:160]


def _clean_subject(raw: Any) -> str:
    subject = str(raw or "").strip()
    if not subject:
        raise ValueError("known_as subject is required")
    if any(ch.isspace() for ch in subject) or "\x00" in subject:
        raise ValueError("known_as subject must not contain whitespace")
    return subject[:160]


def validate_known_as_binding(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate one provider binding without conflating identity claim fields.

    ``subject`` is the stable provider-local id. ``username`` is the mutable
    platform handle, ``display_name`` the human presentation claim, and
    ``server_nick`` a guild/chat-scoped presentation claim. They are separate
    fields by design; none of the mutable names is identity evidence.
    """
    if not isinstance(raw, dict):
        raise ValueError("known_as binding must be an object")
    provider = str(raw.get("provider") or "").strip().lower()
    if not _PROVIDER_RE.fullmatch(provider):
        raise ValueError(f"invalid known_as provider: {raw.get('provider')!r}")
    out: dict[str, Any] = {
        "provider": provider,
        "subject": _clean_subject(raw.get("subject")),
    }
    for key in _TEXT_CLAIM_KEYS:
        value = _clean_claim_text(raw.get(key), key)
        if value:
            out[key] = value
    proof = str(raw.get("proof") or "").strip()
    if proof:
        out["proof"] = proof[:80]
    for key in ("valid_from", "revoked_at"):
        value = str(raw.get(key) or "").strip()
        if value:
            if any(ch in value for ch in ("\r", "\n", "\x00")):
                raise ValueError(f"known_as {key} must be one line")
            out[key] = value[:80]
    return out


def _check_known_as(rows: Any) -> list[dict[str, Any]]:
    if rows in (None, ""):
        return []
    if not isinstance(rows, list):
        raise ValueError("known_as must be a list")
    return [validate_known_as_binding(row) for row in rows]


def did_web_known_as_envelope(
    subject: str,
    known_as: Iterable[dict[str, Any]],
    *,
    issuer: str = "",
    envelope_id: str = "",
) -> dict[str, Any]:
    """Return the portable one-identity/many-provider-bindings claim envelope.

    This is intentionally a signed-claim envelope shape, not a public DID
    document. Rich workspace-scoped bindings must not be published into the
    minimal ``did:web`` document itself; the DID document may reference this
    envelope or a hash of it when the operator chooses to publish it.
    """
    did = str(subject or "").strip()
    if not did.startswith("did:web:"):
        raise ValueError("did_web_known_as_envelope subject must be a did:web DID")
    out = {
        "type": "KnownAsEnvelope",
        "version": 1,
        "subject": did,
        "issuer": str(issuer or "").strip() or did,
        "known_as": _check_known_as(list(known_as)),
    }
    ident = str(envelope_id or "").strip()
    if ident:
        out["id"] = ident
    return out


def can_approve(role: str) -> bool:
    """Strict default: only workspace owners/admins decide mutating approvals."""
    return str(role or "").strip().lower() in _ADMIN_ROLES


def can_manage_room(role: str) -> bool:
    """Strict default: room settings are owner/admin actions, not member actions."""
    return str(role or "").strip().lower() in _ADMIN_ROLES


def validate_member_user_id(raw: Any) -> str:
    """Validate the optional first-class user-plane id bound to a member.

    Member ids are workspace-local principals (often device ids); ``user_id``
    is the orthogonal ``<host>/users/<uid>`` plane identity.  The field is
    optional for backwards compatibility, but when present it must use the
    canonical id grammar exactly — a malformed binding is never a weak or
    approximate identity match.
    """
    if not isinstance(raw, str):
        raise ValueError("member user_id must be a string")
    try:
        return _valid_id(raw.strip())
    except ValueError:
        raise ValueError(f"invalid member user_id: {raw!r}") from None


def member_user_id(row: dict[str, Any]) -> str:
    """Canonical user-plane uid bound to one member row, or ``""``.

    This reader is fail-closed: wrong types and malformed ids resolve to no
    binding rather than throwing identity-shaped data at callers.
    """
    if not isinstance(row, dict):
        return ""
    raw = row.get("user_id")
    if raw in (None, ""):
        return ""
    try:
        return validate_member_user_id(raw)
    except ValueError:
        return ""


def _check(row: dict[str, Any]) -> dict[str, Any]:
    uid = _member_id(str(row.get("id") or ""))
    role = str(row.get("role") or "").strip()
    if not role:
        raise ValueError(f"member {uid} has no role")
    out = {"id": uid, "role": role}
    if row.get("user_id") not in (None, ""):
        out["user_id"] = validate_member_user_id(row.get("user_id"))
    did = str(row.get("did") or "").strip()
    if did:
        out["did"] = did
    known_as = _check_known_as(row.get("known_as"))
    if known_as:
        out["known_as"] = known_as
    profile = row.get("profile")
    if isinstance(profile, dict) and profile:
        out["profile"] = validate_member_profile(profile)
    return out


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps({"members": rows}, indent=1, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def read_members(ws: Workspace) -> list[dict[str, Any]]:
    """Member rows ``[{id, role, did?}]``; empty list when absent/corrupt.

    Best-effort listing for display and read-only lookups: row-level
    corruption is silently dropped and file-level corruption reads as an
    empty registry. That makes this API useless for counting members —
    privacy gates and read-modify-write mutations must use
    :func:`read_members_strict`, which refuses to guess.
    """
    path = ws.members
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    rows = data.get("members") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [m for m in rows if isinstance(m, dict) and m.get("id")]


def read_members_strict(ws: Workspace) -> list[dict[str, Any]]:
    """Member rows, or :class:`MembersCorruptError` when the registry is corrupt.

    A missing file is a legitimate empty registry (``[]`` — no rows were
    written yet). An existing file must be exactly the written shape —
    ``{"members": [...]}`` with every row a dict carrying a truthy id.
    Anything else (unreadable, malformed JSON, wrong top-level type, a
    non-list ``members`` value, a non-dict or id-less row) can conceal
    member rows, so it is corruption, never a partially valid listing.
    """
    path = ws.members
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise MembersCorruptError(
            f"members registry is unreadable: {exc}"
        ) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MembersCorruptError(
            f"members registry is malformed JSON: {exc}"
        ) from exc
    rows = data.get("members") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise MembersCorruptError(
            'members registry top level is not {"members": [...]}'
        )
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not row.get("id"):
            raise MembersCorruptError(
                f"members registry row {index} is not a member object"
            )
        if row.get("user_id") not in (None, ""):
            try:
                validate_member_user_id(row.get("user_id"))
            except ValueError as exc:
                raise MembersCorruptError(
                    f"members registry row {index} has malformed user_id"
                ) from exc
    return list(rows)


def _active_binding_key(binding: dict[str, Any]) -> tuple[str, str]:
    return (
        str(binding.get("provider") or "").strip().lower(),
        str(binding.get("subject") or "").strip(),
    )


def _check_unique_active_bindings(rows: list[dict[str, Any]]) -> None:
    seen: dict[tuple[str, str], str] = {}
    for member in rows:
        uid = str(member.get("id") or "")
        for binding in member.get("known_as") or []:
            if not isinstance(binding, dict) or not _binding_active(binding):
                continue
            key = _active_binding_key(binding)
            other = seen.get(key)
            if other is not None:
                raise ValueError(
                    "active known_as binding "
                    f"{key[0]}:{key[1]} is claimed by both {other} and {uid}"
                )
            seen[key] = uid


def write_members(
    ws: Workspace, members: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validate and atomically replace the registry. Returns stored rows."""
    rows = [_check(m) for m in members]
    _check_unique_active_bindings(rows)
    _write(ws.members, rows)
    return rows


def member_role(ws: Workspace, user_id: str) -> str:
    """Role of ``user_id`` in this workspace, or "" when not a member."""
    for m in read_members(ws):
        if m.get("id") == user_id:
            return str(m.get("role") or "")
    return ""


def find_member(ws: Workspace, member_id: str) -> dict[str, Any] | None:
    """Exactly one member row for ``member_id``, else ``None``.

    Duplicate ids are ambiguous legacy/corrupt state and fail closed; they
    never resolve as a first match.  Reads are strict because identity
    resolution must not silently drop rows concealed by registry corruption.
    """
    wanted = str(member_id or "").strip()
    if not wanted:
        return None
    try:
        rows = read_members_strict(ws)
    except (MembersCorruptError, OSError):
        return None
    matches = [m for m in rows if str(m.get("id") or "") == wanted]
    return dict(matches[0]) if len(matches) == 1 else None


def resolve_member_user_id(ws: Workspace, member_id: str) -> str:
    """Resolve member principal -> user-plane uid, never owner-fallback.

    Missing members, unbound rows, malformed bindings, duplicate rows, and a
    corrupt registry all mean no actor plane (``""``).  This deliberately
    does not test whether that uid is initialized on the executing host;
    locality is an execution concern, while this function is the identity
    binding lookup.
    """
    row = find_member(ws, member_id)
    return member_user_id(row or {})


def set_member_user_id(
    ws: Workspace, member_id: str, user_id: str | None
) -> dict[str, Any]:
    """Bind or clear (``None``/``""``) the user-plane uid of one member."""
    uid = _member_id(member_id)
    plane_uid = validate_member_user_id(user_id) if user_id not in (None, "") else ""
    rows = read_members_strict(ws)
    for index, member in enumerate(rows):
        if str(member.get("id") or "") != uid:
            continue
        updated = dict(member)
        if plane_uid:
            updated["user_id"] = plane_uid
        else:
            updated.pop("user_id", None)
        rows[index] = updated
        write_members(ws, rows)
        return dict(rows[index])
    raise KeyError(f"unknown workspace member: {uid}")


def _binding_active(binding: dict[str, Any]) -> bool:
    return not str(binding.get("revoked_at") or "").strip()


def find_member_by_known_as(
    ws: Workspace, provider: str, subject: str | int
) -> dict[str, Any] | None:
    """Find a member through an active ``known_as(provider, subject)`` binding.

    The returned copy carries ``matched_known_as`` for display/attribution;
    that key is caller-local and is never persisted in ``members.json``.
    """
    wanted_provider = str(provider or "").strip().lower()
    wanted_subject = str(subject or "").strip()
    if not wanted_provider or not wanted_subject:
        return None
    matches: list[dict[str, Any]] = []
    for member in read_members(ws):
        rows = member.get("known_as")
        if not isinstance(rows, list):
            continue
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            if (
                str(raw.get("provider") or "").strip().lower() == wanted_provider
                and str(raw.get("subject") or "").strip() == wanted_subject
                and _binding_active(raw)
            ):
                out = dict(member)
                out["matched_known_as"] = dict(raw)
                matches.append(out)
                break
    # Ambiguous identity is not a weak match: fail closed and force the
    # operator to revoke/correct one binding explicitly.
    return matches[0] if len(matches) == 1 else None


def upsert_known_as(
    ws: Workspace, user_id: str, binding: dict[str, Any]
) -> dict[str, Any]:
    """Attach or replace one provider binding on an existing member."""
    uid = _member_id(user_id)
    checked = validate_known_as_binding(binding)
    rows = read_members_strict(ws)
    for idx, member in enumerate(rows):
        if str(member.get("id") or "") != uid:
            continue
        current = [
            validate_known_as_binding(raw)
            for raw in member.get("known_as") or []
            if isinstance(raw, dict)
        ]
        replaced = False
        for pos, old in enumerate(current):
            if (
                old.get("provider") == checked["provider"]
                and old.get("subject") == checked["subject"]
            ):
                current[pos] = checked
                replaced = True
                break
        if not replaced:
            current.append(checked)
        updated = dict(member)
        updated["known_as"] = current
        rows[idx] = updated
        write_members(ws, rows)
        out = dict(updated)
        out["matched_known_as"] = dict(checked)
        return out
    raise KeyError(f"unknown workspace member: {uid}")


def revoke_known_as(
    ws: Workspace,
    user_id: str,
    provider: str,
    subject: str | int,
    *,
    revoked_at: str = "",
) -> bool:
    """Revoke one binding by recording a revocation timestamp, never rewriting it away."""
    uid = _member_id(user_id)
    wanted_provider = str(provider or "").strip().lower()
    wanted_subject = str(subject or "").strip()
    rows = read_members_strict(ws)
    changed = False
    stamp = str(revoked_at or "").strip() or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    for idx, member in enumerate(rows):
        if str(member.get("id") or "") != uid:
            continue
        current = [
            validate_known_as_binding(raw)
            for raw in member.get("known_as") or []
            if isinstance(raw, dict)
        ]
        for pos, binding in enumerate(current):
            if (
                binding.get("provider") == wanted_provider
                and binding.get("subject") == wanted_subject
                and _binding_active(binding)
            ):
                binding = dict(binding)
                binding["revoked_at"] = stamp
                current[pos] = validate_known_as_binding(binding)
                changed = True
                break
        if changed:
            updated = dict(member)
            updated["known_as"] = current
            rows[idx] = updated
            write_members(ws, rows)
            return True
    return False


def set_member_profile(
    ws: Workspace, user_id: str, profile: dict[str, Any] | None
) -> dict[str, Any]:
    """Update or clear (``None``/``{}``) the bounded speaker-profile card of
    an existing member. Raises ``KeyError`` for unknown members."""
    uid = _member_id(user_id)
    checked = validate_member_profile(profile or {})
    rows = read_members_strict(ws)
    for idx, member in enumerate(rows):
        if str(member.get("id") or "") != uid:
            continue
        updated = dict(member)
        if checked:
            updated["profile"] = checked
        else:
            updated.pop("profile", None)
        rows[idx] = updated
        write_members(ws, rows)
        return dict(rows[idx])
    raise KeyError(f"unknown workspace member: {uid}")


def add_member(
    ws: Workspace,
    user_id: str,
    *,
    role: str = "member",
    did: str = "",
    user_plane_id: str = "",
) -> dict[str, Any]:
    """Upsert one member; role/did changes preserve existing bindings.

    ``user_id`` here is the historical member-principal argument.  The
    optional user-plane binding is named ``user_plane_id`` at this API edge
    so callers cannot accidentally conflate the two identities; it persists
    as the first-class members.json ``user_id`` field.

    Reads strict: rewriting the registry from a tolerant read of a corrupt
    file would silently destroy the member rows corruption concealed —
    and a registry rebuilt below two members flips the shared-workspace
    privacy gate open. Repair a corrupt file explicitly instead.
    """
    existing: dict[str, Any] = {}
    rows = []
    for row in read_members_strict(ws):
        if row.get("id") == user_id:
            existing = dict(row)
            continue
        rows.append(row)
    row = _check(
        {
            "id": user_id,
            "role": role,
            "user_id": user_plane_id or str(existing.get("user_id") or ""),
            "did": did or str(existing.get("did") or ""),
            "known_as": existing.get("known_as") or [],
            "profile": existing.get("profile") or {},
        }
    )
    rows.append(row)
    write_members(ws, rows)
    return row


def remove_member(ws: Workspace, user_id: str) -> bool:
    rows = read_members_strict(ws)
    kept = [m for m in rows if m.get("id") != user_id]
    if len(kept) == len(rows):
        return False
    _write(ws.members, kept)
    return True


def migrate_members(
    ws: Workspace, users_path: Path | str | None = None
) -> list[dict[str, Any]]:
    """Map ``<host>/users.json`` onto ``members.json`` (D-members).

    Existing members keep their role; every mapped user missing from the
    registry is appended — nothing is removed. The first mapped user
    becomes ``owner`` when the registry has none yet, the rest land as
    ``member``. Idempotent.
    """
    path = Path(users_path) if users_path else ws.identity
    users: dict[str, Any] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("users"), dict):
                users = data["users"]
        except (OSError, json.JSONDecodeError):
            pass
    rows = read_members_strict(ws)
    have = {str(m.get("id")) for m in rows}
    has_owner = any(m.get("role") == "owner" for m in rows)
    for uid, rec in users.items():
        uid = str(uid or (rec or {}).get("id") or "")
        if not uid or uid in have:
            continue
        try:
            _member_id(uid)
        except ValueError:
            continue
        role = "member" if has_owner else "owner"
        has_owner = True
        rows.append(
            _check(
                {
                    "id": uid,
                    "role": role,
                    "user_id": uid,
                    "did": str((rec or {}).get("did") or ""),
                }
            )
        )
        have.add(uid)
    write_members(ws, rows)
    return read_members_strict(ws)
