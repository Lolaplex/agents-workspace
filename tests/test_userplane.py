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
    ensure_main_client,
    ensure_specialist_roles,
    hardened_workspace_env,
    is_container_workspace,
    is_shared_workspace,
    list_user_specialists,
    migrate_main_client_plane,
    read_main_client,
    resolve_or_create_user,
    update_main_client,
    write_user_specialist,
    delete_user_specialist,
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


def test_main_client_schema_seed_update_and_immutable_identity(host):
    owner = host.ensure_owner_user()
    ws = host.create("w1")
    manifest = ws.personas / "default" / "persona.json"
    manifest.write_text(
        json.dumps(
            {
                "id": "default",
                "name": "Felix Prime",
                "system_append": "Coordinate specialists first.",
                "model": "orchestrator-large",
                "voice_profile": {"provider": "azure", "voice": "de-DE"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    seeded = migrate_main_client_plane(host, user=owner, workspaces=[ws])
    row = seeded["main_client"]
    assert seeded["created"] is True
    assert row["id"] == "main_client"
    assert row["name"] == "Felix Prime"
    assert row["system_prompt"] == "Coordinate specialists first."
    assert row["default_model"] == "orchestrator-large"
    assert row["voice_profile"] == {"provider": "azure", "voice": "de-DE"}
    assert (owner.dir / "main_client.json").is_file()

    again = ensure_main_client(owner, seed_persona={"name": "Ignored"})
    assert again["name"] == "Felix Prime"
    updated = update_main_client(
        owner,
        {"name": "Klanker Prime", "avatar": "🜏", "system_prompt": "Route work."},
    )
    assert updated["name"] == "Klanker Prime"
    assert updated["avatar"] == "🜏"
    assert updated["created_at"] == row["created_at"]
    with pytest.raises(ValueError, match="unknown or immutable"):
        update_main_client(owner, {"id": "other"})
    with pytest.raises(ValueError, match="voice_profile"):
        update_main_client(owner, {"voice_profile": "bad"})


def test_main_client_corrupt_file_fails_closed_and_update_is_loud(host):
    owner = host.ensure_owner_user()
    owner.main_client_file.write_text('{"id":"other"}\n', encoding="utf-8")
    assert read_main_client(owner) is None
    with pytest.raises(ValueError, match="main_client.id"):
        ensure_main_client(owner)


def test_specialist_role_migration_preserves_legacy_role_text(host):
    owner = host.ensure_owner_user()
    ws = host.create("w1")
    for persona, role in (("default", "coordinator"), ("qa", "")):
        pdir = ws.personas / persona
        pdir.mkdir(parents=True, exist_ok=True)
        row = {"id": persona, "name": persona.title(), "system_append": f"{persona} prompt"}
        if role:
            row["role"] = role
        (pdir / "persona.json").write_text(json.dumps(row) + "\n", encoding="utf-8")

    changed = ensure_specialist_roles(ws)
    assert changed == ["default", "qa"]
    default_row = json.loads((ws.personas / "default" / "persona.json").read_text(encoding="utf-8"))
    qa_row = json.loads((ws.personas / "qa" / "persona.json").read_text(encoding="utf-8"))
    assert default_row["role"] == "specialist"
    assert default_row["role_description"] == "coordinator"
    assert default_row["system_append"] == "default prompt"
    assert qa_row["role"] == "specialist"
    assert "role_description" not in qa_row
    assert ensure_specialist_roles(ws) == []

    migrated = migrate_main_client_plane(host, user=owner, workspaces=[ws])
    assert migrated["specialists"] == {}
    assert migrated["main_client"]["id"] == "main_client"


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


def test_user_specialists_crud_roundtrip_and_reserved_slugs(host):
    owner = host.ensure_owner_user()
    assert owner.specialists_dir == owner.dir / "specialists"
    assert owner.domain("specialists") == owner.specialists_dir
    assert list_user_specialists(host, owner.id) == []

    row = write_user_specialist(
        host,
        owner.id,
        "researcher",
        {"name": "Researcher", "system_prompt": "Find primary sources."},
    )
    assert row["id"] == "researcher"
    assert row["role"] == "specialist"
    assert (owner.specialists_dir / "researcher.json").is_file()

    rows = list_user_specialists(host, owner.id)
    assert rows == [row]

    updated = write_user_specialist(
        host,
        owner.id,
        "researcher",
        {"id": "researcher", "name": "Deep Researcher"},
    )
    assert updated["name"] == "Deep Researcher"
    assert list_user_specialists(host, owner.id)[0]["name"] == "Deep Researcher"

    for reserved in ("default", "main_client"):
        with pytest.raises(ValueError, match="reserved user specialist slug"):
            write_user_specialist(host, owner.id, reserved, {"name": "bad"})
        with pytest.raises(ValueError, match="reserved user specialist slug"):
            delete_user_specialist(host, owner.id, reserved)

    assert delete_user_specialist(host, owner.id, "researcher") is True
    assert delete_user_specialist(host, owner.id, "researcher") is False
    assert list_user_specialists(host, owner.id) == []


def test_user_specialists_validate_identity_shape_and_skip_corrupt_rows(host):
    owner = host.ensure_owner_user()
    with pytest.raises(ValueError, match="must match its slug"):
        write_user_specialist(host, owner.id, "researcher", {"id": "other"})
    with pytest.raises(ValueError, match="role must be 'specialist'"):
        write_user_specialist(host, owner.id, "researcher", {"role": "main_client"})
    with pytest.raises(ValueError, match="JSON serializable"):
        write_user_specialist(host, owner.id, "researcher", {"bad": object()})
    with pytest.raises(ValueError, match="invalid user specialist slug"):
        write_user_specialist(host, owner.id, "../evil", {})
    with pytest.raises(ValueError):
        list_user_specialists(host, "u_missing000")

    owner.specialists_dir.mkdir(parents=True, exist_ok=True)
    (owner.specialists_dir / "broken.json").write_text("{corrupt", encoding="utf-8")
    (owner.specialists_dir / "mismatch.json").write_text(
        json.dumps({"id": "other", "name": "Mismatch"}) + "\n", encoding="utf-8"
    )
    (owner.specialists_dir / "default.json").write_text(
        json.dumps({"id": "default", "name": "Reserved"}) + "\n", encoding="utf-8"
    )
    (owner.specialists_dir / "badrole.json").write_text(
        json.dumps({"id": "badrole", "role": "main_client"}) + "\n", encoding="utf-8"
    )
    write_user_specialist(host, owner.id, "accounting", {"name": "Accounting"})
    assert [row["id"] for row in list_user_specialists(host, owner.id)] == ["accounting"]
