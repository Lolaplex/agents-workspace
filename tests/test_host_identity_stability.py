"""Synthetic host-identity stability gates.

These tests isolate HOME/AGENTS_HOST_DIR in TemporaryDirectory instances:
no production host state, relay runtime, or device registry is touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_workspace import Host, Workspace


def _read_agents(host: Host) -> dict:
    return json.loads(host.agents_json.read_text(encoding="utf-8"))


class TestConcurrentHostIdentity(unittest.TestCase):
    def test_concurrent_host_id_initialization_converges(self) -> None:
        """Concurrent first boots must never hand out several host ids."""
        workers = 12
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            start = threading.Barrier(workers)
            calls = 0
            calls_lock = threading.Lock()
            all_entered = threading.Event()
            ids: list[str] = []
            errors: list[BaseException] = []
            out_lock = threading.Lock()

            def slow_missing_did(_host: Host) -> str:
                nonlocal calls
                with calls_lock:
                    calls += 1
                    if calls == workers:
                        all_entered.set()
                all_entered.wait(0.35)
                return ""

            def worker() -> None:
                try:
                    start.wait(timeout=2)
                    hid = host.host_id()
                    with out_lock:
                        ids.append(hid)
                except BaseException as exc:
                    with out_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(workers)]
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                side_effect=slow_missing_did,
            ):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            self.assertEqual(len(ids), workers)
            self.assertEqual(len(set(ids)), 1, sorted(set(ids)))
            data = _read_agents(host)
            self.assertEqual(data["host_id"], ids[0])
            self.assertTrue(ids[0].startswith("host_"))

    def test_concurrent_process_initialization_converges(self) -> None:
        workers = 6
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "host"
            gate = Path(tmp) / "go"
            root.mkdir()
            script = (
                "import os,sys,time\n"
                "from agents_workspace import Host\n"
                "deadline=time.monotonic()+5\n"
                "while not os.path.exists(sys.argv[2]):\n"
                "    if time.monotonic() >= deadline: raise SystemExit(3)\n"
                "    time.sleep(0.005)\n"
                "print(Host.open(sys.argv[1]).host_id())\n"
            )
            env = dict(os.environ)
            src = str(Path(__file__).resolve().parents[1] / "src")
            env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", script, str(root), str(gate)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                for _ in range(workers)
            ]
            gate.write_text("go", encoding="utf-8")
            results = [proc.communicate(timeout=10) for proc in procs]
            self.assertTrue(all(proc.returncode == 0 for proc in procs), results)
            ids = [out.strip() for out, _err in results]
            self.assertEqual(len(set(ids)), 1, ids)
            self.assertEqual(_read_agents(Host.open(root))["host_id"], ids[0])

    def test_concurrent_agents_json_writers_do_not_lose_keys(self) -> None:
        """host_id/default/owner/label writers serialize their read-merge-write."""
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.create("alpha")
            seeded = _read_agents(host)
            seeded["custom"] = {"keep": True}
            host.agents_json.write_text(json.dumps(seeded), encoding="utf-8")
            start = threading.Barrier(4)
            errors: list[BaseException] = []
            lock = threading.Lock()

            def run(fn) -> None:
                try:
                    start.wait(timeout=2)
                    fn()
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            jobs = [
                lambda: host.host_id(),
                lambda: host.set_host_label("fleet-box"),
                lambda: host.set_owner_user("u_owner01"),
                lambda: host.set_home_workspace("alpha"),
            ]
            threads = [threading.Thread(target=run, args=(fn,)) for fn in jobs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            data = _read_agents(host)
            self.assertTrue(str(data.get("host_id") or "").startswith("host_"))
            self.assertEqual(data.get("host_label"), "fleet-box")
            self.assertEqual(data.get("owner_user"), "u_owner01")
            self.assertEqual(data.get("home_workspace"), "alpha")
            self.assertEqual(data.get("default_workspace"), "alpha")
            self.assertEqual(data.get("custom"), {"keep": True})


class TestHostIdentityPrecedence(unittest.TestCase):
    def test_explicit_id_and_config_win_over_did_lookup(self) -> None:
        """A present agents.json identity is never replaced by a DID."""
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            host.agents_json.write_text(
                json.dumps(
                    {
                        "host_id": "host_explicit",
                        "default_workspace": "kept",
                        "custom": {"keep": True},
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                return_value="did:key:zOther",
            ):
                self.assertEqual(host.host_id(), "host_explicit")
            data = _read_agents(host)
            self.assertEqual(data["host_id"], "host_explicit")
            self.assertEqual(data["default_workspace"], "kept")
            self.assertEqual(data["custom"], {"keep": True})

    def test_same_did_never_merges_explicit_host_ids(self) -> None:
        with tempfile.TemporaryDirectory() as one_tmp, tempfile.TemporaryDirectory() as two_tmp:
            one = Host.open(one_tmp)
            two = Host.open(two_tmp)
            for host, hid in ((one, "host_one"), (two, "host_two")):
                host.dir.mkdir(parents=True, exist_ok=True)
                host.agents_json.write_text(
                    json.dumps({"host_id": hid}), encoding="utf-8"
                )
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                return_value="did:key:zSharedDevice",
            ):
                self.assertEqual(one.host_id(), "host_one")
                self.assertEqual(two.host_id(), "host_two")

    def test_did_fallback_is_frozen_once_resolved(self) -> None:
        """A later different/missing DID must never rewrite the host identity.

        Freezing the first resolved value is not cross-host sameness inference:
        agents.json remains authoritative and a DID can never overwrite it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                return_value="did:key:zFirst",
            ):
                first = host.host_id()
            self.assertEqual(first, "did:key:zFirst")
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                return_value="did:key:zSecond",
            ):
                self.assertEqual(host.host_id(), first)
            self.assertEqual(_read_agents(host)["host_id"], first)

    def test_keyed_host_did_lookup_failure_never_mints_replacement(self) -> None:
        """Redeploy/config loss plus a present host key must fail, not re-key."""
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.keys.mkdir(parents=True, exist_ok=True)
            (host.keys / "host.ed25519").write_bytes(b"seed")
            host.dir.mkdir(parents=True, exist_ok=True)
            with patch(
                "agents_workspace.workspace._agents_keys_did",
                return_value="did:key:zStableHost",
            ):
                first = host.host_id()
            self.assertEqual(first, "did:key:zStableHost")
            host.agents_json.unlink()
            with patch(
                "agents_workspace.workspace._agents_keys_did", return_value=""
            ):
                with self.assertRaises(RuntimeError):
                    host.host_id()
            self.assertFalse(host.agents_json.exists())

    def test_legacy_default_workspace_path_keeps_one_identity(self) -> None:
        """The legacy literal `default` path neither rekeys nor drops config."""
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            ws = host.create("default", label="Legacy Default")
            first = host.host_id()
            again = host.resolve_entry_workspace({"AGENTS_WORKSPACE": "default"})
            self.assertEqual(again.id, ws.id)
            self.assertEqual(host.host_id(), first)
            data = _read_agents(host)
            self.assertEqual(data["host_id"], first)

    def test_legacy_ad_hoc_host_layout_does_not_rekey(self) -> None:
        """Pre-migration legacy roots stay ad-hoc workspaces and keep host_id."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "memory").mkdir()
            host = Host.open(root)
            first = host.host_id()
            with self.assertWarns(DeprecationWarning):
                ws = Workspace.from_env({"AGENTS_HOST_DIR": str(root)})
            self.assertEqual(ws.dir, root)
            self.assertEqual(host.host_id(), first)


class TestUpdateHostConfig(unittest.TestCase):
    def test_update_host_config_shallow_merges_without_dropping_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            host.agents_json.write_text(
                json.dumps(
                    {
                        "host_id": "host_keep",
                        "host_label": "old",
                        "custom": {"nested": True},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            merged = host.update_host_config(host_label="new", extra=2)
            self.assertEqual(
                merged,
                {
                    "host_id": "host_keep",
                    "host_label": "new",
                    "custom": {"nested": True},
                    "extra": 2,
                },
            )
            self.assertEqual(_read_agents(host), merged)

    def test_update_host_config_concurrent_writers_do_not_lose_keys(self) -> None:
        workers = 8
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            start = threading.Barrier(workers)
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                try:
                    start.wait(timeout=2)
                    host.update_host_config(**{f"k{idx}": idx})
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            threads = [
                threading.Thread(target=worker, args=(idx,)) for idx in range(workers)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            data = _read_agents(host)
            self.assertEqual(
                {key: data.get(key) for key in (f"k{idx}" for idx in range(workers))},
                {f"k{idx}": idx for idx in range(workers)},
            )

    def test_update_host_config_never_repairs_corrupt_config_by_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            host.agents_json.write_text("{corrupt", encoding="utf-8")
            before = host.agents_json.read_bytes()
            with self.assertRaisesRegex(ValueError, "malformed host config"):
                host.update_host_config(host_label="new")
            self.assertEqual(host.agents_json.read_bytes(), before)


class TestMalformedOrUnreadableHostConfig(unittest.TestCase):
    def test_malformed_agents_json_is_not_rewritten_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            host.agents_json.write_text("{corrupt", encoding="utf-8")
            before = host.agents_json.read_bytes()
            with patch(
                "agents_workspace.workspace._agents_keys_did", return_value=""
            ):
                with self.assertRaises(ValueError):
                    host.host_id()
            self.assertEqual(host.agents_json.read_bytes(), before)

    def test_non_object_agents_json_is_not_rewritten_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            host.agents_json.write_text('["not", "an", "object"]\n', encoding="utf-8")
            before = host.agents_json.read_bytes()
            with patch(
                "agents_workspace.workspace._agents_keys_did", return_value=""
            ):
                with self.assertRaises(ValueError):
                    host.host_id()
            self.assertEqual(host.agents_json.read_bytes(), before)

    def test_present_malformed_host_id_is_not_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            original = json.dumps({"host_id": "", "custom": "keep"}) + "\n"
            host.agents_json.write_text(original, encoding="utf-8")
            with patch(
                "agents_workspace.workspace._agents_keys_did", return_value=""
            ):
                with self.assertRaises(ValueError):
                    host.host_id()
            self.assertEqual(
                host.agents_json.read_text(encoding="utf-8"), original
            )

    @unittest.skipIf(os.name == "nt", "POSIX mode-bit oracle")
    def test_unreadable_agents_json_is_not_replaced_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = Host.open(tmp)
            host.dir.mkdir(parents=True, exist_ok=True)
            original = json.dumps({"host_id": "host_keep", "custom": 1}) + "\n"
            host.agents_json.write_text(original, encoding="utf-8")
            host.agents_json.chmod(0)
            try:
                try:
                    host.agents_json.read_text(encoding="utf-8")
                except PermissionError:
                    pass
                else:
                    self.skipTest("privileged reader ignores mode bits")
                with patch(
                    "agents_workspace.workspace._agents_keys_did", return_value=""
                ):
                    with self.assertRaises(ValueError):
                        host.host_id()
            finally:
                host.agents_json.chmod(0o600)
            self.assertEqual(
                host.agents_json.read_text(encoding="utf-8"), original
            )


if __name__ == "__main__":
    unittest.main()
