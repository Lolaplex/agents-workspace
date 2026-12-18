"""User-plane resolution and privacy-boundary helper tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents_workspace import Host  # noqa: E402
from agents_workspace.members import add_member, write_members  # noqa: E402
from agents_workspace.userplane import (  # noqa: E402
    UserPlaneUnavailable,
    hardened_workspace_env,
    is_container_workspace,
    is_shared_workspace,
    resolve_or_create_user,
    user_memory_candidates,
    user_plane_memory,
    workspace_from_dir,
)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path / "host")


def _plane_user(host, uid: str):
    return host.user(uid).init()


def _clear_user_env(monkeypatch):
    monkeypatch.delenv("AGENTS_USER", raising=False)
    monkeypatch.delenv("AGENTS_USER_DIR", raising=False)


def test_is_shared_workspace_fail_closed(host):
    ws = host.create("w1")
    assert not is_shared_workspace(ws)
    host.update_workspace("w1", sync_policy="shared")
    assert is_shared_workspace(host.workspace("w1"))

    class Broken:
        def is_shared(self):
            raise RuntimeError("corrupt")

    assert is_shared_workspace(Broken())


def test_is_container_workspace_manifest_and_shared_default_env(host):
    local = host.create("localws")
    container = host.create("containerws", isolation="container")
    assert not is_container_workspace(local, env={})
    assert is_container_workspace(container, env={})
    host.update_workspace("localws", sync_policy="shared")
    shared = host.workspace("localws")
    assert is_container_workspace(
        shared,
        env={"AGENTS_WS_DEFAULT_SHARED_ISOLATION": "container"},
    )


def test_user_plane_memory_actor_wins_and_never_owner_falls_back(host, monkeypatch):
    _clear_user_env(monkeypatch)
    owner = host.ensure_owner_user()
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    host.update_workspace("w1", sync_policy="shared")
    ws = host.workspace("w1")

    env = {"AGENTS_USER": owner.id, "AGENTS_USER_DIR": str(owner.dir)}
    assert user_plane_memory(ws, env=env, actor={"uid": guest.id}) == guest.memory
    assert user_plane_memory(ws, env=env, actor={"uid": "u_missing000"}) is None
    assert user_plane_memory(ws, env=env, actor={}) is None
    assert user_plane_memory(ws, env=env) is None, "shared workspace has no ambient plane"


def test_user_plane_memory_solo_env_and_owner_legacy_paths(host, monkeypatch):
    _clear_user_env(monkeypatch)
    owner = host.ensure_owner_user()
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")

    assert user_plane_memory(ws, env={}) == owner.memory
    assert user_plane_memory(ws, env={"AGENTS_USER": guest.id}) == guest.memory
    assert user_plane_memory(ws, env={"AGENTS_USER_DIR": str(guest.dir)}) == guest.memory
    assert user_plane_memory(ws, env={"AGENTS_USER": "u_missing000"}) is None
    missing_dir = host.users_dir / "u_missing000"
    assert user_plane_memory(ws, env={"AGENTS_USER_DIR": str(missing_dir)}) is None
    assert user_plane_memory(None, env={}) is None


def test_user_plane_memory_container_is_always_planeless(host):
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1", isolation="container")
    assert user_plane_memory(ws, env={}, actor={"uid": guest.id}) is None


def test_hardened_env_resolvable_actor_gets_exact_shared_plane(host):
    owner = host.ensure_owner_user()
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    host.update_workspace("w1", sync_policy="shared")
    ws = host.workspace("w1")
    write_members(ws, [
        {"id": "dev-owner", "role": "owner", "user_id": owner.id},
        {"id": "dev-guest", "role": "member", "user_id": guest.id},
    ])

    env = hardened_workspace_env(
        ws,
        base={"AGENTS_USER": owner.id, "AGENTS_USER_DIR": str(owner.dir)},
        actor={"member_id": "dev-guest", "uid": guest.id},
    )
    assert env["AGENTS_USER"] == guest.id
    assert env["AGENTS_USER_DIR"] == str(guest.dir)
    assert env["AGENTS_USER_DIR"] != str(owner.dir)
    assert env["AGENTS_WORKDIR_LOCK"] == "1"


def test_hardened_env_container_and_planeless_actors_strip_inherited_plane(host):
    owner = host.ensure_owner_user()
    guest = _plane_user(host, "u_guest0000001")
    base = {"AGENTS_USER": owner.id, "AGENTS_USER_DIR": str(owner.dir)}

    container = host.create("containerws", isolation="container")
    env = hardened_workspace_env(container, base=base, actor={"uid": guest.id})
    assert "AGENTS_USER" not in env
    assert "AGENTS_USER_DIR" not in env

    ws = host.create("w1")
    host.update_workspace("w1", sync_policy="shared")
    ws = host.workspace("w1")
    for actor in (None, {}, {"member_id": "dev-guest"}, {"uid": "u_missing000"}):
        env = hardened_workspace_env(ws, base=base, actor=actor)
        assert "AGENTS_USER" not in env
        assert "AGENTS_USER_DIR" not in env

    local = host.create("localws")
    env = hardened_workspace_env(local, base=base, actor={"uid": guest.id}, role="container")
    assert "AGENTS_USER" not in env
    assert "AGENTS_USER_DIR" not in env


def test_hardened_env_member_rows_make_legacy_room_shared_and_locked(host):
    host.ensure_owner_user()
    ws = host.create("w1")
    host.update_workspace("w1", sync_policy="synced")
    add_member(ws, "dev-owner", role="owner")
    add_member(ws, "dev-guest", role="member")
    env = hardened_workspace_env(host.workspace("w1"), base={})
    assert env["AGENTS_WORKDIR_LOCK"] == "1"
    assert "AGENTS_USER" not in env
    assert "AGENTS_USER_DIR" not in env


def test_user_memory_candidates_container_and_unresolvable_actor_empty(host, monkeypatch):
    _clear_user_env(monkeypatch)
    host.ensure_owner_user()
    ws = host.create("w1", isolation="container")
    ws.memory.mkdir(parents=True, exist_ok=True)
    (ws.memory / "USER.md").write_text("# legacy\n", encoding="utf-8")
    assert user_memory_candidates(ws) == []

    solo = host.create("solo")
    assert user_memory_candidates(solo, actor={"uid": "u_missing000"}) == []


def test_user_memory_candidates_actor_plane_and_owner_only_legacy_fallback(host, monkeypatch):
    _clear_user_env(monkeypatch)
    owner = host.ensure_owner_user()
    guest = _plane_user(host, "u_guest0000001")
    ws = host.create("w1")
    ws.memory.mkdir(parents=True, exist_ok=True)

    owner_rows = user_memory_candidates(ws, actor={"uid": owner.id})
    assert owner_rows[:2] == [owner.memory / "USER.md", owner.memory / "profile.md"]
    assert ws.memory / "USER.md" in owner_rows
    assert ws.memory / "profile.md" in owner_rows
    assert ws.memory / "user" / "USER.md" in owner_rows
    assert host.dir / "memory" / "USER.md" in owner_rows

    guest_rows = user_memory_candidates(ws, actor={"uid": guest.id})
    assert guest_rows == [guest.memory / "USER.md", guest.memory / "profile.md"]


def test_user_memory_candidates_solo_legacy_order_and_shared_empty(host, monkeypatch):
    _clear_user_env(monkeypatch)
    owner = host.ensure_owner_user()
    ws = host.create("w1")
    rows = user_memory_candidates(ws)
    assert rows[:2] == [owner.memory / "USER.md", owner.memory / "profile.md"]
    assert rows[2:5] == [
        ws.memory / "USER.md",
        ws.memory / "profile.md",
        ws.memory / "user" / "USER.md",
    ]
    assert rows[-1] == host.dir / "memory" / "USER.md"
    assert len(rows) == len({str(path) for path in rows})

    host.update_workspace("w1", sync_policy="shared")
    assert user_memory_candidates(host.workspace("w1")) == []


def test_resolve_or_create_user_owner_and_registered_explicit_user(host):
    owner = resolve_or_create_user(host, "")
    assert owner.user_file.is_file()
    for raw in ("local", "web", ""):
        assert resolve_or_create_user(host, raw).id == owner.id

    uid = "u_guest0000001"
    host.users_file().write_text(
        json.dumps({"users": {uid: {"did": "did:web:guest"}}}) + "\n",
        encoding="utf-8",
    )
    guest = resolve_or_create_user(host, uid)
    assert guest.id == uid
    assert guest.did == "did:web:guest"
    assert guest.user_file.is_file()


def test_resolve_or_create_user_unavailable_api_is_loud():
    class MissingAPI:
        pass

    with pytest.raises(UserPlaneUnavailable):
        resolve_or_create_user(MissingAPI(), "")


def test_workspace_from_dir_roundtrip_and_rejects_foreign_shapes(host, tmp_path):
    ws = host.create("w1")
    assert workspace_from_dir(ws.dir).id == "w1"
    assert workspace_from_dir(ws.dir / "work").id == "w1"
    assert workspace_from_dir(tmp_path) is None
    assert workspace_from_dir(None) is None
    assert workspace_from_dir(host.dir / "workspaces" / "missing") is None
