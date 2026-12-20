"""EffectiveDeviceSet uid-membership compiler tests."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents_workspace.membership import (  # noqa: E402
    UserDeviceRecord,
    WsMemberRecord,
    resolve_effective_devices,
    resolve_user_workspace_ids,
)


def member(uid: str, role: str = "owner", status: str = "active") -> WsMemberRecord:
    return WsMemberRecord(uid=uid, role=role, status=status)


def device(
    device_id: str,
    uid: str,
    *,
    status: str = "active",
    excluded: frozenset[str] = frozenset(),
    sync_mode: str = "full",
) -> UserDeviceRecord:
    return UserDeviceRecord(
        device_id=device_id,
        uid=uid,
        status=status,
        excluded_workspaces=excluded,
        sync_mode=sync_mode,
    )


def test_empty_membership_never_opens_workspace():
    devices = {"alice": [device("alice-pc", "alice")]}
    assert resolve_effective_devices("ws1", [], devices) == frozenset()
    assert resolve_effective_devices("ws1", (), devices) == frozenset()


def test_owner_only_workspace_compiles_all_active_owner_devices():
    members = [member("alice")]
    devices = {
        "alice": [
            device("alice-pc", "alice"),
            device("alice-vps", "alice"),
            device("alice-revoked", "alice", status="revoked"),
        ]
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset(
        {"alice-pc", "alice-vps"}
    )


def test_shared_workspace_unions_alice_and_bob_but_never_charlie():
    members = [member("alice"), member("bob", role="member")]
    devices = {
        "alice": [device("alice-pc", "alice"), device("alice-phone", "alice")],
        "bob": [device("bob-laptop", "bob"), device("bob-vps", "bob")],
        "charlie": [device("charlie-pc", "charlie")],
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset(
        {"alice-pc", "alice-phone", "bob-laptop", "bob-vps"}
    )


def test_guest_member_contributes_devices_and_invalid_roles_do_not():
    members = [
        member("alice", role="guest"),
        member("mallory", role="admin"),
        member("", role="member"),
    ]
    devices = {
        "alice": [device("alice-pc", "alice")],
        "mallory": [device("mallory-pc", "mallory")],
        "": [device("empty-pc", "")],
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset({"alice-pc"})


def test_cross_uid_spoofing_device_is_rejected_fail_closed():
    members = [member("alice"), member("bob", role="member")]
    devices = {
        "alice": [device("alice-pc", "alice")],
        "bob": [
            device("bob-laptop", "bob"),
            device("alice-key-clone", "alice"),
            device("foreign-claim", "charlie"),
        ],
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset(
        {"alice-pc", "bob-laptop"}
    )


def test_device_revoke_removes_it_atomically_across_all_workspaces():
    members = [member("alice")]
    devices = {"alice": [device("alice-pc", "alice"), device("lost", "alice", status="revoked")]}
    for ws_id in ("ws1", "ws2", "shared"):
        assert resolve_effective_devices(ws_id, members, devices) == frozenset({"alice-pc"})


def test_member_revoke_or_removal_removes_all_devices_of_that_uid():
    devices = {
        "alice": [device("alice-pc", "alice")],
        "bob": [device("bob-pc", "bob"), device("bob-phone", "bob")],
    }
    active = [member("alice"), member("bob", role="member")]
    assert "bob-pc" in resolve_effective_devices("ws1", active, devices)

    revoked = [member("alice"), member("bob", role="member", status="revoked")]
    assert resolve_effective_devices("ws1", revoked, devices) == frozenset({"alice-pc"})

    removed = [member("alice")]
    assert resolve_effective_devices("ws1", removed, devices) == frozenset({"alice-pc"})


def test_require_active_member_false_is_explicit_legacy_escape_only():
    members = [member("alice"), member("bob", role="member", status="revoked")]
    devices = {"alice": [device("a", "alice")], "bob": [device("b", "bob")]}
    assert resolve_effective_devices("ws1", members, devices) == frozenset({"a"})
    assert resolve_effective_devices(
        "ws1", members, devices, require_active_member=False
    ) == frozenset({"a", "b"})


def test_replicated_and_local_per_device_opt_out_exclude_only_that_device():
    members = [member("alice"), member("bob", role="member")]
    devices = {
        "alice": [device("alice-pc", "alice", excluded=frozenset({"ws1"})), device("alice-vps", "alice")],
        "bob": [device("bob-pc", "bob"), device("bob-vps", "bob")],
    }
    assert resolve_effective_devices(
        "ws1", members, devices, local_exclusions={"bob-pc": {"ws1"}}
    ) == frozenset({"alice-vps", "bob-vps"})
    assert resolve_effective_devices(
        "ws2", members, devices, local_exclusions={"bob-pc": {"ws1"}}
    ) == frozenset({"alice-pc", "alice-vps", "bob-pc", "bob-vps"})


def test_sync_mode_excluded_excludes_only_that_device():
    members = [member("alice")]
    devices = {
        "alice": [
            device("alice-pc", "alice", sync_mode="excluded"),
            device("alice-vps", "alice", sync_mode="metadata-only"),
        ]
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset({"alice-vps"})


def test_user_workspace_ids_filters_foreign_inactive_and_device_exclusions():
    rows = [
        {"ws_id": "own", "uid": "alice", "status": "active", "role": "owner"},
        {"ws_id": "shared", "uid": "alice", "status": "active", "role": "member"},
        {"workspace_id": "foreign", "uid": "bob", "status": "active", "role": "owner"},
        {"ws_id": "left", "uid": "alice", "status": "revoked", "role": "member"},
        {"ws_id": "bad-role", "uid": "alice", "status": "active", "role": "admin"},
        {"ws_id": "opted-out", "uid": "alice", "status": "active", "role": "owner"},
        "legacy-local",
    ]
    assert resolve_user_workspace_ids("alice", rows, device_exclusions={"opted-out"}) == frozenset(
        {"own", "shared", "legacy-local"}
    )
    assert resolve_user_workspace_ids("", rows) == frozenset()


def test_records_are_immutable():
    row = device("alice-pc", "alice")
    with pytest.raises(Exception):
        row.device_id = "changed"  # type: ignore[misc]


def test_malformed_uid_uppercase_status_and_unknown_sync_mode_close_rows():
    members = [
        member("bad uid", role="owner"),
        member("alice", role="owner", status="ACTIVE"),
        member("bob", role="member"),
    ]
    devices = {
        "bad uid": [device("bad-pc", "bad uid")],
        "alice": [device("alice-pc", "alice")],
        "bob": [device("bob-pc", "bob", sync_mode="unexpected")],
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset()


def test_duplicate_revocation_rows_dominate_active_rows_fail_closed():
    members = [
        member("alice", role="owner"),
        member("alice", role="member", status="revoked"),
    ]
    devices = {
        "alice": [
            device("alice-pc", "alice"),
            device("alice-pc", "alice", status="revoked"),
        ]
    }
    assert resolve_effective_devices("ws1", members, devices) == frozenset()


def test_malformed_workspace_id_compiles_closed():
    members = [member("alice")]
    devices = {"alice": [device("alice-pc", "alice")]}
    assert resolve_effective_devices("bad ws", members, devices) == frozenset()
    assert resolve_effective_devices("", members, devices) == frozenset()
