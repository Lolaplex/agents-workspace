"""Isolation dispatch, container path/env rewriting, passthrough allowlist."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_workspace import Host
from agents_workspace import runtime


def _ws(tmp: str, ws_id: str = "qa", isolation: str = ""):
    host = Host(dir=Path(tmp))
    ws = host.create(ws_id)
    if isolation:
        from dataclasses import replace

        ws = replace(ws, isolation=isolation)
    return ws


class TestIsolationOf(unittest.TestCase):
    def test_default_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            self.assertEqual(runtime.isolation_of(ws), "local")

    def test_env_default_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            env = {runtime.ENV_ISOLATION: "container"}
            self.assertEqual(runtime.isolation_of(ws, env), "container")

    def test_manifest_wins_over_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            env = {runtime.ENV_ISOLATION: "local"}
            self.assertEqual(runtime.isolation_of(ws, env), "container")


class TestContainerPath(unittest.TestCase):
    def test_root_and_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            self.assertEqual(
                runtime._to_container_path(ws, str(ws.dir)), "/ws"
            )
            child = ws.dir / "inbox" / "f.txt"
            self.assertEqual(
                runtime._to_container_path(ws, str(child)),
                "/ws/inbox/f.txt",
            )

    def test_windows_separators_normalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            win = str(ws.dir).replace("/", "\\") + "\\inbox\\x.txt"
            self.assertTrue(runtime._to_container_path(ws, win).startswith("/ws/"))

    def test_outside_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            self.assertEqual(
                runtime._to_container_path(ws, "/elsewhere/x"), "/elsewhere/x"
            )

    def test_env_and_argv_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            env = {"A": str(ws.dir), "B": "plain"}
            out = runtime.to_container_env(ws, env)
            self.assertEqual(out["A"], "/ws")
            self.assertEqual(out["B"], "plain")
            argv = runtime.to_container_argv(ws, [str(ws.dir / "f"), "--flag"])
            self.assertEqual(argv, ["/ws/f", "--flag"])


class TestPassthrough(unittest.TestCase):
    def test_allowlist_blocks_infra_and_unknown_agents_vars(self):
        keys = runtime._passthrough_keys(
            {
                "GH_TOKEN": "x",
                "OPENROUTER_API_KEY": "x",
                "AGENTS_WORKSPACE": "w",
                "AGENTS_BROWSER_PROFILE_NAME": "work",
                "AGENTS_SYNC_TOKEN": "secret-sync",
                "AGENTS_APPROVAL_TOKEN": "secret-app",
                "GIT_ASKPASS": "/tmp/askpass",
                "RELAY_SECRET": "rsec",
                "RELAY_WEB_TOKEN": "rweb",
                "TELEGRAM_BOT_TOKEN": "tbot",
                "USERPROFILE": "C:/Users/x",
                "RANDOM_SECRET": "x",
            }
        )
        self.assertIn("GH_TOKEN", keys)
        self.assertIn("OPENROUTER_API_KEY", keys)
        self.assertIn("AGENTS_WORKSPACE", keys)
        self.assertIn("AGENTS_BROWSER_PROFILE_NAME", keys)
        for blocked in (
            "AGENTS_SYNC_TOKEN",
            "AGENTS_APPROVAL_TOKEN",
            "GIT_ASKPASS",
            "RELAY_SECRET",
            "RELAY_WEB_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "USERPROFILE",
            "RANDOM_SECRET",
        ):
            self.assertNotIn(blocked, keys)

    def test_ensure_container_sets_hardening_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            calls = []

            def fake_docker(*args):
                calls.append(args)
                if args[0] == "inspect":
                    return subprocess.CompletedProcess(args, 1, "", "")
                return subprocess.CompletedProcess(args, 0, "ok", "")

            with patch.object(runtime, "docker_bin", return_value="docker"), \
                    patch.object(runtime, "_docker", side_effect=fake_docker):
                runtime.ensure_container(ws, env={})
            run_args = [c for c in calls if c[0] == "run"][0]
            self.assertIn("--cap-drop=ALL", run_args)
            self.assertIn("--security-opt=no-new-privileges", run_args)


class TestSpawnLocal(unittest.TestCase):
    def test_local_spawn_is_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            proc = runtime.spawn(
                ws, ["python", "-c", "print(1)"], {}, pipes=True
            )
            out, _ = proc.communicate(timeout=10)
            self.assertEqual(out.strip(), "1")


class TestContainerGuards(unittest.TestCase):
    def test_container_without_docker_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            with patch.object(runtime, "docker_bin", return_value=None):
                with self.assertRaises(RuntimeError):
                    runtime.ensure_container(ws, env={})

    def test_sweep_no_docker_is_noop(self):
        with patch.object(runtime, "docker_bin", return_value=None):
            self.assertEqual(runtime.sweep(), [])


class TestDeleteStopsContainer(unittest.TestCase):
    def test_delete_stops_ws_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Host(dir=Path(tmp))
            host.create("home")
            host.set_home_workspace("home")
            ws = host.create("qa")
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch("agents_workspace.workspace.subprocess.run", fake_run), \
                    patch.object(runtime, "docker_bin", return_value="docker"):
                host.delete("qa", hard=True)
            joined = [" ".join(c) for c in calls]
            self.assertTrue(
                any("rm" in c and f"klanker-ws-{ws.id}" in c for c in joined)
                or any(
                    "stop" in c and f"klanker-ws-{ws.id}" in c for c in joined
                ),
                joined,
            )
            self.assertFalse(ws.dir.exists())


if __name__ == "__main__":
    unittest.main()



def _shared_ws(tmp, ws_id="sh", isolation="", execution=None):
    from dataclasses import replace
    ws = _ws(tmp, ws_id, isolation)
    ws = replace(ws, sync_policy="shared", execution=execution or {})
    return ws


class TestDockerTimeout(unittest.TestCase):
    def test_timeout_passed_to_subprocess(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(runtime.subprocess, "run", fake_run):
            runtime._docker("ps")
        self.assertEqual(seen.get("timeout"), 15.0)

    def test_custom_timeout(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(runtime.subprocess, "run", fake_run):
            runtime._docker("ps", timeout=3.5)
        self.assertEqual(seen.get("timeout"), 3.5)


class TestPassthroughGitBlocking(unittest.TestCase):
    ENV = {
        "GH_TOKEN": "pat",
        "GITHUB_TOKEN": "pat2",
        "GIT_AUTHOR_NAME": "x",
        "GIT_COMMITTER_EMAIL": "x@y",
        "OPENAI_API_KEY": "ok",
    }

    def test_default_allows_git(self):
        keys = runtime._passthrough_keys(self.ENV)
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL"):
            self.assertIn(k, keys)

    def test_guest_blocks_git(self):
        keys = runtime._passthrough_keys(self.ENV, allow_host_git=False)
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL"):
            self.assertNotIn(k, keys)
        self.assertIn("OPENAI_API_KEY", keys)


class TestContainerHardening(unittest.TestCase):
    def _run_args(self, ws, env=None):
        calls = []

        def fake_docker(*args, **kw):
            calls.append(args)
            if args[0] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "")
            return subprocess.CompletedProcess(args, 0, "ok", "")

        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake_docker):
            runtime.ensure_container(ws, env=env if env is not None else {})
        return [c for c in calls if c[0] == "run"][0]

    def test_resource_limits_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            args = self._run_args(ws)
            self.assertIn("--pids-limit=256", args)
            self.assertIn("--memory=512m", args)
            self.assertIn("--cpus=1", args)

    def test_resource_limits_override(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ws = replace(ws, execution={
                "container_pids_limit": "64",
                "container_memory": "1g",
                "container_cpus": "2",
            })
            args = self._run_args(ws)
            self.assertIn("--pids-limit=64", args)
            self.assertIn("--memory=1g", args)
            self.assertIn("--cpus=2", args)

    def test_network_none_explicit(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ws = replace(ws, execution={"container_net": "none"})
            args = self._run_args(ws)
            self.assertIn("--network=none", args)

    def test_network_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            args = self._run_args(ws, env={"AGENTS_WS_CONTAINER_NET": "none"})
            self.assertIn("--network=none", args)

    def test_shared_workspace_defaults_network_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp, isolation="container")
            args = self._run_args(ws)
            self.assertIn("--network=none", args)

    def test_shared_workspace_explicit_bridge_keeps_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp, isolation="container",
                            execution={"container_net": "bridge"})
            args = self._run_args(ws)
            self.assertNotIn("--network=none", args)

    def test_solo_workspace_keeps_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            args = self._run_args(ws)
            self.assertNotIn("--network=none", args)


class TestGuestExecution(unittest.TestCase):
    def test_is_sandboxed(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = _ws(tmp)
            self.assertFalse(runtime.is_sandboxed(local))
            cont = _ws(tmp, isolation="container")
            self.assertTrue(runtime.is_sandboxed(cont))

    def test_guest_allowed_in_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ok, reason = runtime.guest_execution_allowed(ws)
            self.assertTrue(ok)
            self.assertEqual(reason, "")

    def test_guest_denied_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            ok, reason = runtime.guest_execution_allowed(ws)
            self.assertFalse(ok)
            self.assertIn("isolation=container", reason)

    def test_guest_local_optin_requires_strict_approval(self):
        import json
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            ws = replace(ws, execution={"allow_guest_local": True})
            ok, _ = runtime.guest_execution_allowed(ws)
            self.assertFalse(ok)
            ws.config.write_text(
                json.dumps({"approval": {"mode": "strict"}}), encoding="utf-8"
            )
            ok, reason = runtime.guest_execution_allowed(ws)
            self.assertTrue(ok)
            self.assertEqual(reason, "")

    def test_shared_isolation_env_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp)
            env = {"AGENTS_WS_DEFAULT_SHARED_ISOLATION": "container"}
            self.assertEqual(runtime.isolation_of(ws, env), "container")
            self.assertTrue(runtime.is_sandboxed(ws, env))
            solo = _ws(tmp)
            self.assertEqual(runtime.isolation_of(solo, env), "local")

    def test_manifest_isolation_wins_over_shared_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp, isolation="container")
            self.assertEqual(runtime.isolation_of(ws, {}), "container")


def _container_spawn_capture(ws, env):
    captured = {}

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd

        class _P:
            def communicate(self, timeout=None):
                return "", ""

        return _P()

    def fake_docker(*args, **kw):
        return subprocess.CompletedProcess(args, 0, "true", "")

    with patch.object(runtime, "docker_bin", return_value="docker"), \
            patch.object(runtime, "_docker", side_effect=fake_docker), \
            patch.object(runtime.subprocess, "Popen", fake_popen):
        runtime.spawn(ws, ["echo", "hi"], env, merge=False)
    return captured["cmd"]


class TestSpawnGuestGit(unittest.TestCase):
    def test_shared_spawn_strips_git_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp, isolation="container")
            env = {"GH_TOKEN": "pat", "GIT_AUTHOR_NAME": "x", "OPENAI_API_KEY": "k"}
            cmd = _container_spawn_capture(ws, env)
            self.assertNotIn("GH_TOKEN", cmd)
            self.assertNotIn("GIT_AUTHOR_NAME", cmd)
            self.assertIn("OPENAI_API_KEY", cmd)

    def test_shared_spawn_allow_host_git_optin(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _shared_ws(tmp, isolation="container",
                            execution={"allow_host_git": True})
            cmd = _container_spawn_capture(ws, {"GH_TOKEN": "pat"})
            self.assertIn("GH_TOKEN", cmd)

    def test_solo_spawn_keeps_git_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            cmd = _container_spawn_capture(ws, {"GH_TOKEN": "pat"})
            self.assertIn("GH_TOKEN", cmd)


class TestDockerReady(unittest.TestCase):
    def setUp(self):
        runtime.clear_docker_ready_cache()

    def tearDown(self):
        runtime.clear_docker_ready_cache()

    def test_no_docker_binary_is_false(self):
        with patch.object(runtime, "docker_bin", return_value=None):
            self.assertFalse(runtime.docker_ready(cache_ttl=0))

    def test_info_rc0_is_true(self):
        def fake(*args, **kw):
            return subprocess.CompletedProcess(args, 0, "24.0.0", "")
        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake):
            self.assertTrue(runtime.docker_ready(cache_ttl=0))

    def test_info_rc_nonzero_is_false(self):
        def fake(*args, **kw):
            return subprocess.CompletedProcess(args, 1, "", "boom")
        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake):
            self.assertFalse(runtime.docker_ready(cache_ttl=0))

    def test_timeout_is_false(self):
        def fake(*args, **kw):
            raise subprocess.TimeoutExpired(cmd="docker", timeout=2)
        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake):
            self.assertFalse(runtime.docker_ready(cache_ttl=0))

    def test_oserror_is_false(self):
        def fake(*args, **kw):
            raise OSError("no such file")
        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake):
            self.assertFalse(runtime.docker_ready(cache_ttl=0))

    def test_cache_hit_skips_probe(self):
        calls = []

        def fake(*args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "24.0.0", "")

        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake):
            self.assertTrue(runtime.docker_ready(cache_ttl=60))
            self.assertTrue(runtime.docker_ready(cache_ttl=60))
        self.assertEqual(len(calls), 1)

    def test_cache_keyed_on_docker_host(self):
        calls = []

        def fake(*args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "24.0.0", "")

        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake), \
                patch.dict(os.environ, {"DOCKER_HOST": "tcp://a:2375"}):
            runtime.docker_ready(cache_ttl=60)
        with patch.object(runtime, "docker_bin", return_value="docker"), \
                patch.object(runtime, "_docker", side_effect=fake), \
                patch.dict(os.environ, {"DOCKER_HOST": "tcp://b:2375"}):
            runtime.docker_ready(cache_ttl=60)
        self.assertEqual(len(calls), 2)


class TestDefaultSharedIsolation(unittest.TestCase):
    def test_defaults_to_local(self):
        self.assertEqual(runtime.default_shared_isolation({}), "local")

    def test_container_opt_in(self):
        env = {"AGENTS_WS_DEFAULT_SHARED_ISOLATION": "container"}
        self.assertEqual(runtime.default_shared_isolation(env), "container")

    def test_case_insensitive(self):
        env = {"AGENTS_WS_DEFAULT_SHARED_ISOLATION": "Container"}
        self.assertEqual(runtime.default_shared_isolation(env), "container")

    def test_other_values_stay_local(self):
        env = {"AGENTS_WS_DEFAULT_SHARED_ISOLATION": "yes"}
        self.assertEqual(runtime.default_shared_isolation(env), "local")


class TestMountedFolders(unittest.TestCase):
    """klanker#175: attached folders bind-mounted into ws containers."""

    def test_empty_without_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            self.assertEqual(runtime.mounted_folders(ws, env={}), [])

    def test_maps_folder_to_work_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            folder = Path(tmp) / "shared-docs"
            folder.mkdir()
            ws.host.set_folders(ws.id, [str(folder)])
            mounts = runtime.mounted_folders(ws, env={})
            self.assertEqual(len(mounts), 1)
            host_path, container_path = mounts[0]
            self.assertEqual(Path(host_path), folder.resolve())
            self.assertEqual(container_path, "/work/shared-docs")

    def test_excludes_inside_ws_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            inside = ws.dir / "inner"
            inside.mkdir(parents=True, exist_ok=True)
            missing = Path(tmp) / "does-not-exist"
            ws.host.set_folders(ws.id, [str(inside), str(missing)])
            self.assertEqual(runtime.mounted_folders(ws, env={}), [])

    def test_slug_collision_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            d1 = Path(tmp) / "one" / "docs"
            d2 = Path(tmp) / "two" / "docs"
            d1.mkdir(parents=True)
            d2.mkdir(parents=True)
            ws.host.set_folders(ws.id, [str(d1), str(d2)])
            mounts = runtime.mounted_folders(ws, env={})
            self.assertEqual(len(mounts), 2)
            paths = sorted(c for _, c in mounts)
            self.assertEqual(paths, ["/work/docs", "/work/docs-2"])

    def test_external_configured_workdir_mounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ext = Path(tmp) / "external-work"
            ext.mkdir()
            ws.host.update_workspace(ws.id, workdir=str(ext))
            ws = ws.host.workspace(ws.id)
            mounts = runtime.mounted_folders(ws, env={})
            self.assertEqual(len(mounts), 1)
            self.assertEqual(mounts[0][1], "/work/external-work")

    def test_default_workdir_inside_ws_not_mounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            # ws.workdir is <ws>/work by default — inside ws.dir, no mount
            self.assertEqual(runtime.mounted_folders(ws, env={}), [])


