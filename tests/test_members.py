"""Workspace member registry <ws>/members.json (D-members)."""
import json
import tempfile
import unittest
from pathlib import Path

from agents_workspace import Host
from agents_workspace.members import (
    add_member,
    can_approve,
    can_manage_room,
    did_web_known_as_envelope,
    find_member,
    find_member_by_known_as,
    member_role,
    member_user_id,
    resolve_member_user_id,
    set_member_user_id,
    validate_member_user_id,
    migrate_members,
    read_members,
    read_members_strict,
    remove_member,
    revoke_known_as,
    set_member_profile,
    upsert_known_as,
    validate_known_as_binding,
    write_members,
    MembersCorruptError,
)


class Members(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.host = Host(dir=Path(self._tmp.name) / "host")
        self.ws = self.host.create("demo")

    def tearDown(self):
        self._tmp.cleanup()

    def test_roundtrip(self):
        write_members(self.ws, [
            {"id": "u_felix", "role": "owner", "did": "did:key:z1"},
            {"id": "u_agent", "role": "member"},
        ])
        rows = read_members(self.ws)
        self.assertEqual(rows[0]["id"], "u_felix")
        self.assertEqual(rows[0]["role"], "owner")
        self.assertEqual(rows[0]["did"], "did:key:z1")
        self.assertNotIn("did", rows[1])
        self.assertTrue(self.ws.members.is_file())

    def test_user_plane_binding_roundtrip(self):
        write_members(self.ws, [
            {"id": "dev-cypoe", "role": "member", "user_id": "u_cypoe"},
            {"id": "dev-owner", "role": "owner"},
        ])
        rows = read_members(self.ws)
        self.assertEqual(rows[0]["user_id"], "u_cypoe")
        self.assertNotIn("user_id", rows[1])
        self.assertEqual(member_user_id(rows[0]), "u_cypoe")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-cypoe"), "u_cypoe")
        self.assertEqual(find_member(self.ws, "dev-cypoe")["user_id"], "u_cypoe")

    def test_unbound_member_resolves_to_no_user_plane(self):
        add_member(self.ws, "dev-guest", role="member")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-missing"), "")

    def test_set_and_clear_user_plane_binding(self):
        add_member(self.ws, "dev-guest", role="member")
        row = set_member_user_id(self.ws, "dev-guest", "u_guest")
        self.assertEqual(row["user_id"], "u_guest")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "u_guest")
        row = set_member_user_id(self.ws, "dev-guest", None)
        self.assertNotIn("user_id", row)
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "")

    def test_add_member_user_plane_binding_preserved_on_role_change(self):
        add_member(self.ws, "dev-guest", role="member", user_plane_id="u_guest")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "u_guest")
        add_member(self.ws, "dev-guest", role="admin")
        row = read_members(self.ws)[0]
        self.assertEqual(row["role"], "admin")
        self.assertEqual(row["user_id"], "u_guest")

    def test_user_plane_binding_validation_fail_closed(self):
        self.assertEqual(validate_member_user_id("u_guest"), "u_guest")
        for bad in ("", "bad id", "../u", 42, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_member_user_id(bad)
        with self.assertRaises(ValueError):
            write_members(self.ws, [
                {"id": "dev-guest", "role": "member", "user_id": "bad id"},
            ])
        self.assertEqual(member_user_id({"user_id": "bad id"}), "")
        self.assertEqual(member_user_id({"user_id": 42}), "")

    def test_ids_and_roles_validated(self):
        with self.assertRaises(ValueError):
            write_members(self.ws, [{"id": "../evil", "role": "owner"}])
        with self.assertRaises(ValueError):
            write_members(self.ws, [{"id": "u_x", "role": ""}])
        with self.assertRaises(ValueError):
            add_member(self.ws, "bad id!", role="member")

    def test_add_remove_and_role_lookup(self):
        add_member(self.ws, "u_felix", role="owner", did="did:key:z1")
        add_member(self.ws, "u_agent")
        self.assertEqual(member_role(self.ws, "u_felix"), "owner")
        self.assertEqual(member_role(self.ws, "u_agent"), "member")
        self.assertEqual(member_role(self.ws, "u_nobody"), "")
        # upsert replaces the row
        add_member(self.ws, "u_agent", role="owner")
        self.assertEqual(member_role(self.ws, "u_agent"), "owner")
        self.assertEqual(len(read_members(self.ws)), 2)
        self.assertTrue(remove_member(self.ws, "u_agent"))
        self.assertFalse(remove_member(self.ws, "u_agent"))

    def test_known_as_roundtrip_distinct_claim_fields(self):
        binding = validate_known_as_binding({
            "provider": "discord",
            "subject": "1244388703290466425",
            "username": "cypoe",
            "display_name": "Fabian",
            "server_nick": "fabio",
            "proof": "operator",
            "valid_from": "2026-11-29T00:00:00Z",
        })
        self.assertEqual(binding["subject"], "1244388703290466425")
        self.assertEqual(binding["username"], "cypoe")
        self.assertEqual(binding["display_name"], "Fabian")
        self.assertEqual(binding["server_nick"], "fabio")
        write_members(self.ws, [{
            "id": "u_fabian",
            "role": "owner",
            "did": "did:web:example.com:people:fabian",
            "known_as": [binding],
        }])
        rows = read_members(self.ws)
        self.assertEqual(rows[0]["known_as"], [binding])

    def test_known_as_validation_rejects_bad_shape(self):
        with self.assertRaises(ValueError):
            validate_known_as_binding({"provider": "Discord!", "subject": "1"})
        with self.assertRaises(ValueError):
            validate_known_as_binding({"provider": "discord", "subject": "1 2"})
        with self.assertRaises(ValueError):
            validate_known_as_binding({
                "provider": "discord",
                "subject": "1",
                "display_name": "bad\nname",
            })

    def test_upsert_find_and_revoke_known_as(self):
        add_member(self.ws, "u_fabian", role="owner")
        updated = upsert_known_as(self.ws, "u_fabian", {
            "provider": "telegram",
            "subject": 5712,
            "username": "cypoe",
            "display_name": "Fabian",
        })
        self.assertEqual(updated["matched_known_as"]["subject"], "5712")
        found = find_member_by_known_as(self.ws, "telegram", "5712")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "u_fabian")
        self.assertEqual(found["matched_known_as"]["username"], "cypoe")
        self.assertNotIn("matched_known_as", read_members(self.ws)[0])
        self.assertTrue(revoke_known_as(
            self.ws, "u_fabian", "telegram", 5712,
            revoked_at="2026-11-29T01:00:00Z",
        ))
        self.assertIsNone(find_member_by_known_as(self.ws, "telegram", "5712"))
        stored = read_members(self.ws)[0]["known_as"][0]
        self.assertEqual(stored["revoked_at"], "2026-11-29T01:00:00Z")
        self.assertFalse(revoke_known_as(self.ws, "u_fabian", "telegram", 5712))
        with self.assertRaises(KeyError):
            upsert_known_as(self.ws, "u_missing", {"provider": "discord", "subject": "1"})

    def test_add_member_preserves_known_as_on_role_change(self):
        add_member(self.ws, "u_fabian", role="member")
        upsert_known_as(self.ws, "u_fabian", {"provider": "discord", "subject": "1"})
        add_member(self.ws, "u_fabian", role="owner")
        row = read_members(self.ws)[0]
        self.assertEqual(row["role"], "owner")
        self.assertEqual(row["known_as"][0]["provider"], "discord")

    def test_active_known_as_conflicts_fail_closed(self):
        add_member(self.ws, "u_fabian", role="owner")
        add_member(self.ws, "u_lars", role="member")
        upsert_known_as(self.ws, "u_fabian", {"provider": "discord", "subject": "1"})
        with self.assertRaises(ValueError):
            upsert_known_as(self.ws, "u_lars", {"provider": "discord", "subject": "1"})
        # The failed write must not create ambiguity.
        found = find_member_by_known_as(self.ws, "discord", "1")
        self.assertEqual(found["id"], "u_fabian")

    def test_legacy_duplicate_active_bindings_are_ambiguous_not_first_match(self):
        add_member(self.ws, "u_fabian", role="owner")
        add_member(self.ws, "u_lars", role="member")
        # Simulate a legacy/corrupt file that predates write-side uniqueness.
        self.ws.members.write_text(json.dumps({"members": [
            {"id": "u_fabian", "role": "owner", "known_as": [{"provider": "discord", "subject": "1"}]},
            {"id": "u_lars", "role": "member", "known_as": [{"provider": "discord", "subject": "1"}]},
        ]}), encoding="utf-8")
        self.assertIsNone(find_member_by_known_as(self.ws, "discord", "1"))

    def test_did_web_envelope_shape_and_scope(self):
        envelope = did_web_known_as_envelope(
            "did:web:example.com:people:fabian",
            [{"provider": "discord", "subject": "1", "username": "cypoe"}],
        )
        self.assertEqual(envelope["type"], "KnownAsEnvelope")
        self.assertEqual(envelope["subject"], "did:web:example.com:people:fabian")
        self.assertEqual(envelope["issuer"], "did:web:example.com:people:fabian")
        self.assertEqual(envelope["known_as"][0]["username"], "cypoe")
        self.assertNotIn("verificationMethod", envelope)
        with self.assertRaises(ValueError):
            did_web_known_as_envelope("did:key:zabc", [])

    def test_strict_role_helpers(self):
        self.assertTrue(can_approve("owner"))
        self.assertTrue(can_approve("admin"))
        self.assertFalse(can_approve("member"))
        self.assertTrue(can_manage_room("owner"))
        self.assertTrue(can_manage_room("admin"))
        self.assertFalse(can_manage_room("member"))

    def test_migrate_maps_users_first_owner(self):
        users = {
            "users": {
                "u_felix": {"id": "u_felix", "aliases": ["repl:local"],
                            "did": "did:key:zF"},
                "u_agent": {"id": "u_agent", "aliases": ["http:bot"]},
            }
        }
        users_file = self.ws.dir / "users.json"
        users_file.write_text(json.dumps(users), encoding="utf-8")
        rows = migrate_members(self.ws, users_file)
        self.assertEqual(
            [(m["id"], m["role"]) for m in rows],
            [("u_felix", "owner"), ("u_agent", "member")],
        )
        self.assertEqual(rows[0].get("did"), "did:key:zF")
        # idempotent: no dup, no role change on re-run
        rows2 = migrate_members(self.ws, users_file)
        self.assertEqual(rows, rows2)

    def test_migrate_keeps_existing_owner(self):
        add_member(self.ws, "u_boss", role="owner")
        users = {"users": {"u_new": {"id": "u_new"}}}
        users_file = self.ws.dir / "users.json"
        users_file.write_text(json.dumps(users), encoding="utf-8")
        rows = migrate_members(self.ws, users_file)
        roles = {m["id"]: m["role"] for m in rows}
        self.assertEqual(roles, {"u_boss": "owner", "u_new": "member"})

    def test_migrate_without_users_file(self):
        rows = migrate_members(
            self.ws, self.ws.dir / "missing.json")
        self.assertEqual(rows, [])


