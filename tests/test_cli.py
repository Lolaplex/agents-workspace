"""CLI tests."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import warnings
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agents_workspace.cli import main


def _run(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    buf = io.StringIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with patch.dict(os.environ, env, clear=False), redirect_stdout(buf):
            code = main(argv)
    return code, buf.getvalue()


class TestCli(unittest.TestCase):
    def test_path_prints_domain(self):
        code, out = _run(["path", "traces"], {"AGENTS_WORKSPACE_ROOT": "/tmp/ws"})
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), str(Path("/tmp/ws/traces").resolve()))

    def test_info_json_has_all_domains(self):
        code, out = _run(["info", "--json"], {"AGENTS_WORKSPACE_ROOT": "/tmp/ws"})
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["root"], str(Path("/tmp/ws").resolve()))
        self.assertIn("memory", data["domains"])
        self.assertIn("personas", data["domains"])
        for name in ("ui", "plugins", "blobs"):
            self.assertEqual(
                data["domains"][name],
                str(Path(f"/tmp/ws/{name}").resolve()),
                name,
            )

    def test_path_prints_plugin_ui_blob_domains(self):
        for name in ("ui", "plugins", "blobs"):
            code, out = _run(
                ["path", name], {"AGENTS_WORKSPACE_ROOT": "/tmp/ws"}
            )
            self.assertEqual(code, 0, name)
            self.assertEqual(
                out.strip(), str(Path(f"/tmp/ws/{name}").resolve()), name
            )

    def test_create_and_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            code, out = _run(["create", "personal"], env)
            self.assertEqual(code, 0)
            data = json.loads(out)
            # Universal minting: the positional is the label, the id is
            # always a minted ws_<12hex> — never the typed string.
            self.assertEqual(data["label"], "personal")
            self.assertRegex(data["id"], r"^ws_[0-9a-f]{12}$")
            self.assertNotEqual(data["id"], "personal")
            ws_dir = Path(tmp) / "workspaces" / data["id"]
            self.assertTrue((ws_dir / "workspace.json").is_file())
            self.assertTrue(
                (ws_dir / "personas" / "default" / "persona.json").is_file()
            )
            code, out = _run(["list"], env)
            self.assertEqual(code, 0)
            self.assertIn(data["id"], out)
            self.assertIn("personal", out)
            # CLI prints the canonical on-disk casing; tempfile keeps the
            # env-var casing (Temp vs TEMP) — same directory on Windows.
            self.assertIn(os.path.normcase(str(ws_dir)), os.path.normcase(out))

    def test_create_mints_unique_ids_for_identical_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            code, out_one = _run(["create", "dup"], env)
            self.assertEqual(code, 0)
            code, out_two = _run(["create", "dup"], env)
            self.assertEqual(code, 0)
            one = json.loads(out_one)
            two = json.loads(out_two)
            self.assertEqual(one["label"], two["label"])
            self.assertNotEqual(one["id"], two["id"])

    def test_create_conflicting_labels_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            code, _ = _run(["create", "one", "--label", "two"], env)
            self.assertEqual(code, 2)

    def test_create_freeform_unicode_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            code, out = _run(["create", "mein projekt ü.ä"], env)
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["label"], "mein projekt ü.ä")
            self.assertRegex(data["id"], r"^ws_[0-9a-f]{12}$")

    def _create_minted(self, env: dict[str, str], label: str = "x") -> str:
        code, out = _run(["create", label], env)
        self.assertEqual(code, 0)
        return json.loads(out)["id"]

    def test_show_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            ws_id = self._create_minted(env)
            code, out = _run(["show", ws_id, "--json"], env)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["id"], ws_id)
            code, out = _run(["env", ws_id], env)
            self.assertEqual(code, 0)
            lines = dict(
                line.split("=", 1) for line in out.strip().splitlines()
            )
            self.assertEqual(lines["AGENTS_WORKSPACE"], ws_id)
            self.assertEqual(lines["AGENTS_HOST_DIR"], str(Path(tmp).resolve()))
            self.assertEqual(
                lines["AGENTS_MEMORY_DIR"],
                str(Path(tmp).resolve() / "workspaces" / ws_id / "memory"),
            )
            self.assertNotIn("AGENTS_HOME", lines)
            self.assertNotIn("AGENTS_WORKSPACE_ROOT", lines)

    def test_show_unknown_id_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = _run(["show", "nope"], {"AGENTS_HOST_DIR": tmp})
            self.assertEqual(code, 2)

    def test_init_refuses_root_outside_workspaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = _run(
                ["init", "--root", tmp], {"AGENTS_HOST_DIR": tmp}
            )
            self.assertEqual(code, 2)

    def test_init_inside_workspaces_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspaces" / "legacy"
            code, out = _run(
                ["init", "--root", str(root), "--label", "old"],
                {"AGENTS_HOST_DIR": tmp},
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["label"], "old")

    def test_migrate_reports_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            from agents_workspace import Host

            Host.open(tmp).create("a")
            code, out = _run(
                ["migrate"], {"AGENTS_HOST_DIR": tmp, "AGENTS_WORKSPACE": "a"}
            )
            self.assertEqual(code, 0)
            self.assertIn("already migrated", out)

    def test_secrets_set_list_unset_and_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp, "AGENTS_KEYRING": "0"}
            ws_id = self._create_minted(env)
            code, out = _run(
                ["secrets", "set", "OPENAI_API_KEY", "--scope", "workspace",
                 "--workspace", ws_id, "--value", "secret-val-123"],
                env,
            )
            self.assertEqual(code, 0, out)
            self.assertNotIn("secret-val-123", out)
            code, out = _run(["secrets", "list", "--workspace", ws_id], env)
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), "OPENAI_API_KEY")
            code, out = _run(["doctor", "--json"], env)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "ok")
            code, out = _run(
                ["secrets", "unset", "OPENAI_API_KEY", "--scope", "workspace", "--workspace", ws_id],
                env,
            )
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["removed"])

    def test_gc_prunes_only_old_archive_and_conflicts(self):
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENTS_HOST_DIR": tmp}
            ws_id = self._create_minted(env)
            host_p = Path(tmp)
            old_arch = host_p / "archive" / "old-stamp"
            old_unclass = host_p / "archive" / "unclassified" / "old-junk.txt"
            fresh_conf = host_p / "conflicts" / "fresh"
            old_arch.mkdir(parents=True)
            (old_arch / "x.txt").write_text("x", encoding="utf-8")
            old_unclass.parent.mkdir(parents=True)
            old_unclass.write_text("junk", encoding="utf-8")
            fresh_conf.mkdir(parents=True)
            (fresh_conf / "y.txt").write_text("y", encoding="utf-8")

            stale_ts = time.time() - (45 * 86400)
            os.utime(old_arch, (stale_ts, stale_ts))
            os.utime(old_unclass, (stale_ts, stale_ts))

            code, out = _run(["gc", "--older-than", "30d", "--dry-run", "--json"], env)
            self.assertEqual(code, 0, out)
            dry = json.loads(out)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["count"], 2)
            self.assertTrue(old_arch.exists())
            self.assertTrue(old_unclass.exists())

            code, out = _run(["gc", "--older-than", "30d", "--json"], env)
            self.assertEqual(code, 0, out)
            real = json.loads(out)
            self.assertFalse(real["dry_run"])
            self.assertEqual(real["count"], 2)
            self.assertFalse(old_arch.exists())
            self.assertFalse(old_unclass.exists())
            self.assertTrue(fresh_conf.exists())
            self.assertTrue((host_p / "workspaces" / ws_id / "workspace.json").is_file())


if __name__ == "__main__":
    unittest.main()
