"""Hard-delete and archive purge tolerate read-only files (Windows WinError 5)."""

from __future__ import annotations

import os
import tempfile
import unittest

from agents_workspace import Host


def _host_with_home(tmp: str) -> Host:
    host = Host.open(tmp)
    host.create("home")
    host.set_home_workspace("home")
    return host


def _make_readonly_file(ws_dir, rel="schedules/projection/index.json"):
    f = ws_dir / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{}", encoding="utf-8")
    os.chmod(f, 0o444)
    return f


class TestDeleteReadonly(unittest.TestCase):
    def test_hard_delete_workspace_with_readonly_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            ws = host.create("ws_ro")
            _make_readonly_file(ws.dir)
            out = host.delete("ws_ro", hard=True)
            self.assertFalse(out.exists())
            self.assertFalse(ws.dir.exists())

    def test_purge_archived_workspace_with_readonly_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = _host_with_home(tmp)
            ws = host.create("ws_ro")
            _make_readonly_file(ws.dir)
            archive = host.delete("ws_ro")
            self.assertTrue((archive / "schedules" / "projection" / "index.json").is_file())
            out = host.purge_archived_workspace(archive.name)
            self.assertEqual(out, archive)
            self.assertFalse(archive.exists())


if __name__ == "__main__":
    unittest.main()
