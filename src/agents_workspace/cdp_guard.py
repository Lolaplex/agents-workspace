"""Workspace-bound browser profile guard.

Hardening for ``CDPClient(user_data_dir=...)``: browser profile dirs
must stay inside the owning workspace so rogue ``browser-*`` dirs never
land outside ``<ws>/browser`` (see docs/ARCHITECTURE.md section 2).

Stdlib only (pathlib + warnings).
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path

__all__ = ["BrowserProfileEscapeError", "validate_browser_profile_dir"]


class BrowserProfileEscapeError(ValueError):
    """Raised when a browser profile dir escapes its workspace or points
    at a system browser profile."""


def _system_chrome_profile_dirs() -> tuple[Path, ...]:
    """Best-effort list of well-known system Chrome/Chromium profile roots."""
    home = Path.home()
    candidates: list[Path] = [
        home / "Library" / "Application Support" / "Google" / "Chrome",
        home / "Library" / "Application Support" / "Chromium",
        home / ".config" / "google-chrome",
        home / ".config" / "chromium",
    ]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / "Google" / "Chrome")
    resolved: list[Path] = []
    for cand in candidates:
        try:
            resolved.append(cand.expanduser().resolve(strict=False))
        except OSError:
            resolved.append(cand.expanduser())
    return tuple(resolved)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_browser_profile_dir(
    user_data_dir: Path | str,
    workspace_dir: Path | str,
    *,
    strict: bool = True,
) -> Path:
    """Validate that ``user_data_dir`` stays inside ``workspace_dir``.

    Both paths are fully resolved (symlinks included) before the check,
    so ``..`` traversal and symlink escapes cannot bypass the boundary.
    A profile dir pointing at a system Chrome/Chromium profile is also
    rejected.

    In ``strict=True`` mode violations raise :class:`BrowserProfileEscapeError`.
    In ``strict=False`` mode a :class:`UserWarning` is emitted and the
    resolved path is returned regardless.
    """
    profile = Path(user_data_dir).expanduser().resolve(strict=False)
    workspace = Path(workspace_dir).expanduser().resolve(strict=False)

    problems: list[str] = []

    if not _is_within(profile, workspace):
        problems.append(
            f"browser profile dir {profile} escapes workspace {workspace}"
        )

    for sysdir in _system_chrome_profile_dirs():
        if profile == sysdir or _is_within(profile, sysdir):
            problems.append(
                f"browser profile dir {profile} points into the system "
                f"Chrome/Chromium profile at {sysdir}"
            )
            break

    if problems:
        message = "; ".join(problems)
        if strict:
            raise BrowserProfileEscapeError(message)
        warnings.warn(message, UserWarning, stacklevel=2)

    return profile
