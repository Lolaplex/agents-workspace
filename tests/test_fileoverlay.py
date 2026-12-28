"""Generated file-overlay union semantics."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from agents_workspace.fileoverlay import (
    PROJECTION_VERSION,
    effective_entries,
    effective_file,
    effective_file_entry,
    read_projection_manifest,
)


def _write(path: Path, text: str, *, ms: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = ms / 1000.0
    os.utime(path, (stamp, stamp))
    return path


def _manifest(rows: dict[str, dict]) -> dict:
    return {"version": PROJECTION_VERSION, "files": rows}


def _live(ms: int, **extra) -> dict:
    row = {
        "ord": f"{ms:013d}.00000.nodeTest",
        "ms": ms,
        "deleted": False,
        "host": "nodeTest",
        "sha256": "0" * 64,
        "encoding": "utf-8",
        "size": 1,
        "mtime_ms": ms,
    }
    row.update(extra)
    return row


def _tombstone(ms: int) -> dict:
    return {
        "ord": f"{ms:013d}.00000.nodeTest",
        "ms": ms,
        "deleted": True,
        "host": "nodeTest",
    }


def test_projection_and_source_use_newest_whole_file(tmp_path):
    root = tmp_path / "rules"
    source = _write(root / "HARD.md", "source", ms=1000)
    _write(root / "projection" / "HARD.md", "projection", ms=2000)
    _write(
        root / "projection" / "index.json",
        json.dumps(_manifest({"HARD.md": _live(2000)})),
        ms=2000,
    )

    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "projection"
    assert effective.path.read_text(encoding="utf-8") == "projection"

    # Ties deliberately prefer the editable source over generated state; a
    # newer source write is of course visible immediately too.
    _write(source, "source-tie", ms=2000)
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"
    assert effective.path.read_text(encoding="utf-8") == "source-tie"
    _write(source, "source-new", ms=3000)
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"
    assert effective.path.read_text(encoding="utf-8") == "source-new"


def test_projected_same_ms_loser_yields_but_fresh_edit_does_not(tmp_path):
    root = tmp_path / "rules"
    source = _write(root / "HARD.md", "loser", ms=2000)
    _write(root / "projection" / "HARD.md", "winner", ms=2000)
    loser_hash = hashlib.sha256(b"loser").hexdigest()
    winner_hash = hashlib.sha256(b"winner").hexdigest()
    row = _live(
        2000,
        sha256=winner_hash,
        source_sha256=loser_hash,
        source_mtime_ms=2000,
    )
    _write(
        root / "projection" / "index.json",
        json.dumps(_manifest({"HARD.md": row})),
        ms=2000,
    )

    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "projection"
    assert effective.path.read_text(encoding="utf-8") == "winner"

    # The marker only describes bytes that already entered the HLC race. A
    # same-ms local edit whose hash has not been projected remains writable
    # local truth until the scanner/store order it.
    _write(source, "fresh-edit", ms=2000)
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"
    assert effective.path.read_text(encoding="utf-8") == "fresh-edit"


def test_the_copy_of_an_unchanged_source_leaves_it_with_this_host(tmp_path):
    """A name used again right after its deletion is stamped after the file time."""
    root = tmp_path / "schedules"
    source = _write(root / "a.json", "{}", ms=1000)
    digest = hashlib.sha256(b"{}").hexdigest()
    row = _live(2500, sha256=digest, source_sha256=digest, source_mtime_ms=1000)
    _write(root / "projection" / "a.json", "{}", ms=2500)
    index = _write(root / "projection" / "index.json", json.dumps(_manifest({"a.json": row})), ms=2500)
    assert effective_file_entry(root, "a.json").origin == "source"

    row["sha256"] = "1" * 64  # another host wrote later
    _write(index, json.dumps(_manifest({"a.json": row})), ms=2600)
    assert effective_file_entry(root, "a.json").origin == "projection"
    assert source.exists()


def test_tombstone_hides_only_older_sources(tmp_path):
    root = tmp_path / "rules"
    _write(root / "HARD.md", "stale", ms=1000)
    _write(
        root / "projection" / "index.json",
        json.dumps(_manifest({"HARD.md": _tombstone(2000)})),
        ms=2000,
    )
    assert effective_file(root, "HARD.md") is None

    # A newer real write is not resurrection: it is post-tombstone local truth.
    _write(root / "HARD.md", "new-write", ms=3000)
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"


def test_effective_entries_are_union_and_generated_tree_is_not_source(tmp_path):
    root = tmp_path / "skills"
    _write(root / "local" / "SKILL.md", "local", ms=1000)
    _write(root / "projection" / "remote" / "SKILL.md", "remote", ms=2000)
    _write(root / "projection" / "remote" / "support.bin", "bin", ms=2000)
    _write(root / "projection" / "orphan" / "SKILL.md", "orphan", ms=2000)
    _write(
        root / "projection" / "index.json",
        json.dumps(_manifest({
            "remote/SKILL.md": _live(2000),
            "remote/support.bin": _live(2000),
        })),
        ms=2000,
    )

    rows = effective_entries(root)
    assert sorted(rows) == [
        "local/SKILL.md", "remote/SKILL.md", "remote/support.bin"]
    assert rows["remote/SKILL.md"].origin == "projection"
    assert rows["local/SKILL.md"].origin == "source"


def test_invalid_manifest_rows_are_fail_closed(tmp_path):
    root = tmp_path / "rules"
    _write(root / "HARD.md", "source", ms=1000)
    rows = {
        "../evil": _live(5000),
        "projection/HARD.md": _live(5000),
        "HARD.md": _live(-1),
        # A partially valid manifest is still invalid as a whole: trusting
        # only the well-formed rows would make corruption selectively
        # authoritative instead of fail-closed.
        "good.md": _live(5000),
    }
    _write(root / "projection" / "index.json", json.dumps(_manifest(rows)), ms=1000)
    manifest = read_projection_manifest(root)
    assert manifest == {}
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"


def test_malformed_manifest_falls_back_to_sources(tmp_path):
    root = tmp_path / "rules"
    _write(root / "HARD.md", "source", ms=1000)
    _write(root / "projection" / "index.json", "{not json", ms=2000)
    effective = effective_file_entry(root, "HARD.md")
    assert effective is not None
    assert effective.origin == "source"


def _mklink_junction(link: Path, target: Path) -> None:
    """Windows directory junction without admin rights; skip elsewhere."""
    import subprocess
    import sys

    if sys.platform != "win32":
        try:
            link.symlink_to(target, target_is_directory=True)
            return
        except OSError:
            import pytest

            pytest.skip("cannot create directory link on this host")
    rc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True)
    if rc.returncode != 0:
        import pytest

        pytest.skip(f"mklink /J unavailable: {rc.stdout!r} {rc.stderr!r}")


def test_junctioned_dirs_never_enter_the_overlay_union(tmp_path):
    """klanker#312: a directory junction inside a file domain must not
    leak out-of-tree content into effective_entries — os.walk descends
    into junctions because they are reparse points, not symlinks."""
    from agents_workspace.fileoverlay import is_link_or_reparse

    root = tmp_path / "rules"
    root.mkdir()
    _write(root / "LOCAL.md", "local", ms=1000)
    outside = tmp_path / "outside"
    _write(outside / "SECRET.md", "secret-out-of-tree", ms=1000)
    link = root / "linked"
    _mklink_junction(link, outside)
    assert is_link_or_reparse(link)

    entries = effective_entries(root)
    rels = sorted(entries)
    assert "LOCAL.md" in rels
    assert not any("SECRET" in rel for rel in rels)
    assert not any(rel.startswith("linked") for rel in rels)


def test_junctioned_leaf_file_never_enters_the_overlay_union(tmp_path):
    root = tmp_path / "rules"
    root.mkdir()
    outside = tmp_path / "outside"
    target = _write(outside / "TARGET.md", "target-out-of-tree", ms=1000)
    link = root / "LINKED.md"
    try:
        link.symlink_to(target)
    except OSError:
        import pytest

        pytest.skip("file symlink unavailable on this host")
    entries = effective_entries(root)
    assert "LINKED.md" not in sorted(entries)
