"""Runtime boundary for workspaces: local subprocess or per-ws container.

A workspace carries an ``isolation`` field in ``workspace.json``:
``local`` (default) spawns a plain subprocess — cwd-jail semantics only.
``container`` runs turns inside a per-workspace container that sees only the
workspace dir mounted at ``/ws``; other workspaces do not exist inside.

The container is a dumb compute shell (``sleep infinity`` keep-alive, turns via
``docker exec``), never a server. The relay stays the only entry point.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Mapping

from .workspace import INFRA_SECRET_KEYS, Workspace, read_workspace_config

LABEL = "klanker-ws"
ENV_ISOLATION = "AGENTS_WS_ISOLATION"
ENV_IMAGE = "AGENTS_WS_IMAGE"
ENV_TTL = "AGENTS_WS_IDLE_TTL"
ENV_HOST_MAP = "AGENTS_WS_HOST_DIR"
DEFAULT_IMAGE = "klanker:latest"
CONTAINER_WS = "/ws"

# ws.id -> monotonic timestamp of last spawned turn (warm-pool bookkeeping).
_LAST_USE: dict[str, float] = {}

# Explicit allowlist of safe ``AGENTS_*`` env keys allowed into containers.
# Excludes tokens/secrets (AGENTS_SYNC_TOKEN, AGENTS_SYNC_SERVER_SECRET,
# AGENTS_APPROVAL_TOKEN, AGENTS_ACP_API_KEY, AGENTS_TERMINAL_NOTIFY_SECRET).
_SAFE_AGENTS_ENV = frozenset({
    "AGENTS_HOST_DIR",
    "AGENTS_WORKSPACE",
    "AGENTS_WORKDIR",
    "AGENTS_WORKSPACE_DIR",
    "AGENTS_USERS_FILE",
    "AGENTS_IDENTITY_PATH",
    "AGENTS_DELEGATE_DEPTH",
    "AGENTS_DELEGATE_MAX_DEPTH",
    "AGENTS_PERSONA",
    "AGENTS_KEYS_DIR",
    "AGENTS_MEMORY_DIR",
    "AGENTS_MEMORY_PATH",
    "AGENTS_RELAY_DIR",
    "AGENTS_RELAY_STATE",
    "AGENTS_RULES_DIR",
    "AGENTS_SKILLS_DIR",
    "AGENTS_SKILLS_EXTRA",
    "AGENTS_MODULES_DIR",
    "AGENTS_SCHEDULES_DIR",
    "AGENTS_TRACES_DIR",
    "AGENTS_ROUTINE_RUNS_DIR",
    "AGENTS_PERSONAS_DIR",
    "AGENTS_UI_DIR",
    "AGENTS_PLUGINS_DIR",
    "AGENTS_BLOBS_DIR",
    "AGENTS_CONTENT_DIR",
    "AGENTS_BROWSER_HOME",
    "AGENTS_BROWSER_PROFILE",
    "AGENTS_BROWSER_PROFILE_NAME",
    "AGENTS_BROWSER_SESSION",
    "AGENTS_KNOWN_DIDS_FILE",
    "AGENTS_KNOWN_DIDS",
    "AGENTS_MCP_CONFIG_FILE",
    "AGENTS_MCP_CONFIG",
    "AGENTS_MCP_CACHE_FILE",
    "AGENTS_MCP_CACHE",
    "AGENTS_SYNC_CONFIG_FILE",
    "AGENTS_SYNC_CONFIG",
    "AGENTS_STORE_DB",
    "AGENTS_WORKDIR_ALLOW",
    "AGENTS_WORKSPACE_ALLOW",
    "AGENTS_WORKDIR_LOCK",
    "AGENTS_WORKSPACE_LOCK",
    "AGENTS_PROVIDER",
    "AGENTS_MODEL",
    "AGENTS_SECRETS_ORDER",
    "AGENTS_NO_COLOR",
    "AGENTS_LOG_LEVEL",
})

# Host env prefixes forwarded into ws containers: LLM keys, git/GitHub auth,
# proxies, locale. Values travel via the docker client env (``-e KEY``),
# never as ``-e KEY=VAL`` on the exec cmdline. ``RELAY_*`` and wildcard
# ``AGENTS_*`` are intentionally excluded.
ENV_PASSTHROUGH_PREFIXES = (
    "KLANKER_",
    "LLM_",
    "OPENAI_",
    "OPENROUTER_",
    "ANTHROPIC_",
    "LMSTUDIO_",
    "DEEPSEEK_",
    "GEMINI_",
    "GROQ_",
    "MISTRAL_",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GIT_",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "TZ",
    "LANG",
)


def _passthrough_keys(
    host_env: Mapping[str, str], *, allow_host_git: bool = True
) -> list[str]:
    blocked = INFRA_SECRET_KEYS | {
        "AGENTS_SYNC_TOKEN",
        "AGENTS_ACP_API_KEY",
        "AGENTS_APPROVAL_TOKEN",
        "GIT_ASKPASS",
    }
    out: list[str] = []
    for k in host_env:
        if k in blocked or k.startswith("RELAY_"):
            continue
        if not allow_host_git and (
            k in ("GH_TOKEN", "GITHUB_TOKEN") or k.startswith("GIT_")
        ):
            continue
        if k in _SAFE_AGENTS_ENV or any(k.startswith(p) for p in ENV_PASSTHROUGH_PREFIXES):
            out.append(k)
    return out


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return env if env is not None else os.environ


def isolation_of(ws: Workspace, env: Mapping[str, str] | None = None) -> str:
    """Effective isolation: manifest > AGENTS_WS_ISOLATION > local.

    Shared workspaces without an explicit isolation may be defaulted to
    ``container`` via ``AGENTS_WS_DEFAULT_SHARED_ISOLATION=container``."""
    mode = (ws.isolation or _env(env).get(ENV_ISOLATION, "")).strip().lower()
    if mode == "container":
        return "container"
    if (
        not mode
        and ws.sync_policy == "shared"
        and _env(env).get("AGENTS_WS_DEFAULT_SHARED_ISOLATION", "").strip().lower()
        == "container"
    ):
        return "container"
    return "local"


def is_sandboxed(ws: Workspace, env: Mapping[str, str] | None = None) -> bool:
    """True when the workspace executes inside a container boundary."""
    return isolation_of(ws, env) == "container"


def guest_execution_allowed(
    ws: Workspace, env: Mapping[str, str] | None = None
) -> tuple[bool, str]:
    """Whether a guest/member turn may execute in this workspace.

    ``execution.guest_mode=sync_only`` hard-disables guest execution even
    inside a container sandbox (klanker#176). Otherwise allowed inside a
    container sandbox, or when the owner explicitly opted in via
    ``execution.allow_guest_local`` / ``guest_mode=local_strict`` together
    with ``approval.mode=strict`` in the workspace config."""
    execution = ws.execution or {}
    if str(execution.get("guest_mode") or "") == "sync_only":
        return (
            False,
            "guest execution is disabled (guest_mode=sync_only - guests "
            "sync data and run turns on their own host)",
        )
    if is_sandboxed(ws, env):
        return True, ""
    if (
        execution.get("allow_guest_local") is True
        or str(execution.get("guest_mode") or "") == "local_strict"
    ):
        try:
            cfg = read_workspace_config(ws)
        except Exception:
            cfg = {}
        approval = cfg.get("approval")
        if isinstance(approval, Mapping) and approval.get("mode") == "strict":
            return True, ""
    return (
        False,
        "guest execution requires isolation=container (or explicit "
        "execution.allow_guest_local with approval.mode=strict)",
    )


def docker_bin() -> str | None:
    """docker CLI path or the socket-proxy'd shim name; None when absent."""
    return shutil.which("docker")


# (docker_bin_path, DOCKER_HOST) -> (monotonic ts, ready) cache so frequent
# /v1/host reads do not spawn a docker child process per request.
_READY_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_READY_LOCK = threading.Lock()


def clear_docker_ready_cache() -> None:
    """Drop all cached docker_ready probes (tests / config changes)."""
    with _READY_LOCK:
        _READY_CACHE.clear()


def docker_ready(timeout: float = 2.0, *, cache_ttl: float = 10.0) -> bool:
    """True when the docker daemon answers ``docker info``.

    Returns ``False`` immediately when no docker binary is present.
    The probe result is cached thread-safely for ``cache_ttl`` seconds,
    keyed on the resolved binary plus ``DOCKER_HOST`` so a daemon swap
    is not masked by a stale cache entry. ``cache_ttl <= 0`` bypasses
    the cache."""
    binary = docker_bin()
    if binary is None:
        return False
    key = (binary, os.environ.get("DOCKER_HOST", ""))
    now = time.monotonic()
    if cache_ttl > 0:
        with _READY_LOCK:
            hit = _READY_CACHE.get(key)
            if hit is not None and now - hit[0] < cache_ttl:
                return hit[1]
    ready = False
    try:
        out = _docker("info", "--format", "{{.ServerVersion}}", timeout=timeout)
        ready = out.returncode == 0
    except Exception:
        ready = False
    if cache_ttl > 0:
        with _READY_LOCK:
            _READY_CACHE[key] = (time.monotonic(), ready)
    return ready


def default_shared_isolation(env: Mapping[str, str] | None = None) -> str:
    """``container`` when AGENTS_WS_DEFAULT_SHARED_ISOLATION=container, else local."""
    if (
        _env(env).get("AGENTS_WS_DEFAULT_SHARED_ISOLATION", "").strip().lower()
        == "container"
    ):
        return "container"
    return "local"


def image_for(ws: Workspace, env: Mapping[str, str] | None = None) -> str:
    """Explicit ws/env image wins; inside docker, default to the relay's
    own image so ws containers run the same suite without a named tag."""
    explicit = ws.image or _env(env).get(ENV_IMAGE, "").strip()
    if explicit:
        return explicit
    own = _own_image()
    return own or DEFAULT_IMAGE


def _own_image() -> str:
    """Config.Image of the container this process runs in (hostname=id)."""
    if docker_bin() is None:
        return ""
    try:
        out = _docker(
            "inspect", "-f", "{{.Config.Image}}", os.environ.get("HOSTNAME", "")
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return ""


def _container_name(ws: Workspace) -> str:
    return f"{LABEL}-{ws.id}"


MOUNTS_LABEL = "klanker-ws-mounts"


def _folder_slug(path: str, used: set[str]) -> str:
    """Deterministic safe container-side name for one mounted folder."""
    base = os.path.basename(os.path.normpath(path)) or "folder"
    slug = re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-")[:40].strip("-")
    slug = slug or "folder"
    cand = slug
    n = 2
    while cand in used:
        cand = f"{slug}-{n}"
        n += 1
    used.add(cand)
    return cand


def mounted_folders(
    ws: Workspace, env: Mapping[str, str] | None = None
) -> list[tuple[str, str]]:
    """Host-local attached folders mapped into the container (klanker#175).

    Returns ``(host_path, /work/<slug>)`` pairs. Only folders that exist
    on disk and sit OUTSIDE ``ws.dir`` mount — everything inside the
    workspace already travels with the ``/ws`` mount, so a workspace with
    no attached folders yields exactly the pre-folders container shape.
    The configured workdir joins when it is a real external directory."""
    del env  # resolution is purely workspace/host-local
    try:
        ws_root = os.path.normpath(str(ws.dir))
    except Exception:
        return []

    def _usable(raw) -> str:
        try:
            norm = os.path.normpath(os.path.abspath(os.path.expanduser(str(raw))))
        except Exception:
            return ""
        if not norm or "\x00" in norm:
            return ""
        # filesystem roots never mount
        if os.path.normpath(norm) in ("/", "\\", os.sep):
            return ""
        if re.match(r"^[A-Za-z]:[/\\]?$", norm):
            return ""
        if norm == ws_root or norm.startswith(ws_root + os.sep):
            return ""
        if not os.path.isdir(norm):
            return ""
        return norm

    candidates: list[str] = []
    host = getattr(ws, "host", None)
    if host is not None:
        try:
            for folder in host.get_folders(ws.id):
                candidates.append(folder)
        except Exception:
            pass
    try:
        from .workspace import workspace_config

        cfg_workdir = str(workspace_config(ws).get("workdir") or "").strip()
    except Exception:
        cfg_workdir = ""
    for extra in (cfg_workdir, str(getattr(ws, "workdir", "") or "")):
        if extra:
            candidates.append(extra)

    out: list[tuple[str, str]] = []
    used: set[str] = set()
    seen: set[str] = set()
    for raw in candidates:
        host_path = _usable(raw)
        if not host_path or host_path in seen:
            continue
        seen.add(host_path)
        out.append((host_path, f"/work/{_folder_slug(host_path, used)}"))
    return out


def _mounts_hash(mounts: list[tuple[str, str]]) -> str:
    """Stable fingerprint of the mount set for the recreate label."""
    blob = "|".join(sorted(f"{h}:{c}" for h, c in mounts))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _docker(*args: str, timeout: float = 15.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [docker_bin() or "docker", *args],
        capture_output=True,
        encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def ensure_container(
    ws: Workspace,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return the running warm container name for ``ws``.

    Mounts only ``ws.dir`` at ``/ws`` — the workspace boundary is honest:
    inside the container no other workspace data exists. Loud failure when
    docker is unavailable (no silent local fallback)."""
    if docker_bin() is None:
        raise RuntimeError(
            f"workspace {ws.id!r} requires isolation=container but no "
            "docker binary is available"
        )
    name = _container_name(ws)
    mounts = mounted_folders(ws, env)
    probe = _docker("inspect", "-f", "{{.State.Running}}", name)
    if probe.returncode == 0 and mounts:
        # Attached-folder changes cannot retro-fit a warm container —
        # compare the mount fingerprint label and recreate on mismatch so
        # newly added/removed folders take effect immediately (klanker#175).
        # The extra inspect runs only when folders are actually attached.
        lbl = _docker(
            "inspect", "-f", '{{index .Config.Labels "' + MOUNTS_LABEL + '"}}', name
        )
        current = lbl.stdout.strip() if lbl.returncode == 0 else ""
        if current != _mounts_hash(mounts):
            _docker("rm", "-f", name)
            probe = subprocess.CompletedProcess(probe.args, 1, "", "")
    if probe.returncode == 0:
        if probe.stdout.strip() == "true":
            return name
        started = _docker("start", name)
        if started.returncode == 0:
            return name
        _docker("rm", "-f", name)
    workdir = ws.workdir if ws.workdir.is_dir() else ws.dir
    execution = ws.execution or {}
    pids = execution.get("container_pids_limit") or "256"
    memory = execution.get("container_memory") or "512m"
    cpus = execution.get("container_cpus") or "1"
    net = str(
        execution.get("container_net")
        or _env(env).get("AGENTS_WS_CONTAINER_NET", "")
    ).strip().lower()
    net_none = net == "none" or (
        ws.sync_policy == "shared" and net != "bridge"
    )
    argv = [
        "run", "-d",
        "--name", name,
        "--label", f"{LABEL}={ws.id}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={pids}",
        f"--memory={memory}",
        f"--cpus={cpus}",
    ]
    if net_none:
        argv.append("--network=none")
    if mounts:
        argv += ["--label", f"{MOUNTS_LABEL}={_mounts_hash(mounts)}"]
    argv += [
        "-v", f"{_host_mount(ws, env)}:{CONTAINER_WS}",
    ]
    for host_path, container_path in mounts:
        argv += ["-v", f"{_posix(host_path)}:{container_path}"]
    argv += [
        "-w", _to_container_path(ws, _posix(workdir)),
        image_for(ws, env),
        "sleep", "infinity",
    ]
    run = _docker(*argv)
    if run.returncode != 0:
        raise RuntimeError(
            f"container spawn failed for workspace {ws.id!r}: "
            f"{run.stderr.strip() or run.stdout.strip()}"
        )
    return name


def _posix(path) -> str:
    return str(path).replace("\\", "/")


def _host_mount(ws: Workspace, env: Mapping[str, str] | None) -> str:
    """Host-side path for the ws mount.

    Inside a container the ws dir lives under a docker volume path that
    differs from the daemon's view. ``AGENTS_WS_HOST_DIR`` names the
    host-side equivalent of ``AGENTS_HOST_DIR`` so
    ``<host_dir>/workspaces/<id>`` resolves to a real host path for
    ``docker run -v``. Without it the container path is used as-is
    (correct when relay and daemon share the fs view)."""
    root = _posix(ws.dir)
    host_map = _env(env).get(ENV_HOST_MAP, "").strip()
    host_dir = _env(env).get("AGENTS_HOST_DIR", "").strip()
    if host_map and host_dir and root.startswith(_posix(host_dir)):
        return host_map.rstrip("/") + root[len(_posix(host_dir)):]
    return root


def _docker_env_flags(env: Mapping[str, str]) -> list[str]:
    """``-e KEY`` per var — docker takes the value from the client env,
    keeping secrets out of host process listings."""
    flags: list[str] = []
    for key in env:
        flags += ["-e", key]
    return flags


def _merge_spawn_env(
    env: Mapping[str, str] | None, merge: bool | None = None
) -> dict[str, str]:
    """Child env for spawn/run.

    ``env=None`` inherits the host env minus INFRA secrets. ``merge=True``
    overlays ``env`` on the same stripped host env (for partial overrides);
    ``merge=False`` uses ``env`` verbatim (for complete envs such as
    ``ws.env()``). ``merge=None`` keeps the one-release heuristic: an env
    already carrying PATH is treated as complete.
    """
    if env is None:
        return {
            k: v for k, v in os.environ.items()
            if k not in INFRA_SECRET_KEYS and k != "AGENTS_SYNC_TOKEN"
        }
    if merge is None:
        merge = "PATH" not in env and "Path" not in env
    if not merge:
        return dict(env)
    merged = {
        k: v for k, v in os.environ.items()
        if k not in INFRA_SECRET_KEYS and k != "AGENTS_SYNC_TOKEN"
    }
    merged.update(env)
    return merged


def _allow_host_git(ws: Workspace) -> bool:
    return ws.sync_policy != "shared" or bool(ws.execution.get("allow_host_git"))


def spawn(
    ws: Workspace,
    argv: list[str],
    env: Mapping[str, str] | None = None,
    *,
    pipes: bool = False,
    merge: bool | None = None,
) -> subprocess.Popen:
    """Spawn ``argv`` under the workspace boundary.

    ``local``: plain subprocess with the merged env (status quo).
    ``container``: ``docker exec -i`` into the ws warm container, env
    passthrough via ``-e`` flags (secrets never hit ws files).
    ``pipes=True`` wires stdout/stderr through PIPE for stream readers.
    ``merge``: ``True`` overlays ``env`` on the stripped host env, ``False``
    uses it verbatim; ``None`` keeps the PATH-sniff heuristic (one release)."""
    child_env = _merge_spawn_env(env, merge)
    kw = (
        {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
         "encoding": "utf-8", "errors": "replace", "bufsize": 1}
        if pipes
        else {}
    )
    if isolation_of(ws, env) != "container":
        return subprocess.Popen(argv, env=child_env, **kw)
    name = ensure_container(ws, env=env)
    keys = _passthrough_keys(child_env, allow_host_git=_allow_host_git(ws))
    cmd = [docker_bin() or "docker", "exec", "-i"]
    cmd += _docker_env_flags({k: "" for k in keys})
    cmd += [name, *argv]
    _LAST_USE[ws.id] = time.monotonic()
    if os.name != "nt":
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, env=child_env, **kw)


def sweep(env: Mapping[str, str] | None = None) -> list[str]:
    """Remove stale ``klanker-ws`` containers (crash orphans). Returns ids."""
    if docker_bin() is None:
        return []
    out = _docker("ps", "-aq", "--filter", f"label={LABEL}")
    ids = [line for line in out.stdout.split() if line]
    if ids:
        _docker("rm", "-f", *ids)
    return ids


def reap_idle(env: Mapping[str, str] | None = None) -> list[str]:
    """Stop warm containers idle past AGENTS_WS_IDLE_TTL seconds (default 900)."""
    ttl = float(_env(env).get(ENV_TTL, "900") or 900)
    now = time.monotonic()
    stopped: list[str] = []
    for ws_id, last in list(_LAST_USE.items()):
        if now - last < ttl:
            continue
        _docker("stop", f"{LABEL}-{ws_id}")
        stopped.append(ws_id)
        del _LAST_USE[ws_id]
    return stopped


def run(
    ws: Workspace,
    argv: list[str],
    env: Mapping[str, str] | None = None,
    *,
    capture: bool = True,
    timeout: int = 0,
    merge: bool | None = None,
) -> subprocess.CompletedProcess:
    """Blocking variant of spawn(): run argv under the ws boundary."""
    child_env = _merge_spawn_env(env, merge)
    if isolation_of(ws, env) != "container":
        return subprocess.run(
            argv, capture_output=capture, encoding="utf-8", errors="replace",
            env=child_env, timeout=timeout or None,
        )
    name = ensure_container(ws, env=env)
    keys = _passthrough_keys(child_env, allow_host_git=_allow_host_git(ws))
    cmd = [docker_bin() or "docker", "exec", "-i"]
    cmd += _docker_env_flags({k: "" for k in keys})
    cmd += [name, *argv]
    _LAST_USE[ws.id] = time.monotonic()
    return subprocess.run(
        cmd, capture_output=capture, encoding="utf-8", errors="replace",
        env=child_env, timeout=timeout or None,
    )


def _to_container_path(ws: Workspace, value: str) -> str:
    """Map a host path under ``ws.dir`` to the container mount ``/ws``."""
    raw = _posix(value or "")
    root = _posix(ws.dir).rstrip("/")
    if raw == root:
        return CONTAINER_WS
    if raw.startswith(root + "/"):
        return CONTAINER_WS + raw[len(root):]
    return raw


def to_container_env(
    ws: Workspace, env: Mapping[str, str] | None
) -> dict[str, str]:
    """ws.env() values rewritten for the container view (host ws.dir -> /ws)."""
    return {k: _to_container_path(ws, v) for k, v in (env or {}).items()}


def to_container_argv(ws: Workspace, argv: list[str]) -> list[str]:
    return [_to_container_path(ws, a) for a in argv]


def describe(ws: Workspace, env: Mapping[str, str] | None = None) -> str:
    mode = isolation_of(ws, env)
    if mode != "container":
        return "local"
    return f"container:{image_for(ws, env)}"