class TestEnsureContainerMounts(unittest.TestCase):
    def _fake_docker_rc1(self, calls):
        def fake(*args, **kw):
            calls.append(args)
            if args[0] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "")
            return subprocess.CompletedProcess(args, 0, "ok", "")

        return fake

    def test_run_argv_contains_folder_mounts_and_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            folder = Path(tmp) / "shared-docs"
            folder.mkdir()
            ws.host.set_folders(ws.id, [str(folder)])
            ws = ws.host.workspace(ws.id)
            calls = []
            with patch.object(runtime, "docker_bin", return_value="docker"), \
                    patch.object(runtime, "_docker", side_effect=self._fake_docker_rc1(calls)):
                runtime.ensure_container(ws, env={})
            run_args = [c for c in calls if c[0] == "run"][0]
            joined = " ".join(str(a) for a in run_args)
            self.assertIn("/work/shared-docs", joined)
            self.assertIn("klanker-ws-mounts=", joined)
            self.assertIn("/ws", joined)

    def test_no_extra_docker_calls_without_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            calls = []

            def fake(*args, **kw):
                calls.append(args)
                # warm container already running
                if args[0] == "inspect":
                    return subprocess.CompletedProcess(args, 0, "true", "")
                return subprocess.CompletedProcess(args, 0, "ok", "")

            with patch.object(runtime, "docker_bin", return_value="docker"), \
                    patch.object(runtime, "_docker", side_effect=fake):
                runtime.ensure_container(ws, env={})
            # exactly one inspect, no label probe, no run
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "inspect")

    def test_warm_container_matching_label_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            folder = Path(tmp) / "shared-docs"
            folder.mkdir()
            ws.host.set_folders(ws.id, [str(folder)])
            ws = ws.host.workspace(ws.id)
            expected = runtime._mounts_hash(runtime.mounted_folders(ws, env={}))
            calls = []

            def fake(*args, **kw):
                calls.append(args)
                if args[0] == "inspect" and "State.Running" in args[2]:
                    return subprocess.CompletedProcess(args, 0, "true", "")
                if args[0] == "inspect":
                    return subprocess.CompletedProcess(args, 0, expected, "")
                return subprocess.CompletedProcess(args, 0, "ok", "")

            with patch.object(runtime, "docker_bin", return_value="docker"), \
                    patch.object(runtime, "_docker", side_effect=fake):
                runtime.ensure_container(ws, env={})
            self.assertFalse([c for c in calls if c[0] == "run"], "must not respawn")
            self.assertFalse([c for c in calls if c[0] == "rm"], "must not remove")

    def test_label_mismatch_recreates_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            folder = Path(tmp) / "shared-docs"
            folder.mkdir()
            ws.host.set_folders(ws.id, [str(folder)])
            ws = ws.host.workspace(ws.id)
            calls = []

            def fake(*args, **kw):
                calls.append(args)
                if args[0] == "inspect" and "State.Running" in args[2]:
                    return subprocess.CompletedProcess(args, 0, "true", "")
                if args[0] == "inspect":
                    # stale label from before the folder was attached
                    return subprocess.CompletedProcess(args, 0, "stalehash", "")
                return subprocess.CompletedProcess(args, 0, "ok", "")

            with patch.object(runtime, "docker_bin", return_value="docker"), \
                    patch.object(runtime, "_docker", side_effect=fake):
                runtime.ensure_container(ws, env={})
            kinds = [c[0] for c in calls]
            self.assertIn("rm", kinds)
            self.assertIn("run", kinds)