class MembersStrict(unittest.TestCase):
    """Strict registry reads: corruption must never read as an empty registry."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.host = Host(dir=Path(self._tmp.name) / "host")
        self.ws = self.host.create("demo")

    def tearDown(self):
        self._tmp.cleanup()

    def _write_raw(self, text: str) -> None:
        self.ws.members.write_text(text, encoding="utf-8")

    def test_missing_file_is_empty_registry_not_corruption(self):
        self.assertFalse(self.ws.members.exists())
        self.assertEqual(read_members_strict(self.ws), [])
        self.assertEqual(read_members(self.ws), [])

    def test_valid_empty_members_list(self):
        self._write_raw('{"members": []}\n')
        self.assertEqual(read_members_strict(self.ws), [])
        self.assertEqual(read_members(self.ws), [])

    def test_valid_rows_roundtrip_strict(self):
        add_member(self.ws, "u_felix", role="owner", did="did:key:z1")
        rows = read_members_strict(self.ws)
        self.assertEqual(rows[0]["id"], "u_felix")
        self.assertEqual(rows[0]["role"], "owner")

    def test_extra_top_level_keys_are_not_corruption(self):
        # The members list is fully visible; unknown siblings hide nothing.
        self._write_raw('{"members": [], "sync_meta": {"rev": 3}}\n')
        self.assertEqual(read_members_strict(self.ws), [])

    def test_empty_file_is_corrupt(self):
        self._write_raw("")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])

    def test_whitespace_only_file_is_corrupt(self):
        self._write_raw("  \n\t\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)

    def test_malformed_json_is_corrupt(self):
        self._write_raw('{"members": [{"id": "u_felix", "role": "owner"},')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])

    def test_invalid_utf8_is_corrupt_not_a_crash(self):
        # undecodable bytes are corruption — and must not escape the
        # tolerant reader as a raw UnicodeDecodeError either
        self.ws.members.write_bytes(b'\xff\xfe{"members":\x81}')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])

    def test_bare_list_top_level_is_corrupt(self):
        # Never the written shape: rows in a bare list are invisible to the
        # tolerant reader, so even an empty one is malformed input.
        self._write_raw('[{"id": "u_felix", "role": "owner"}]\n')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])
        self._write_raw("[]\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)

    def test_scalar_top_level_is_corrupt(self):
        for raw in ('"members"', "42", "null", "true"):
            self._write_raw(raw)
            with self.assertRaises(MembersCorruptError, msg=raw):
                read_members_strict(self.ws)

    def test_members_value_wrong_type_is_corrupt(self):
        # dict instead of list — the shape the tolerant reader drops silently
        self._write_raw('{"members": {"u_felix": {"role": "owner"}}}\n')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])
        self._write_raw('{"members": null}\n')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)

    def test_missing_members_key_is_corrupt(self):
        # write_members never emits this; the key cannot legitimately vanish
        self._write_raw("{}\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)

    def test_partially_corrupt_rows_fail_strict_but_tolerant_keeps_subset(self):
        self._write_raw(json.dumps({"members": [
            {"id": "u_felix", "role": "owner"},
            "garbage-row",
        ]}) + "\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        # tolerant best-effort contract unchanged: valid subset survives
        rows = read_members(self.ws)
        self.assertEqual([m["id"] for m in rows], ["u_felix"])

    def test_malformed_user_plane_binding_is_corrupt_strict_and_unresolvable(self):
        self._write_raw(json.dumps({"members": [
            {"id": "dev-guest", "role": "member", "user_id": "bad id"},
        ]}) + "\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        # The tolerant row may remain visible for display, but identity
        # resolution refuses malformed state rather than guessing.
        self.assertEqual(read_members(self.ws)[0]["id"], "dev-guest")
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "")

    def test_wrong_type_user_plane_binding_is_corrupt_strict(self):
        self._write_raw(json.dumps({"members": [
            {"id": "dev-guest", "role": "member", "user_id": 42},
        ]}) + "\n")
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(resolve_member_user_id(self.ws, "dev-guest"), "")

    def test_id_less_row_is_corrupt(self):
        # a member row whose id was lost still evidences a member
        self._write_raw('{"members": [{"role": "owner"}]}\n')
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])

    def test_members_path_is_directory_is_corrupt(self):
        self.ws.members.mkdir()
        with self.assertRaises(MembersCorruptError):
            read_members_strict(self.ws)
        self.assertEqual(read_members(self.ws), [])

    def test_corrupt_error_is_value_error(self):
        self._write_raw("{corrupt")
        with self.assertRaises(ValueError):
            read_members_strict(self.ws)


class MembersMutationStrict(unittest.TestCase):
    """Read-modify-write operations must refuse a corrupt registry: rewriting
    from a tolerant read would silently destroy concealed member rows."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.host = Host(dir=Path(self._tmp.name) / "host")
        self.ws = self.host.create("demo")
        self.ws.members.write_text("{corrupt", encoding="utf-8")
        self.corrupt_bytes = self.ws.members.read_bytes()

    def tearDown(self):
        self._tmp.cleanup()

    def _assert_untouched(self):
        self.assertEqual(self.ws.members.read_bytes(), self.corrupt_bytes)

    def test_add_member_refuses_corrupt_registry(self):
        with self.assertRaises(MembersCorruptError):
            add_member(self.ws, "u_felix", role="owner")
        self._assert_untouched()

    def test_remove_member_refuses_corrupt_registry(self):
        with self.assertRaises(MembersCorruptError):
            remove_member(self.ws, "u_felix")
        self._assert_untouched()

    def test_upsert_known_as_refuses_corrupt_registry(self):
        with self.assertRaises(MembersCorruptError):
            upsert_known_as(
                self.ws, "u_felix", {"provider": "discord", "subject": "1"})
        self._assert_untouched()

    def test_revoke_known_as_refuses_corrupt_registry(self):
        with self.assertRaises(MembersCorruptError):
            revoke_known_as(self.ws, "u_felix", "discord", "1")
        self._assert_untouched()

    def test_set_member_profile_refuses_corrupt_registry(self):
        with self.assertRaises(MembersCorruptError):
            set_member_profile(self.ws, "u_felix", {"display_name": "X"})
        self._assert_untouched()

    def test_migrate_members_refuses_corrupt_registry(self):
        users_file = self.ws.dir / "users.json"
        users_file.write_text(
            json.dumps({"users": {"u_felix": {"id": "u_felix"}}}),
            encoding="utf-8",
        )
        with self.assertRaises(MembersCorruptError):
            migrate_members(self.ws, users_file)
        self._assert_untouched()

    def test_write_members_is_the_repair_path(self):
        # pure write, no read: the operator repair for a corrupt registry
        write_members(self.ws, [{"id": "u_felix", "role": "owner"}])
        self.assertEqual(read_members_strict(self.ws)[0]["id"], "u_felix")

    def test_readonly_lookups_stay_tolerant_and_fail_closed(self):
        # "" / None is the no-privilege answer — already the closed direction
        self.assertEqual(member_role(self.ws, "u_felix"), "")
        self.assertIsNone(find_member_by_known_as(self.ws, "discord", "1"))


if __name__ == "__main__":
    unittest.main()
