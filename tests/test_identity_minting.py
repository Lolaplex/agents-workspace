"""Board #263 pinning tests: unified id validation, universal minting,
and embedded-id divergence detection."""

from __future__ import annotations

import json
import logging
import re
import tempfile
import unittest
from pathlib import Path

from agents_workspace import Host, new_workspace_id
from agents_workspace.secrets import doctor
from agents_workspace.workspace import _is_valid_id, _valid_id


class TestUnifiedValidation(unittest.TestCase):
    def test_legacy_ids_stay_valid(self):
        for legacy in ("default", "testing", "sync-test", "sync_test",
                       "ws_0458a6092b45", "a"):
            self.assertTrue(_is_valid_id(legacy), legacy)
            self.assertEqual(_valid_id(legacy), legacy)

    def test_dotted_ids_rejected(self):
        for dotted in ("a.b", "my.project", "..", ".hidden", "a..b"):
            self.assertFalse(_is_valid_id(dotted), dotted)
            with self.assertRaises(ValueError):
                _valid_id(dotted)

    def test_length_cap_64(self):
        self.assertTrue(_is_valid_id("x" * 64))
        self.assertFalse(_is_valid_id("x" * 65))
        with self.assertRaises(ValueError):
            _valid_id("x" * 65)

    def test_shape_rules(self):
        self.assertFalse(_is_valid_id(""))
        self.assertFalse(_is_valid_id("_lead"))
        self.assertFalse(_is_valid_id("-lead"))
        self.assertFalse(_is_valid_id("white space"))
        self.assertFalse(_is_valid_id("slash/sep"))
        self.assertTrue(_is_valid_id("A1_-"))

    def test_mint_format(self):
        for _ in range(20):
            self.assertRegex(new_workspace_id(), r"^ws_[0-9a-f]{12}$")


class TestMintedCreation(unittest.TestCase):
    def test_blank_id_mints_unique_ws_hex(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            one = host.create("")
            two = host.create("")
            self.assertRegex(one.id, r"^ws_[0-9a-f]{12}$")
            self.assertRegex(two.id, r"^ws_[0-9a-f]{12}$")
            self.assertNotEqual(one.id, two.id)
            self.assertTrue((Path(tmp) / "workspaces" / one.id).is_dir())

    def test_label_is_freeform_and_never_the_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("", label="my projekt ü.ä")
            self.assertEqual(ws.label, "my projekt ü.ä")
            self.assertRegex(ws.id, r"^ws_[0-9a-f]{12}$")

    def test_explicit_lowlevel_id_still_accepted(self):
        """Host.create is the low-level API the sync wire paths use:
        verbatim ids must remain possible there (zero migration)."""
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("wire-verbatim")
            self.assertEqual(ws.id, "wire-verbatim")


class TestEmbeddedIdDivergence(unittest.TestCase):
    def _diverge(self, tmp: str, ws_id: str = "alpha") -> Path:
        meta_path = (
            Path(tmp) / "workspaces" / ws_id / "workspace.json"
        )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["id"] = "evil-other"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return meta_path

    def test_directory_name_is_canonical(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("alpha")
            self._diverge(tmp)
            with self.assertLogs(
                "agents_workspace.workspace", level=logging.WARNING
            ) as cm:
                ws = host.workspace("alpha")
            self.assertEqual(ws.id, "alpha")
            self.assertTrue(
                any("divergence" in line for line in cm.output),
                cm.output,
            )

    def test_no_warning_when_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("alpha")
            logger = logging.getLogger("agents_workspace.workspace")
            seen: list[logging.LogRecord] = []

            class _Probe(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    seen.append(record)

            probe = _Probe()
            logger.addHandler(probe)
            try:
                ws = host.workspace("alpha")
            finally:
                logger.removeHandler(probe)
            self.assertEqual(ws.id, "alpha")
            self.assertFalse(
                [r for r in seen if "divergence" in r.getMessage()],
                [r.getMessage() for r in seen],
            )

    def test_doctor_reports_divergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("alpha")
            self._diverge(tmp)
            report = doctor(host)
            hits = [
                issue
                for issue in report["issues"]
                if "diverges from directory" in issue["message"]
            ]
            self.assertEqual(len(hits), 1, report["issues"])
            self.assertIn("evil-other", hits[0]["message"])
            self.assertIn("alpha", hits[0]["message"])

    def test_doctor_clean_when_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("alpha")
            report = doctor(host)
            self.assertFalse(
                [
                    issue
                    for issue in report["issues"]
                    if "diverges from directory" in issue["message"]
                ],
                report["issues"],
            )


class TestInitFallbackFormat(unittest.TestCase):
    def test_init_fallback_mints_12hex_format(self):
        """The divergent ws_+16hex fallback in Workspace.init is aligned
        to the canonical ws_+12hex mint format. In practice it is near-
        dead: it fires only when both the object id and the directory
        name are empty — an ad-hoc workspace rooted at a filesystem
        root with no workspace.json. Host-constructed workspaces always
        carry id == directory name, so it never fires for them."""
        import agents_workspace.workspace as mod

        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("alpha")
            from dataclasses import replace as dc_replace

            root_anchor = Path(Path(tmp).anchor)
            bare = dc_replace(ws, id="", dir=root_anchor)
            self.assertEqual(bare.dir.name, "")
            captured: dict = {}
            real_write = mod._atomic_json_write

            def _capture(path, data):
                captured.update(dict(data))
                return path

            mod._atomic_json_write = _capture
            try:
                bare.init()
            finally:
                mod._atomic_json_write = real_write
            self.assertRegex(captured["id"], r"^ws_[0-9a-f]{12}$")
            self.assertFalse((root_anchor / "workspace.json").exists())


if __name__ == "__main__":
    unittest.main()
