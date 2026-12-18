"""Link/reparse-point escape guard tests."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents_workspace.linkguard import (  # noqa: E402
    escapes_through_link,
    is_link_or_reparse,
    scan_blocked,
    unlink_link_or_reparse,
)


def _make_dir_link(link: Path, target: Path) -> None:
    """Create an unprivileged directory junction on Windows, symlink elsewhere."""
    if sys.platform == "win32":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        if result.returncode == 0:
            return
        pytest.skip(f"mklink /J unavailable: rc={result.returncode}")
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def linked_tree(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "vault.txt").write_text("secret", encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    junction = root / "evil"
    _make_dir_link(junction, outside)
    return root, outside, junction


def test_plain_paths_and_missing_paths_are_not_links(tmp_path):
    plain = tmp_path / "plain.txt"
    plain.write_text("ok", encoding="utf-8")
    assert not is_link_or_reparse(plain)
    assert not is_link_or_reparse(tmp_path)
    assert not is_link_or_reparse(tmp_path / "missing")


def test_junction_or_symlink_detected_without_following(linked_tree):
    root, _outside, junction = linked_tree
    assert is_link_or_reparse(junction)
    if sys.platform == "win32":
        assert not junction.is_symlink(), (
            "Windows junctions are reparse points invisible to is_symlink()"
        )
    deep = junction / "nested" / "file.txt"
    assert escapes_through_link(deep, root)
    assert scan_blocked(deep, root)
    assert not scan_blocked(root / "honest.txt", root)


def test_escapes_through_link_checks_ancestors_not_leaf(linked_tree):
    root, _outside, junction = linked_tree
    assert not escapes_through_link(junction, root), "leaf itself is scan_blocked's job"
    assert scan_blocked(junction, root)
    nested = junction / "vault.txt"
    assert escapes_through_link(nested, root)


def test_root_link_and_outside_path_count_as_escapes(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    root_link = tmp_path / "root-link"
    _make_dir_link(root_link, target)
    assert escapes_through_link(root_link / "file.txt", root_link)
    root = tmp_path / "root"
    root.mkdir()
    assert escapes_through_link(tmp_path / "outside.txt", root)


def test_unlink_removes_link_object_never_target(linked_tree):
    _root, outside, junction = linked_tree
    assert is_link_or_reparse(junction)
    unlink_link_or_reparse(junction)
    assert not junction.exists()
    assert (outside / "vault.txt").is_file()
    assert (outside / "vault.txt").read_text(encoding="utf-8") == "secret"
