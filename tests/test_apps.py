"""Other agent apps get the suite's tools without losing their own settings."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agents_workspace import apps

ENTRY = {"command": sys.executable, "args": ["-m", "agents_memory.mcp_server"]}
ZED = """// Zed settings
{
  "theme": "One Dark", // keep me
  "context_servers": {
    /* mine */
    "github": { "command": "gh", "args": ["mcp"], },
  },
}
"""


class AppsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        for patch in (
                mock.patch.object(Path, "home", return_value=self.home),
                mock.patch.object(sys, "platform", "linux"),
                mock.patch.object(apps, "tool_entries",
                                  return_value={"agents-memory": ENTRY})):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, name: str, text: str) -> Path:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_only_installed_apps_are_listed(self) -> None:
        self.assertEqual(apps.list_apps(), [])
        self.put(".claude.json", "{}")
        (self.home / ".cursor").mkdir()
        self.assertEqual([r["id"] for r in apps.list_apps()],
                         ["claude-code", "cursor"])
        with self.assertRaises(KeyError):
            apps.set_connected("zed", True)

    def test_round_trip_keeps_comments_and_other_servers(self) -> None:
        path = self.put(".config/zed/settings.json", ZED)
        path.chmod(0o600)
        row, = apps.set_connected("zed", True)
        self.assertEqual((row["connected"], row["tools"], row["error"]),
                         (True, ["agents-memory"], ""))
        text = path.read_text()
        self.assertIn("// keep me", text)
        self.assertIn("/* mine */", text)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(apps._plain(text)), {
            "theme": "One Dark",
            "context_servers": {
                "agents-memory": ENTRY,
                "github": {"command": "gh", "args": ["mcp"]}}})

        apps.set_connected("zed", True)
        self.assertEqual(path.read_text(), text)
        row, = apps.set_connected("zed", False)
        self.assertFalse(row["connected"])
        self.assertEqual(json.loads(apps._plain(path.read_text())),
                         json.loads(apps._plain(ZED)))

    def test_json_shapes(self) -> None:
        for before in ("", "{}", '{"a": 1}', '{"mcpServers": {}}',
                       '{"mcpServers": {"x": {"command": "x"}}, "b": "{,}"}',
                       '{"mcpServers": {"x": {}, "agents-memory": {"command": "old"}}}',
                       '{"mcpServers": {"agents-memory": {}, "x": {}}}'):
            with self.subTest(before=before):
                path = self.put(".cursor/mcp.json", before)
                old = json.loads(before or "{}")
                old.get("mcpServers", {}).pop("agents-memory", None)
                apps.set_connected("cursor", True)
                data = json.loads(path.read_text())
                self.assertEqual(data["mcpServers"].pop("agents-memory"), ENTRY)
                self.assertEqual({**data, "mcpServers": data["mcpServers"]},
                                 {**old, "mcpServers": old.get("mcpServers", {})})
                apps.set_connected("cursor", False)
                self.assertEqual(json.loads(path.read_text())["mcpServers"],
                                 old.get("mcpServers", {}))

    def test_codex_toml(self) -> None:
        path = self.put(".codex/config.toml", (
            '# mine\nmodel = "x"\n\n[mcp_servers.agents-memory]\ncommand = "old"\n'
            '[mcp_servers.agents-memory.env]\nA = "1"\n\n[mcp_servers.gh]\ncommand = "gh"\n'))
        apps.set_connected("codex", True)
        data = tomllib.loads(path.read_text())
        self.assertEqual(data["mcp_servers"],
                         {"agents-memory": ENTRY, "gh": {"command": "gh"}})
        apps.set_connected("codex", False)
        self.assertEqual(tomllib.loads(path.read_text()),
                         {"model": "x", "mcp_servers": {"gh": {"command": "gh"}}})
        self.assertIn("# mine", path.read_text())

    def test_a_package_can_register_only_itself(self) -> None:
        old = {"agents-memory": {"command": "old"}, "agents-traces": {"command": "t"}}
        path = self.put(".cursor/mcp.json", json.dumps({"mcpServers": old}))
        apps.set_connected("cursor", True, ("agents-memory",))
        self.assertEqual(json.loads(path.read_text())["mcpServers"],
                         {**old, "agents-memory": ENTRY})
        apps.set_connected("cursor", False, ("agents-memory",))
        self.assertEqual(json.loads(path.read_text())["mcpServers"],
                         {"agents-traces": {"command": "t"}})

    def test_one_broken_file_is_left_alone_and_reported(self) -> None:
        broken = self.put(".cursor/mcp.json", '{"mcpServers": ')
        self.put(".claude.json", "{}")
        rows = {r["id"]: r for r in apps.set_connected("all", True)}
        self.assertTrue(rows["claude-code"]["connected"])
        self.assertTrue(rows["cursor"]["error"])
        self.assertEqual(broken.read_text(), '{"mcpServers": ')


if __name__ == "__main__":
    unittest.main()
