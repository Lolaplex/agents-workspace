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
    find_member_by_known_as,
    member_role,
    migrate_members,
    read_members,
    remove_member,
    revoke_known_as,
    upsert_known_as,
    validate_known_as_binding,
    write_members,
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


if __name__ == "__main__":
    unittest.main()
