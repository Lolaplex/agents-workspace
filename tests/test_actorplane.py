"""Per-turn actor-plane identity resolution tests."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents_workspace import Host  # noqa: E402
from agents_workspace.actorplane import (  # noqa: E402
    actor_uid,
    build_memory_context,
    clean_actor_uid,
    merge_actor_tuple,
    owner_actor,
    portable_memory_context,
    resolve_actor_device,
    resolve_actor_plane_uid,
    resolve_edge_actor,
    resolve_request_actor,
)
from agents_workspace.members import write_members  # noqa: E402


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path / "host")


def _plane_user(host, uid: str):
    return host.user(uid).init()


def _members(ws, rows):
    write_members(ws, rows)
    return rows


class _Handler:
    def __init__(self, headers=None, ctx=None):
        self.headers = headers or {}
        self._ctx = ctx or {}

    def _auth_ctx(self):
        return self._ctx


def test_clean_actor_uid_and_actor_uid_shapes():
    assert clean_actor_uid(" u_valid-1 ") == "u_valid-1"
    assert clean_actor_uid("") == ""
    assert clean_actor_uid(None) == ""
    assert clean_actor_uid("bad id") == ""
    assert clean_actor_uid("../u_valid") == ""
    assert actor_uid({"uid": "u_valid_1"}) == "u_valid_1"
    assert actor_uid({"uid": "bad id"}) == ""
    assert actor_uid("u_plain") == "u_plain"
    assert actor_uid({}) == ""


def test_resolve_actor_plane_uid_explicit_member_and_legacy_bridge(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    _members(ws, [{"id": "dev-guest", "role": "member", "user_id": guest.id}])

    assert resolve_actor_plane_uid(ws, {"uid": guest.id}) == guest.id
    assert resolve_actor_plane_uid(ws, {"member_id": "dev-guest"}) == guest.id
    assert resolve_actor_plane_uid(ws, {"user_id": "dev-guest"}) == guest.id
    assert resolve_actor_plane_uid(ws, guest.id) == guest.id
    assert resolve_actor_plane_uid(ws, {"member_id": "missing"}) == ""
    assert resolve_actor_plane_uid(ws, {"uid": "bad id"}) == ""


def test_resolve_edge_actor_device_cookie_and_known_as(host):
    guest = _plane_user(host, "u_guest0000001")
    web = _plane_user(host, "u_web00000001")
    ws = host.create("w1")
    _members(ws, [
        {"id": "dev-guest", "role": "member", "user_id": guest.id},
        {
            "id": "dev-web",
            "role": "member",
            "user_id": web.id,
            "known_as": [{"provider": "web", "subject": "cypoe"}],
        },
    ])

    assert resolve_edge_actor(ws, {"kind": "device", "device_id": "dev-guest"}) == {
        "member_id": "dev-guest",
        "uid": guest.id,
    }
    assert resolve_edge_actor(ws, {"kind": "cookie", "user": "cypoe"}) == {
        "member_id": "dev-web",
        "uid": web.id,
    }
    assert resolve_edge_actor(ws, {"kind": "cookie", "user": "dev-guest"}) == {
        "member_id": "dev-guest",
        "uid": guest.id,
    }
    assert resolve_edge_actor(ws, {"kind": "admin"}) == {}
    assert resolve_edge_actor(ws, {"kind": "device", "device_id": "missing"}) == {}
    assert resolve_edge_actor(None, {"kind": "device", "device_id": "dev-guest"}) == {}
    assert resolve_edge_actor(ws, None) == {}


def test_resolve_edge_actor_unbound_duplicate_and_corrupt_registry_fail_closed(host):
    ws = host.create("w1")
    _members(ws, [{"id": "dev-guest", "role": "member"}])
    ctx = {"kind": "device", "device_id": "dev-guest"}
    assert resolve_edge_actor(ws, ctx) == {}

    _members(ws, [
        {"id": "dev-guest", "role": "member", "user_id": "u_guest0000001"},
        {"id": "dev-guest", "role": "member", "user_id": "u_guest0000001"},
    ])
    assert resolve_edge_actor(ws, ctx) == {}

    ws.members.write_text("{corrupt", encoding="utf-8")
    assert resolve_edge_actor(ws, ctx) == {}


def test_merge_actor_tuple_erases_client_plane_claims():
    existing = {
        "provider": "discord",
        "subject": "123",
        "member_id": "dev-attacker",
        "uid": "u_attacker000",
        "user_id": "legacy-attacker",
    }
    out = merge_actor_tuple(existing, {"member_id": "dev-guest", "uid": "u_guest0000001"})
    assert out == {
        "provider": "discord",
        "subject": "123",
        "member_id": "dev-guest",
        "uid": "u_guest0000001",
    }
    assert merge_actor_tuple(existing, {}) == {
        "provider": "discord",
        "subject": "123",
    }
    assert merge_actor_tuple(None, {"uid": "u_guest0000001"}) == {"uid": "u_guest0000001"}


def test_resolve_request_actor_direct_edge_ignores_fallback_claims(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    _members(ws, [{"id": "dev-guest", "role": "member", "user_id": guest.id}])
    direct = _Handler(ctx={"kind": "device", "device_id": "dev-guest", "role": "ws_member"})

    assert resolve_request_actor(
        ws,
        direct,
        fallback_actor={"uid": "u_attacker000", "member_id": "dev-owner"},
    ) == {"member_id": "dev-guest", "uid": guest.id}
    assert resolve_request_actor(ws, _Handler(), fallback_actor={"uid": guest.id}) == {}


def test_resolve_request_actor_trusted_hop_and_fail_closed_wire_claims(host):
    ws = host.create("w1")
    uid = "u_guest0000001"
    admin_headers = {"X-Klanker-Hop": "1", "X-Caller-Actor": uid}
    admin = _Handler(admin_headers, {"kind": "admin"})

    assert resolve_request_actor(
        ws,
        admin,
        fallback_actor={"uid": uid, "member_id": "dev-guest"},
    ) == {"member_id": "dev-guest", "uid": uid}

    malformed = _Handler(
        {"X-Klanker-Hop": "1", "X-Caller-Actor": "bad id"},
        {"kind": "admin"},
    )
    assert resolve_request_actor(ws, malformed, fallback_actor={"uid": uid}) == {}

    contradictory = _Handler(admin_headers, {"kind": "admin"})
    assert resolve_request_actor(
        ws,
        contradictory,
        fallback_actor={"uid": "u_other00000001", "member_id": "dev-guest"},
    ) == {}

    host_device = _Handler(admin_headers, {"kind": "device", "role": "host"})
    assert resolve_request_actor(
        ws,
        host_device,
        fallback_actor={"uid": uid, "member_id": "dev-guest"},
    ) == {"member_id": "dev-guest", "uid": uid}


def test_resolve_request_actor_member_cannot_spoof_trusted_hop(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    _members(ws, [{"id": "dev-guest", "role": "member", "user_id": guest.id}])
    spoofed = _Handler(
        {"X-Klanker-Hop": "1", "X-Caller-Actor": "u_attacker000"},
        {"kind": "device", "device_id": "dev-guest", "role": "ws_member"},
    )
    assert resolve_request_actor(
        ws,
        spoofed,
        fallback_actor={"uid": "u_attacker000", "member_id": "dev-owner"},
    ) == {"member_id": "dev-guest", "uid": guest.id}


def test_owner_actor_explicit_cli_resolution_not_fallback(host):
    owner = host.ensure_owner_user()
    ws = host.create("w1")
    _members(ws, [{"id": "dev-owner", "role": "owner", "user_id": owner.id}])
    assert owner_actor(ws) == {"uid": owner.id, "member_id": "dev-owner"}

    owner.user_file.unlink()
    assert owner_actor(ws) == {}


def test_build_memory_context_actor_env_container_and_portable(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    actor = {"member_id": "dev-guest", "uid": guest.id}

    ctx = build_memory_context(ws, actor)
    assert ctx == {
        "uid": guest.id,
        "plane_dir": str(guest.dir),
        "source": "local",
        "declared_planeless": False,
    }
    assert portable_memory_context(ctx) == {
        "uid": guest.id,
        "plane_dir": f"users/{guest.id}",
        "source": "local",
        "declared_planeless": False,
    }
    assert build_memory_context(ws, actor, source="routed")["source"] == "routed"
    assert build_memory_context(ws, {"uid": "u_missing000"})["source"] == "none"
    assert build_memory_context(ws, None, env={})["source"] == "none"
    assert build_memory_context(ws, None, declared_planeless=True) == {
        "uid": None,
        "plane_dir": None,
        "source": "none",
        "declared_planeless": True,
    }

    by_uid = build_memory_context(ws, None, env={"AGENTS_USER": guest.id})
    assert by_uid["uid"] == guest.id
    by_dir = build_memory_context(ws, None, env={"AGENTS_USER_DIR": str(guest.dir)})
    assert by_dir["uid"] == guest.id
    mismatched = build_memory_context(
        ws,
        None,
        env={"AGENTS_USER": guest.id, "AGENTS_USER_DIR": str(host.users_dir / "u_missing000")},
    )
    assert mismatched["source"] == "none"

    container = host.create("containerws", isolation="container")
    assert build_memory_context(container, actor)["source"] == "none"


def test_portable_memory_context_sanitizes_uid_source_and_planeless():
    assert portable_memory_context({
        "uid": "bad id",
        "plane_dir": "C:/private/path",
        "source": "local",
        "declared_planeless": True,
    }) == {
        "uid": None,
        "plane_dir": None,
        "source": "none",
        "declared_planeless": True,
    }
    assert portable_memory_context({"uid": "u_valid", "source": "bogus"}) == {
        "uid": "u_valid",
        "plane_dir": "users/u_valid",
        "source": "none",
        "declared_planeless": False,
    }
    assert portable_memory_context(None) == {
        "uid": None,
        "plane_dir": None,
        "source": "none",
        "declared_planeless": False,
    }


def test_resolve_actor_device_prefers_member_connected_then_sorted(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    host.update_workspace(
        "w1",
        sync_policy="shared",
        sync_hosts=["dev-z", "dev-a", "dev-guest"],
    )
    ws = host.workspace("w1")
    _members(ws, [
        {"id": "dev-guest", "role": "member", "user_id": guest.id},
        {"id": "dev-z", "role": "member", "user_id": guest.id},
        {"id": "dev-a", "role": "member", "user_id": guest.id},
        {"id": "dev-other", "role": "member", "user_id": "u_other00000001"},
    ])

    actor = {"member_id": "dev-guest", "uid": guest.id}
    assert resolve_actor_device(ws, actor, connected=["dev-z"]) == "dev-z"
    assert resolve_actor_device(ws, actor, connected=["dev-guest", "dev-z"]) == "dev-guest"
    assert resolve_actor_device(ws, {"uid": guest.id}, connected=["dev-z"]) == "dev-z"
    assert resolve_actor_device(ws, {"uid": guest.id}, connected=[]) == "dev-a"
    assert resolve_actor_device(ws, {"uid": "u_other00000001"}, connected=[]) == ""
    assert resolve_actor_device(ws, {"member_id": "dev-outside", "uid": guest.id}) == "dev-a"
    assert resolve_actor_device(None, actor) == ""
