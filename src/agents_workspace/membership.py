"""Pure uid-membership to effective-device compilation.

Workspace membership is user-plane authoritative (``uid``); devices are
paired, revocable replicas of those users.  This module is deliberately a
pure compiler seam: it performs no I/O, reads no environment, and never
falls back to an open default when input rows are malformed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

MEMBER_ROLES = frozenset({"owner", "member", "guest"})
MEMBER_STATUSES = frozenset({"active", "revoked"})
DEVICE_STATUSES = frozenset({"active", "revoked"})
DEVICE_SYNC_MODES = frozenset({"full", "metadata-only", "excluded"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _valid_uid(value: Any) -> str:
    text = _text(value)
    return text if _ID_RE.fullmatch(text) else ""


def _field(row: Any, name: str, default: Any = "") -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _iter_texts(value: Any) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, Mapping):
        return ()
    try:
        rows = tuple(value)
    except TypeError:
        return ()
    return tuple(text for text in (_text(row) for row in rows) if text)


@dataclass(frozen=True)
class WsMemberRecord:
    """One user-plane workspace membership row.

    ``role`` is canonically ``owner``/``member``/``guest`` and ``status``
    ``active``/``revoked``.  The compiler independently re-checks both fields
    so malformed replicated rows fail closed instead of opening access.
    """

    uid: str
    role: str
    status: str = "active"

    def __post_init__(self) -> None:
        object.__setattr__(self, "uid", _text(self.uid))
        object.__setattr__(self, "role", _text(self.role))
        object.__setattr__(self, "status", _text(self.status))


@dataclass(frozen=True)
class UserDeviceRecord:
    """One paired device replica owned by exactly one user-plane uid."""

    device_id: str
    uid: str
    pubkey: str = ""
    label: str = ""
    status: str = "active"
    excluded_workspaces: frozenset[str] = frozenset()
    sync_mode: str = "full"

    def __post_init__(self) -> None:
        object.__setattr__(self, "device_id", _text(self.device_id))
        object.__setattr__(self, "uid", _text(self.uid))
        object.__setattr__(self, "pubkey", _text(self.pubkey))
        object.__setattr__(self, "label", _text(self.label))
        object.__setattr__(self, "status", _text(self.status))
        object.__setattr__(
            self,
            "excluded_workspaces",
            frozenset(_iter_texts(self.excluded_workspaces)),
        )
        object.__setattr__(self, "sync_mode", _text(self.sync_mode))


def _member_parts(member: Any) -> tuple[str, str, str]:
    return (
        _text(_field(member, "uid")),
        _text(_field(member, "role")),
        _text(_field(member, "status", "active")),
    )


def _device_parts(device: Any) -> tuple[str, str, str, str, frozenset[str]]:
    return (
        _text(_field(device, "device_id")),
        _text(_field(device, "uid")),
        _text(_field(device, "status", "active")),
        _text(_field(device, "sync_mode", "full")),
        frozenset(_iter_texts(_field(device, "excluded_workspaces", ()))),
    )


def resolve_effective_devices(
    ws_id: str,
    ws_members: Iterable[WsMemberRecord],
    user_devices_by_uid: Mapping[str, Iterable[UserDeviceRecord]],
    *,
    local_exclusions: Mapping[str, Iterable[str]] | None = None,
    require_active_member: bool = True,
) -> frozenset[str]:
    """Compile the exact transport device set allowed for ``ws_id``.

    The result is derived solely from active user membership intersected with
    active devices strictly owned by the same uid.  Empty or malformed input
    compiles closed.  Device-level exclusion is the union of the replicated
    per-device opt-out, host-local exclusions, and excluded or unknown sync
    modes.
    """
    workspace_id = _text(ws_id)
    if not workspace_id or not _ID_RE.fullmatch(workspace_id):
        return frozenset()
    try:
        members = tuple(ws_members or ())
    except TypeError:
        return frozenset()
    if not members:
        return frozenset()
    if not isinstance(user_devices_by_uid, Mapping):
        return frozenset()

    parsed_members = tuple(_member_parts(member) for member in members)
    revoked_member_uids = {
        member_uid
        for member_uid, _role, member_status in parsed_members
        if _valid_uid(member_uid) and member_status == "revoked"
    }

    effective: set[str] = set()
    for member_uid, role, member_status in parsed_members:
        if not _valid_uid(member_uid) or role not in MEMBER_ROLES:
            continue
        if member_status not in MEMBER_STATUSES:
            continue
        if require_active_member and member_status != "active":
            continue
        if require_active_member and member_uid in revoked_member_uids:
            continue
        try:
            devices = tuple(user_devices_by_uid.get(member_uid) or ())
        except TypeError:
            continue
        parsed_devices = tuple(_device_parts(device) for device in devices)
        revoked_device_ids = {
            device_id
            for device_id, device_uid, device_status, _sync_mode, _excluded in parsed_devices
            if device_id and device_uid == member_uid and device_status == "revoked"
        }
        for device_id, device_uid, device_status, sync_mode, excluded in parsed_devices:
            if not device_id or device_uid != member_uid:
                continue
            if device_id in revoked_device_ids:
                continue
            if device_status != "active" or sync_mode not in {"full", "metadata-only"}:
                continue
            if workspace_id in excluded:
                continue
            local_rows: Iterable[str] = ()
            if isinstance(local_exclusions, Mapping):
                try:
                    local_rows = local_exclusions.get(device_id) or ()
                except Exception:  # noqa: BLE001 - malformed exclusion state closes only this row
                    local_rows = (workspace_id,)
            if workspace_id in _iter_texts(local_rows):
                continue
            effective.add(device_id)
    return frozenset(effective)


def _workspace_record_parts(record: Any) -> tuple[str, str, str, str]:
    if isinstance(record, str):
        return record.strip(), "", "active", ""
    ws_id = ""
    for key in ("workspace_id", "ws_id", "id"):
        ws_id = _text(_field(record, key))
        if ws_id:
            break
    uid = _text(_field(record, "uid")) or _text(_field(record, "user_id"))
    status = _text(_field(record, "status", "active"))
    role = _text(_field(record, "role"))
    return ws_id, uid, status, role


def resolve_user_workspace_ids(
    uid: str,
    user_ws_records: Iterable[Any],
    device_exclusions: Iterable[str] = (),
) -> frozenset[str]:
    """Compile workspace ids a replica device should auto-subscribe to.

    ``user_ws_records`` is the user-plane catalog for one identity.  Rows may
    be plain workspace-id strings or mapping/dataclass-style records carrying
    ``workspace_id``/``ws_id``/``id`` plus optional ``uid``, ``status`` and
    ``role`` claims.  Explicit foreign uid claims, inactive rows, malformed
    roles, and per-device exclusions never subscribe.
    """
    wanted_uid = _valid_uid(uid)
    if not wanted_uid:
        return frozenset()
    exclusions = frozenset(_iter_texts(device_exclusions))
    try:
        rows = tuple(user_ws_records or ())
    except TypeError:
        return frozenset()
    out: set[str] = set()
    for record in rows:
        ws_id, row_uid, status, role = _workspace_record_parts(record)
        if not ws_id or not _ID_RE.fullmatch(ws_id) or ws_id in exclusions:
            continue
        if row_uid and (not _valid_uid(row_uid) or row_uid != wanted_uid):
            continue
        if status != "active":
            continue
        if role and role not in MEMBER_ROLES:
            continue
        out.add(ws_id)
    return frozenset(out)


__all__ = [
    "DEVICE_STATUSES",
    "DEVICE_SYNC_MODES",
    "MEMBER_ROLES",
    "MEMBER_STATUSES",
    "UserDeviceRecord",
    "WsMemberRecord",
    "resolve_effective_devices",
    "resolve_user_workspace_ids",
]
