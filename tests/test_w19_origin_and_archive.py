"""Wave 19 workspace origin and archive lifecycle tests."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agents_workspace import Host, new_workspace_id


_WS_GENERATED_RE = re.compile(r"^ws_[0-9a-f]{12}$")
_FIXED_STAMP = "20260102T030405"


def _read_meta(root: Path) -> dict:
    return json.loads((root / "workspace.json").read_text(encoding="utf-8"))


def _write_meta(root: Path, meta: dict) -> None:
    (root / "workspace.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _host_with_home(tmp: str) -> Host:
    host = Host.open(tmp)
    host.create("home")
    host.set_home_workspace("home")
    return host


class TestWorkspaceIdsAndOrigin(unittest.TestCase):
    def test_new_workspace_id_format_and_uniqueness(self):
        ids = {new_workspace_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for ws_id in ids:
            self.assertIsNotNone(_WS_GENERATED_RE.fullmatch(ws_id))

    def test_blank_create_mints_unique_id_and_stamps_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("", label="My Space")
            self.assertIsNotNone(_WS_GENERATED_RE.fullmatch(ws.id))
            self.assertEqual(ws.label, "My Space")
            self.assertEqual(ws.origin_host_id, host.host_id())
            self.assertEqual(ws.to_dict()["origin_host_id"], host.host_id())
            self.assertEqual(_read_meta(ws.dir)["origin_host_id"], host.host_id())

    def test_explicit_create_preserves_remote_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("work", origin_host_id="host_remote123")
            self.assertEqual(ws.origin_host_id, "host_remote123")
            self.assertEqual(ws.to_dict()["origin_host_id"], "host_remote123")
            self.assertEqual(
                _read_meta(ws.dir)["origin_host_id"], "host_remote123"
            )

    def test_create_preserves_origin_already_stamped_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            root = host.workspaces_dir / "ws_adopt"
            root.mkdir(parents=True)
            _write_meta(
                root,
                {"id": "ws_adopt", "origin_host_id": "host_remote123"},
            )
            ws = host.create("ws_adopt", origin_host_id="host_local999")
            self.assertEqual(ws.origin_host_id, "host_remote123")
            self.assertEqual(
                _read_meta(root)["origin_host_id"], "host_remote123"
            )

    def test_create_rejects_invalid_origin_host_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            for bad in (
                "bad host",
                "bad\nhost",
                "bad\x00host",
                "x" * 129,
                "host/remote",
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        host.create("ws_demo", origin_host_id=bad)

    def test_update_workspace_preserves_backfills_and_rejects_origin_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("ws_demo", origin_host_id="host_original1")

            ws = host.update_workspace("ws_demo", label="Renamed")
            self.assertEqual(ws.origin_host_id, "host_original1")
            ws = host.update_workspace(
                "ws_demo", origin_host_id="host_original1"
            )
            self.assertEqual(ws.origin_host_id, "host_original1")
            with self.assertRaisesRegex(ValueError, "origin_host_id is immutable"):
                host.update_workspace("ws_demo", origin_host_id="host_other999")
            self.assertEqual(
                _read_meta(ws.dir)["origin_host_id"], "host_original1"
            )

            meta = _read_meta(ws.dir)
            meta.pop("origin_host_id")
            _write_meta(ws.dir, meta)
            ws = host.update_workspace(
                "ws_demo", origin_host_id="host_backfill1"
            )
            self.assertEqual(ws.origin_host_id, "host_backfill1")
            self.assertEqual(
                _read_meta(ws.dir)["origin_host_id"], "host_backfill1"
            )
            with self.assertRaisesRegex(ValueError, "origin_host_id is immutable"):
                host.update_workspace("ws_demo", origin_host_id="host_other999")


class TestArchiveLifecycle(unittest.TestCase):
    def test_archive_list_restore_roundtrip_preserves_files_and_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            ws = host.create(
                "ws_demo", label="Demo Space", origin_host_id="host_remote123"
            )
            (ws.dir / "memory").mkdir(parents=True)
            (ws.dir / "memory" / "note.md").write_text("payload", encoding="utf-8")

            archive = host.delete("ws_demo")
            rows = host.list_archived_workspaces()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["archive_id"], archive.name)
            self.assertEqual(row["id"], "ws_demo")
            self.assertEqual(row["label"], "Demo Space")
            self.assertEqual(row["origin_host_id"], "host_remote123")
            self.assertEqual(row["dir"], str(archive))
            parsed_stamp = datetime.fromisoformat(row["archived_at"])
            self.assertEqual(parsed_stamp.tzinfo, timezone.utc)

            restored = host.restore_workspace(row["archive_id"])
            self.assertEqual(restored.id, "ws_demo")
            self.assertEqual(restored.origin_host_id, "host_remote123")
            self.assertFalse(archive.exists())
            self.assertEqual(
                (restored.dir / "memory" / "note.md").read_text(encoding="utf-8"),
                "payload",
            )
            self.assertEqual(host.list_archived_workspaces(), [])

    def test_restore_refuses_when_workspace_id_already_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            host.create("ws_demo")
            archive = host.delete("ws_demo")
            host.create("ws_demo")
            with self.assertRaisesRegex(
                ValueError, "workspace id already exists: 'ws_demo'"
            ):
                host.restore_workspace(archive.name)
            self.assertTrue((archive / "workspace.json").is_file())

    def test_purge_archived_workspace_permanently_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            host.create("ws_demo")
            archive = host.delete("ws_demo")
            self.assertEqual(len(host.list_archived_workspaces()), 1)
            out = host.purge_archived_workspace(archive.name)
            self.assertEqual(out, archive)
            self.assertFalse(archive.exists())
            self.assertEqual(host.list_archived_workspaces(), [])

    def test_restore_and_purge_reject_path_traversal_and_unknown_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            for bad in ("../default", "foo/bar", "foo\\bar", "..", "ws..x"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        host.restore_workspace(bad)
                    with self.assertRaises(ValueError):
                        host.purge_archived_workspace(bad)
            for method in (host.restore_workspace, host.purge_archived_workspace):
                with self.assertRaisesRegex(
                    ValueError, "unknown archived workspace: 'ws_missing'"
                ):
                    method("ws_missing")

    def test_symlink_inside_trash_is_rejected_and_not_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            _write_meta(outside, {"id": "ws_external", "label": "External"})
            trash = host.workspaces_dir / ".trash"
            trash.mkdir(parents=True)
            link = trash / "ws_link-20260102T030405"
            try:
                os.symlink(outside, link, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"directory symlinks unavailable: {exc}")

            self.assertEqual(host.list_archived_workspaces(), [])
            with self.assertRaises(ValueError):
                host.restore_workspace(link.name)
            with self.assertRaises(ValueError):
                host.purge_archived_workspace(link.name)
            self.assertTrue((outside / "workspace.json").is_file())

    def test_same_second_repeat_archive_does_not_nest_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            host.create("ws_demo")
            with patch("agents_workspace.workspace.datetime") as frozen:
                frozen.now.return_value.strftime.return_value = _FIXED_STAMP
                first = host.delete("ws_demo")

            host.create("ws_demo")
            with patch("agents_workspace.workspace.datetime") as frozen:
                frozen.now.return_value.strftime.return_value = _FIXED_STAMP
                second = host.delete("ws_demo")

            self.assertNotEqual(first.name, second.name)
            self.assertTrue((first / "workspace.json").is_file())
            self.assertTrue((second / "workspace.json").is_file())
            self.assertFalse((first / "ws_demo").exists())
            self.assertRegex(second.name, r"^ws_demo-20260102T030405-[0-9a-f]{4}$")
            self.assertEqual(len(host.list_archived_workspaces()), 2)

    def test_archive_listing_and_restore_fall_back_to_name_for_missing_meta_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            host.create("ws_demo", label="Demo Space")
            archive = host.delete("ws_demo")
            meta = _read_meta(archive)
            meta.pop("id")
            meta.pop("label")
            _write_meta(archive, meta)

            row = host.list_archived_workspaces()[0]
            self.assertEqual(row["id"], "ws_demo")
            self.assertEqual(row["label"], "ws_demo")
            restored = host.restore_workspace(archive.name)
            self.assertEqual(restored.id, "ws_demo")


if __name__ == "__main__":
    unittest.main()
