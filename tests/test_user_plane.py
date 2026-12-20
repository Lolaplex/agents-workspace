"""User plane (`<host>/users/<uid>/`) contract tests."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents_workspace import (  # noqa: E402
    ENV_USER,
    ENV_USER_DIR,
    Host,
    User,
    denied_paths,
    new_user_id,
)
from agents_workspace.members import (  # noqa: E402
    add_member,
    read_members,
    set_member_profile,
    upsert_known_as,
    validate_member_profile,
    write_members,
)

def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class UserPlaneTestCase(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)

    def make_host(self) -> Host:
        return Host(self.tmp / ".agents")


class TestUserDomains(UserPlaneTestCase):
    def test_new_user_id_shape(self):
        uid = new_user_id()
        self.assertTrue(uid.startswith("u_"))
        self.assertEqual(len(uid), len("u_") + 12)
        int(uid[2:], 16)  # hex chars only

    def test_lazy_init_writes_only_user_json(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        user = host.user(uid).init()
        self.assertTrue(user.user_file.is_file())
        for domain in ("memory", "rules", "skills", "persona-templates", "specialists"):
            self.assertFalse(
                (user.dir / domain).exists(), f"{domain} must stay lazy"
            )

    def test_domain_resolution(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        user = host.user(uid)
        self.assertEqual(user.domain("memory"), user.dir / "memory")
        self.assertEqual(user.domain("persona-templates"), user.dir / "persona-templates")
        self.assertEqual(user.domain("config"), user.dir / "config.json")
        self.assertEqual(user.domain("store"), user.dir / "store.db")
        self.assertEqual(user.domain("calendar"), user.dir / "calendar.json")
        self.assertEqual(user.domain("profile"), user.dir / "memory" / "profile.md")
        self.assertEqual(user.domain("user"), user.dir / "user.json")
        self.assertEqual(user.domain("main_client"), user.dir / "main_client.json")
        self.assertEqual(user.store, user.store_db)
        self.assertEqual(user.user_md, user.dir / "memory" / "USER.md")
        self.assertEqual(user.projects_md, user.dir / "memory" / "PROJECTS.md")
        with self.assertRaises(KeyError):
            user.domain("nope")

    def test_init_rejects_shared_policy(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        with self.assertRaises(ValueError):
            host.user(uid).init(sync_policy="shared")
        with self.assertRaises(ValueError):
            host.user(uid).init(sync_policy="bogus")

    def test_init_rejects_local_with_hosts(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        with self.assertRaises(ValueError):
            host.user(uid).init(sync_policy="local", sync_hosts=["hub-1"])
        user = host.user(uid).init(sync_policy="synced", sync_hosts=["hub-1"])
        self.assertTrue(user.is_syncable())
        self.assertTrue(user.allows_device("hub-1"))
        self.assertFalse(user.allows_device("other"))

    def test_init_preserves_created_at_and_identity(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        first = host.user(uid).init(did="did:web:x", display_name="A")
        created = json.loads(first.user_file.read_text())["created_at"]
        again = host.user(uid).init()
        meta = json.loads(again.user_file.read_text())
        self.assertEqual(meta["created_at"], created)
        self.assertEqual(meta["did"], "did:web:x")
        self.assertEqual(meta["display_name"], "A")

    def test_corrupt_user_json_fails_closed(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        host.user(uid).init()
        _write_json(
            host.users_dir / uid / "user.json",
            {"id": uid, "sync_policy": "shared", "sync_hosts": "not-a-list"},
        )
        user = host.user(uid)
        self.assertEqual(user.sync_policy, "local")
        self.assertEqual(user.sync_hosts, ())
        self.assertTrue(user.policy_error)
        self.assertFalse(user.is_syncable())

    def test_update_user_validation(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        host.user(uid).init()
        with self.assertRaises(ValueError):
            host.update_user(uid, sync_policy="shared")
        with self.assertRaises(ValueError):
            host.update_user(uid, sync_hosts=["hub-1"])  # still local
        user = host.update_user(uid, sync_policy="synced", sync_hosts=["hub-1"])
        self.assertEqual(user.sync_hosts, ("hub-1",))
        user = host.update_user(uid, display_name="Felix")
        self.assertEqual(user.display_name, "Felix")
        self.assertEqual(user.sync_policy, "synced")

    def test_to_dict_serializable(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        user = host.user(uid).init()
        json.dumps(user.to_dict())  # must not raise

    def test_from_env(self):
        host = self.make_host()
        host.ensure_owner_user(env={})
        env = {"AGENTS_HOST_DIR": str(host.dir)}
        user = User.from_env(env, create=False)
        self.assertTrue(user.id.startswith("u_"))


class TestHostUserRegistry(UserPlaneTestCase):
    def test_owner_user_id_stable(self):
        host = self.make_host()
        first = host.owner_user_id(create=True, env={})
        self.assertEqual(host.owner_user_id(create=True, env={}), first)
        data = json.loads((host.dir / "agents.json").read_text())
        self.assertEqual(data["owner_user"], first)

    def test_owner_create_false_empty(self):
        host = self.make_host()
        self.assertEqual(host.owner_user_id(create=False, env={}), "")

    def test_owner_from_users_json_first(self):
        host = self.make_host()
        host.dir.mkdir(parents=True, exist_ok=True)
        _write_json(host.dir / "users.json", {"users": {"u_ab12cd34ef56": {"did": "did:web:x"}}})
        uid = host.owner_user_id(create=True, env={})
        self.assertEqual(uid, "u_ab12cd34ef56")

    def test_owner_from_single_user_dir(self):
        host = self.make_host()
        uid = "u_aaaa1111bbbb"
        host.user(uid).init()
        self.assertEqual(host.owner_user_id(create=False, env={}), uid)

    def test_set_owner_user_validates(self):
        host = self.make_host()
        with self.assertRaises(ValueError):
            host.set_owner_user("../evil")
        uid = host.set_owner_user("u_ab12cd34ef56")
        self.assertEqual(uid, "u_ab12cd34ef56")

    def test_list_users_sorted(self):
        host = self.make_host()
        for uid in ("u_ccccccccccc2", "u_aaaaaaaaaaa1"):
            host.user(uid).init()
        ids = [u.id for u in host.list_users()]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), 2)

    def test_user_exists_validates(self):
        host = self.make_host()
        self.assertFalse(host.user_exists("../evil"))
        self.assertFalse(host.user_exists("u_ab12cd34ef56"))

    def test_resolve_user_owner_aliases(self):
        host = self.make_host()
        uid = host.ensure_owner_user(env={}).id
        for raw in ("", "web", "local"):
            self.assertEqual(host.resolve_user(raw, env={}).id, uid)

    def test_resolve_user_explicit_and_alias(self):
        host = self.make_host()
        uid = host.ensure_owner_user(env={}).id
        self.assertEqual(host.resolve_user(uid, env={}).id, uid)
        host.dir.mkdir(parents=True, exist_ok=True)
        _write_json(
            host.dir / "users.json",
            {"users": {uid: {"did": "did:web:x", "aliases": ["felix"]}}},
        )
        self.assertEqual(host.resolve_user("felix", env={}).id, uid)

    def test_resolve_user_unknown_raises(self):
        host = self.make_host()
        host.ensure_owner_user(env={})
        with self.assertRaises(ValueError):
            host.resolve_user("u_deadbeef00aa", env={})
        empty_host = Host(self.tmp / "other-host")
        with self.assertRaises(ValueError):
            empty_host.resolve_user("", env={}, create=False)

    def test_resolve_user_create_bootstraps(self):
        host = self.make_host()
        user = host.resolve_user("", env={}, create=True)
        self.assertTrue(user.user_file.is_file())

    def test_resolve_user_env_var(self):
        host = self.make_host()
        uid = host.ensure_owner_user(env={}).id
        user = host.resolve_user(env={ENV_USER: uid}, create=False)
        self.assertEqual(user.id, uid)

    def test_ensure_owner_user_adopts_did(self):
        host = self.make_host()
        host.dir.mkdir(parents=True, exist_ok=True)
        uid = "u_ab12cd34ef56"
        _write_json(host.dir / "users.json", {"users": {uid: {"did": "did:web:adopted"}}})
        user = host.ensure_owner_user(env={})
        self.assertEqual(user.id, uid)
        self.assertEqual(user.did, "did:web:adopted")


class TestPrivacyGate(UserPlaneTestCase):
    def make_solo(self):
        host = self.make_host()
        uid = host.ensure_owner_user(env={}).id
        ws = host.create("solo", env={})
        return host, ws, uid

    def test_solo_turn_exports_user(self):
        host, ws, uid = self.make_solo()
        env = ws.env({}, role="turn")
        self.assertEqual(env.get(ENV_USER), uid)
        self.assertEqual(env.get(ENV_USER_DIR), str(host.users_dir / uid))

    def test_solo_explicit_user_object(self):
        host, ws, uid = self.make_solo()
        env = ws.env({}, role="turn", user=host.user(uid))
        self.assertEqual(env.get(ENV_USER), uid)

    def test_solo_explicit_unknown_user_raises(self):
        host, ws, uid = self.make_solo()
        with self.assertRaises(ValueError):
            ws.env({}, role="turn", user="u_deadbeef00aa")

    def test_container_never_exports_user(self):
        host, ws, uid = self.make_solo()
        env = ws.env({}, role="container", user=host.user(uid))
        self.assertNotIn(ENV_USER, env)
        self.assertNotIn(ENV_USER_DIR, env)

    def test_container_strips_inherited_base(self):
        host, ws, uid = self.make_solo()
        base = {ENV_USER: uid, ENV_USER_DIR: str(host.users_dir / uid)}
        env = ws.env(base, role="container")
        self.assertNotIn(ENV_USER, env)
        self.assertNotIn(ENV_USER_DIR, env)

    def test_shared_policy_exports_only_explicit_user(self):
        host, ws, uid = self.make_solo()
        ws = host.update_workspace(ws.id, sync_policy="shared")
        env = ws.env({}, role="turn", user=host.user(uid))
        self.assertEqual(env.get(ENV_USER), uid)
        self.assertEqual(env.get(ENV_USER_DIR), str(host.users_dir / uid))
        env = ws.env({}, role="turn")
        self.assertNotIn(ENV_USER, env)
        self.assertNotIn(ENV_USER_DIR, env)
        base = {ENV_USER: uid, ENV_USER_DIR: "/tmp/x"}
        env = ws.env(base, role="turn")
        self.assertNotIn(ENV_USER, env)

    def test_shared_policy_denied_paths_permit_only_active_actor_plane(self):
        host, ws, uid = self.make_solo()
        other = "u_eeeeffff0002"
        host.user(other).init()
        ws = host.update_workspace(ws.id, sync_policy="shared")
        active = {ENV_USER: uid}
        dp = denied_paths(ws, env=active)
        self.assertIn(host.users_dir / other, dp)
        self.assertIn(host.users_dir / uid / "store.db", dp)
        self.assertNotIn(host.users_dir, dp)
        self.assertNotIn(host.users_dir / uid, dp)
        ambient = denied_paths(ws, env={})
        self.assertIn(host.users_dir, ambient)

    def test_multi_member_is_shared_and_strips(self):
        host, ws, uid = self.make_solo()
        add_member(ws, uid, role="owner")
        add_member(ws, "u_bbbbccccddd2", role="member")
        self.assertTrue(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertNotIn(ENV_USER, env)
        self.assertNotIn(ENV_USER_DIR, env)
        dp = denied_paths(ws, env={})
        self.assertIn(host.users_dir, dp)

    def test_missing_members_file_is_legitimate_solo(self):
        host, ws, uid = self.make_solo()
        self.assertFalse(ws.members.exists())
        self.assertFalse(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertEqual(env.get(ENV_USER), uid)

    def test_empty_members_list_is_solo(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text('{"members": []}\n', encoding="utf-8")
        self.assertFalse(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertEqual(env.get(ENV_USER), uid)

    def test_single_member_is_solo(self):
        host, ws, uid = self.make_solo()
        add_member(ws, uid, role="owner")
        self.assertFalse(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertEqual(env.get(ENV_USER), uid)

    def assert_corrupt_members_fails_closed(self, host, ws, uid):
        self.assertTrue(ws.is_shared())
        # an explicit caller-passed user is an already-proven actor plane;
        # corruption still strips every ambient/inherited user identity
        env = ws.env({}, role="turn", user=host.user(uid))
        self.assertEqual(env.get(ENV_USER), uid)
        self.assertEqual(env.get(ENV_USER_DIR), str(host.users_dir / uid))
        base = {ENV_USER: uid, ENV_USER_DIR: str(host.users_dir / uid)}
        env = ws.env(base, role="turn")
        self.assertNotIn(ENV_USER, env)
        self.assertNotIn(ENV_USER_DIR, env)
        dp = denied_paths(ws, env={})
        self.assertIn(host.users_dir, dp)

    def test_corrupt_members_json_fails_closed(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text('{"members": [{"id": "u_x", "role": "owner"},', encoding="utf-8")
        self.assert_corrupt_members_fails_closed(host, ws, uid)

    def test_empty_members_file_fails_closed(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text("", encoding="utf-8")
        self.assert_corrupt_members_fails_closed(host, ws, uid)

    def test_binary_garbage_members_file_fails_closed(self):
        host, ws, uid = self.make_solo()
        ws.members.write_bytes(b"\xff\xfe\x00not utf-8\x81")
        self.assertTrue(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertNotIn(ENV_USER, env)

    def test_wrong_shape_members_file_fails_closed(self):
        host, ws, uid = self.make_solo()
        # a bare list of two members — invisible to the tolerant reader,
        # so the file is corrupt, not empty: the gate must not open
        ws.members.write_text(
            '[{"id": "u_a", "role": "owner"}, {"id": "u_b", "role": "member"}]',
            encoding="utf-8",
        )
        self.assert_corrupt_members_fails_closed(host, ws, uid)

    def test_members_dict_instead_of_list_fails_closed(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text(
            '{"members": {"u_a": {"role": "owner"}}}', encoding="utf-8"
        )
        self.assert_corrupt_members_fails_closed(host, ws, uid)

    def test_partially_corrupt_members_rows_fail_closed(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text(
            json.dumps({"members": [{"id": uid, "role": "owner"}, "garbage-row"]}),
            encoding="utf-8",
        )
        self.assert_corrupt_members_fails_closed(host, ws, uid)

    def test_repaired_members_file_reopens_solo_gate(self):
        host, ws, uid = self.make_solo()
        ws.members.write_text("{corrupt", encoding="utf-8")
        self.assertTrue(ws.is_shared())
        write_members(ws, [{"id": uid, "role": "owner"}])
        self.assertFalse(ws.is_shared())
        env = ws.env({}, role="turn")
        self.assertEqual(env.get(ENV_USER), uid)

    def test_solo_denied_paths_isolate_users(self):
        host, ws, uid = self.make_solo()
        other = "u_eeeeffff0001"
        host.user(other).init()
        dp = denied_paths(ws, env={})
        self.assertIn(host.users_dir / other, dp)
        self.assertIn(host.users_dir / uid / "store.db", dp)
        self.assertNotIn(host.users_dir, dp)
        self.assertNotIn(host.users_dir / uid, dp)

    def test_safe_agents_env_excludes_user_keys(self):
        from agents_workspace import runtime

        self.assertNotIn("AGENTS_USER", runtime._SAFE_AGENTS_ENV)
        self.assertNotIn("AGENTS_USER_DIR", runtime._SAFE_AGENTS_ENV)


class TestDeleteDefaultWorkspace(UserPlaneTestCase):
    def test_delete_repoints_default(self):
        host = self.make_host()
        ws_a = host.create("aaa", env={})
        ws_b = host.create("bbb", env={})
        host.update_workspace("aaa")  # touch config path
        from agents_workspace.workspace import host_config, _atomic_json_write

        data = host_config(host)
        data["default_workspace"] = "aaa"
        data["home_workspace"] = "bbb"
        _atomic_json_write(host.agents_json, data)
        host.delete("aaa", env={})
        data = json.loads(host.agents_json.read_text())
        self.assertEqual(data["default_workspace"], "bbb")
        self.assertEqual(data["home_workspace"], "bbb")

    def test_delete_last_workspace_refused_as_home_and_key_kept(self):
        host = self.make_host()
        host.create("only", env={})
        from agents_workspace.workspace import host_config, _atomic_json_write

        data = host_config(host)
        data["default_workspace"] = "only"
        _atomic_json_write(host.agents_json, data)
        with self.assertRaisesRegex(
            ValueError,
            "^cannot delete home workspace; call set_home_workspace\\(\\) first$",
        ):
            host.delete("only", hard=True, env={})
        data = json.loads(host.agents_json.read_text())
        self.assertEqual(data["default_workspace"], "only")

    def test_delete_other_workspace_keeps_default(self):
        host = self.make_host()
        host.create("aaa", env={})
        host.create("bbb", env={})
        from agents_workspace.workspace import host_config, _atomic_json_write

        data = host_config(host)
        data["default_workspace"] = "aaa"
        _atomic_json_write(host.agents_json, data)
        host.delete("bbb", env={})
        data = json.loads(host.agents_json.read_text())
        self.assertEqual(data["default_workspace"], "aaa")

    def test_doctor_flags_stale_default(self):
        from agents_workspace.secrets import doctor
        from agents_workspace.workspace import host_config, _atomic_json_write

        host = self.make_host()
        host.create("aaa", env={})
        data = host_config(host)
        data["default_workspace"] = "missing-ws"
        _atomic_json_write(host.agents_json, data)
        report = doctor(host, env={})
        msgs = [i["message"] for i in report["issues"]]
        self.assertTrue(any("stale default_workspace" in m for m in msgs), msgs)

    def test_doctor_clean_when_default_valid(self):
        from agents_workspace.secrets import doctor
        from agents_workspace.workspace import host_config, _atomic_json_write

        host = self.make_host()
        host.create("aaa", env={})
        data = host_config(host)
        data["default_workspace"] = "aaa"
        _atomic_json_write(host.agents_json, data)
        report = doctor(host, env={})
        msgs = [i["message"] for i in report["issues"]]
        self.assertFalse(any("stale default_workspace" in m for m in msgs), msgs)


class TestUserPlaneReviewFixes(UserPlaneTestCase):
    def test_corrupt_local_with_sync_hosts_fails_closed(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        host.user(uid).init()
        _write_json(
            host.users_dir / uid / "user.json",
            {"id": uid, "sync_policy": "local", "sync_hosts": ["dev-1"]},
        )
        user = host.user(uid)
        self.assertEqual(user.sync_hosts, ())
        self.assertTrue(user.policy_error)

    def test_corrupt_shared_with_sync_hosts_fails_closed(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        host.user(uid).init()
        _write_json(
            host.users_dir / uid / "user.json",
            {"id": uid, "sync_policy": "shared", "sync_hosts": ["dev-1"]},
        )
        user = host.user(uid)
        self.assertEqual(user.sync_policy, "local")
        self.assertEqual(user.sync_hosts, ())
        self.assertTrue(user.policy_error)

    def test_update_user_none_clears(self):
        host = self.make_host()
        uid = host.owner_user_id(create=True, env={})
        host.user(uid).init()
        user = host.update_user(uid, sync_policy="synced", sync_hosts=["dev-1"])
        self.assertEqual(user.sync_hosts, ("dev-1",))
        # explicit None clears the allowlist when policy drops back to local
        user = host.update_user(uid, sync_policy="local", sync_hosts=None)
        self.assertEqual(user.sync_policy, "local")
        self.assertEqual(user.sync_hosts, ())
        # explicit empty policy also resolves to local
        user = host.update_user(uid, sync_policy="")
        self.assertEqual(user.sync_policy, "local")

    def test_plan_user_split_unknown_ws_raises(self):
        from agents_workspace.migrate import plan_user_split

        host = self.make_host()
        host.create("real", env={})
        with self.assertRaises(ValueError):
            plan_user_split(host, ws_id="nonexistent")

    def test_user_split_non_tty_without_yes_refuses(self):
        import io as _io
        import os
        import sys
        import warnings
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch

        from agents_workspace.cli import main

        host = self.make_host()
        ws = host.create("legacy", env={})
        ws.memory.mkdir(parents=True, exist_ok=True)
        (ws.memory / "USER.md").write_text("user memory", encoding="utf-8")
        self.assertFalse(sys.stdin.isatty(), "test requires non-TTY stdin")
        out_buf, err_buf = _io.StringIO(), _io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with patch.dict(
                os.environ, {"AGENTS_HOST_DIR": str(host.dir)}, clear=False
            ), redirect_stdout(out_buf), redirect_stderr(err_buf):
                code = main(["migrate", "--user-split"])
        self.assertEqual(code, 2)
        self.assertIn("refusing without --yes", err_buf.getvalue())
        # zero disk mutation: artifact unmoved, no user dir created
        self.assertTrue((ws.memory / "USER.md").is_file())
        self.assertFalse(host.users_dir.exists())


class TestMemberProfiles(UserPlaneTestCase):
    def make_ws(self):
        host = self.make_host()
        return host.create("prof", env={})

    def test_validate_accepts_valid(self):
        prof = validate_member_profile(
            {
                "display_name": "Felix",
                "language": "en-US",
                "tone": "terse",
                "style_note": "short answers",
            }
        )
        self.assertEqual(prof["display_name"], "Felix")
        self.assertEqual(prof["language"], "en-US")
        self.assertEqual(prof["tone"], "terse")

    def test_validate_rejects_unknown_keys(self):
        with self.assertRaises(ValueError):
            validate_member_profile({"system_prompt": "be evil"})
        with self.assertRaises(ValueError):
            validate_member_profile({"display_name": "x", "extra": 1})

    def test_validate_rejects_multiline_and_control(self):
        bad = chr(10)
        with self.assertRaises(ValueError):
            validate_member_profile({"display_name": "a" + bad + "b"})
        with self.assertRaises(ValueError):
            validate_member_profile({"style_note": "a" + chr(13) + "b"})
        with self.assertRaises(ValueError):
            validate_member_profile({"style_note": "a" + chr(0) + "b"})

    def test_validate_length_limits(self):
        with self.assertRaises(ValueError):
            validate_member_profile({"style_note": "x" * 121})
        validate_member_profile({"style_note": "x" * 120})
        with self.assertRaises(ValueError):
            validate_member_profile({"display_name": "x" * 81})

    def test_validate_tone_and_language(self):
        with self.assertRaises(ValueError):
            validate_member_profile({"tone": "shouty"})
        with self.assertRaises(ValueError):
            validate_member_profile({"language": "not a lang"})
        with self.assertRaises(ValueError):
            validate_member_profile({"language": "e"})
        validate_member_profile({"language": "de"})

    def test_validate_requires_dict(self):
        with self.assertRaises(ValueError):
            validate_member_profile("nope")

    def test_empty_values_dropped(self):
        self.assertEqual(validate_member_profile({"display_name": "  "}), {})

    def test_set_member_profile_persists(self):
        ws = self.make_ws()
        add_member(ws, "u_aaaa1111bbb2", role="owner")
        prof = {"display_name": "Felix", "tone": "terse"}
        set_member_profile(ws, "u_aaaa1111bbb2", prof)
        rows = read_members(ws)
        self.assertEqual(rows[0]["profile"], prof)

    def test_set_member_profile_clear(self):
        ws = self.make_ws()
        add_member(ws, "u_aaaa1111bbb2", role="owner")
        set_member_profile(ws, "u_aaaa1111bbb2", {"display_name": "X"})
        set_member_profile(ws, "u_aaaa1111bbb2", None)
        rows = read_members(ws)
        self.assertNotIn("profile", rows[0])

    def test_set_member_profile_unknown_member(self):
        ws = self.make_ws()
        with self.assertRaises(KeyError):
            set_member_profile(ws, "u_aaaa1111bbb2", {"display_name": "X"})

    def test_profile_survives_add_member_and_upsert(self):
        ws = self.make_ws()
        uid = "u_aaaa1111bbb2"
        add_member(ws, uid, role="owner")
        set_member_profile(ws, uid, {"display_name": "Felix"})
        add_member(ws, uid, role="owner", did="did:web:x")  # upsert role/did
        rows = read_members(ws)
        self.assertEqual(rows[0].get("profile"), {"display_name": "Felix"})
        upsert_known_as(
            ws, uid, {"provider": "telegram", "subject": "42"}
        )
        rows = read_members(ws)
        self.assertEqual(rows[0].get("profile"), {"display_name": "Felix"})

    def test_write_members_validates_profile(self):
        ws = self.make_ws()
        with self.assertRaises(ValueError):
            write_members(
                ws,
                [
                    {
                        "id": "u_aaaa1111bbb2",
                        "role": "owner",
                        "profile": {"system_prompt": "evil"},
                    }
                ],
            )


class TestUserSplitMigration(UserPlaneTestCase):
    def seed_workspace(self):
        host = self.make_host()
        ws = host.create("legacy", env={})
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (ws.memory / "USER.md").write_text("user memory", encoding="utf-8")
        (ws.memory / "PROJECTS.md").write_text("projects", encoding="utf-8")
        (ws.memory / "notes").mkdir()
        (ws.memory / "notes" / "n.md").write_text("note", encoding="utf-8")
        (ws.memory / "projection").mkdir()
        (ws.memory / "projection" / "p.md").write_text("proj", encoding="utf-8")
        (ws.memory / ".index").mkdir()
        (ws.rules).mkdir(parents=True, exist_ok=True)
        (ws.rules / "r.md").write_text("rule", encoding="utf-8")
        (ws.rules / "projection").mkdir()
        (ws.rules / "projection" / "generated.md").write_text("generated", encoding="utf-8")
        (ws.skills).mkdir(parents=True, exist_ok=True)
        (ws.skills / "s.md").write_text("skill", encoding="utf-8")
        (ws.skills / "projection").mkdir()
        (ws.skills / "projection" / "generated.md").write_text("generated", encoding="utf-8")
        (ws.dir / "calendar.json").write_text("{}", encoding="utf-8")
        (ws.traces).mkdir(parents=True, exist_ok=True)
        (ws.traces / "t.jsonl").write_text("{}", encoding="utf-8")
        (ws.personas).mkdir(parents=True, exist_ok=True)
        (ws.dir / "store.db").write_text("db", encoding="utf-8")
        return host, ws

    def test_dry_run_no_disk_mutation(self):
        from agents_workspace.migrate import execute_user_split

        host, ws = self.seed_workspace()
        before = sorted(str(p.relative_to(ws.dir)) for p in ws.dir.rglob("*"))
        moves, log = execute_user_split(host, ws_id="legacy", dry_run=True)
        after = sorted(str(p.relative_to(ws.dir)) for p in ws.dir.rglob("*"))
        self.assertEqual(before, after)
        self.assertIsNone(log)
        self.assertTrue(moves)
        self.assertFalse(host.users_dir.exists(), "dry-run must not create users dir")

    def test_live_split_moves_user_plane(self):
        from agents_workspace.migrate import execute_user_split

        host, ws = self.seed_workspace()
        moves, log = execute_user_split(host, ws_id="legacy")
        self.assertIsNotNone(log)
        uid = host.owner_user_id(create=False, env={})
        udir = host.users_dir / uid
        self.assertTrue((udir / "memory" / "USER.md").is_file())
        self.assertTrue((udir / "memory" / "PROJECTS.md").is_file())
        self.assertTrue((udir / "memory" / "notes" / "n.md").is_file())
        self.assertTrue((udir / "rules" / "r.md").is_file())
        self.assertTrue((udir / "skills" / "s.md").is_file())
        self.assertTrue((udir / "calendar.json").is_file())
        self.assertTrue((udir / "main_client.json").is_file())
        import json as _json
        main_client = _json.loads((udir / "main_client.json").read_text(encoding="utf-8"))
        self.assertEqual(main_client["id"], "main_client")
        persona = _json.loads((ws.personas / "default" / "persona.json").read_text(encoding="utf-8"))
        self.assertEqual(persona["role"], "specialist")
        # workspace-scoped artifacts stay
        self.assertTrue((ws.traces / "t.jsonl").is_file())
        self.assertTrue((ws.personas).is_dir())
        self.assertTrue((ws.dir / "store.db").is_file())
        self.assertTrue((ws.memory / "projection" / "p.md").is_file())
        self.assertTrue((ws.memory / ".index").is_dir())
        # Generated rules/skills overlays are derived cache state, never
        # user-authored data moved into the private plane.
        self.assertTrue((ws.rules / "projection" / "generated.md").is_file())
        self.assertTrue((ws.skills / "projection" / "generated.md").is_file())
        self.assertFalse((udir / "rules" / "projection").exists())
        self.assertFalse((udir / "skills" / "projection").exists())
        # moved entries are gone from the workspace
        self.assertFalse((ws.memory / "USER.md").exists())
        self.assertFalse((ws.dir / "calendar.json").exists())

    def test_rollback_reverses_split(self):
        from agents_workspace.migrate import execute_user_split, rollback

        host, ws = self.seed_workspace()
        _, log = execute_user_split(host, ws_id="legacy")
        self.assertIsNotNone(log)
        restored = rollback(log)
        self.assertGreater(restored, 0)
        self.assertTrue((ws.memory / "USER.md").is_file())
        self.assertEqual((ws.memory / "USER.md").read_text(), "user memory")
        self.assertTrue((ws.dir / "calendar.json").is_file())
        self.assertTrue((ws.rules / "r.md").is_file())

    def test_legacy_migration_never_sweeps_users(self):
        from agents_workspace.migrate import _HOST_DIRS

        self.assertIn("users", _HOST_DIRS)


class TestUserCli(UserPlaneTestCase):
    def run_cli(self, host: Host, *args: str):
        import io as _io
        import os
        import warnings
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from agents_workspace.cli import main

        buf = _io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with patch.dict(
                os.environ, {"AGENTS_HOST_DIR": str(host.dir)}, clear=False
            ), redirect_stdout(buf):
                code = main(list(args))
        return code, buf.getvalue()

    def test_user_init_and_info(self):
        host = self.make_host()
        code, _ = self.run_cli(host, "user", "init")
        self.assertEqual(code, 0)
        code, out = self.run_cli(host, "user", "info", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["id"].startswith("u_"))
        self.assertIn("domains", data)

    def test_user_list(self):
        host = self.make_host()
        host.ensure_owner_user(env={})
        code, out = self.run_cli(host, "user", "list", "--json")
        self.assertEqual(code, 0)
        rows = json.loads(out)
        self.assertEqual(len(rows), 1)

    def test_user_set_owner(self):
        host = self.make_host()
        host.ensure_owner_user(env={})
        other = "u_abc123abc123"
        code, _ = self.run_cli(host, "user", "set-owner", other)
        self.assertEqual(code, 0)
        self.assertEqual(host.owner_user_id(create=False, env={}), other)

    def test_migrate_user_split_dry_run_cli(self):
        host = self.make_host()
        ws = host.create("legacy", env={})
        ws.memory.mkdir(parents=True, exist_ok=True)
        (ws.memory / "USER.md").write_text("user memory", encoding="utf-8")
        code, out = self.run_cli(host, "migrate", "--user-split", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would move", out)
        self.assertFalse(host.users_dir.exists())
        self.assertTrue((ws.memory / "USER.md").is_file())


if __name__ == "__main__":
    unittest.main()