class TestGuestModeExecution(unittest.TestCase):
    """klanker#176: execution.guest_mode gates guest turns."""

    def test_sync_only_blocks_even_in_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ws.host.update_workspace(ws.id, execution={"guest_mode": "sync_only"})
            ws = ws.host.workspace(ws.id)
            from dataclasses import replace

            ws = replace(ws, isolation="container")
            ok, reason = runtime.guest_execution_allowed(ws, env={})
            self.assertFalse(ok)
            self.assertIn("sync_only", reason)

    def test_container_mode_allowed_in_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp, isolation="container")
            ws.host.update_workspace(ws.id, execution={"guest_mode": "container"})
            ws = ws.host.workspace(ws.id)
            from dataclasses import replace

            ws = replace(ws, isolation="container")
            ok, _ = runtime.guest_execution_allowed(ws, env={})
            self.assertTrue(ok)

    def test_local_strict_allows_with_strict_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            ws.host.update_workspace(ws.id, execution={"guest_mode": "local_strict"})
            from agents_workspace import update_workspace_config

            ws = ws.host.workspace(ws.id)
            update_workspace_config(ws, {"approval": {"mode": "strict"}})
            ws = ws.host.workspace(ws.id)
            ok, _ = runtime.guest_execution_allowed(ws, env={})
            self.assertTrue(ok)

    def test_local_strict_denied_without_strict_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            ws.host.update_workspace(ws.id, execution={"guest_mode": "local_strict"})
            ws = ws.host.workspace(ws.id)
            ok, reason = runtime.guest_execution_allowed(ws, env={})
            self.assertFalse(ok)
            self.assertIn("isolation=container", reason)

    def test_sync_only_blocked_even_with_allow_guest_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            ws.host.update_workspace(
                ws.id, execution={"guest_mode": "sync_only", "allow_guest_local": True})
            from agents_workspace import update_workspace_config

            ws = ws.host.workspace(ws.id)
            update_workspace_config(ws, {"approval": {"mode": "strict"}})
            ws = ws.host.workspace(ws.id)
            ok, _ = runtime.guest_execution_allowed(ws, env={})
            self.assertFalse(ok)
