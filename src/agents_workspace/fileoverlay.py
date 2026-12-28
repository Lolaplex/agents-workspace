"""Read-side union for generated file-collection projection overlays.

Klanker's ``ufile:*`` sync lane keeps source directories (``rules/``,
``skills/``, ``schedules/``, ``persona-templates/``) as the only write
surface.  Replicated datoms are materialized byte-exactly under the reserved
``<domain>/projection/`` tree plus an ``index.json`` manifest.  This module
is the small filesystem-only contract consumers share so they do not need to
know about store.db, HLC keys, or sync transport.

Resolution is deliberately conservative:

* a live projection wins when its datom time is newer than the source file's
  filesystem mtime;
* a newer or same-age source file wins immediately, even before the next
  sync projection tick folds it into store.db;
* a tombstoned projection hides an older or same-age stale source file;
* a source file written after the tombstone is a resurrection and wins.

The millisecond comparison is the file-shaped approximation of the lane's
HLC last-writer-wins order. Same-millisecond opposing live writes normally
resolve to the editable source until the next projection tick. Once klanker
has evidence that the exact source hash/mtime pair already entered that HLC
race and lost, the manifest carries that evidence and the winning projection
correctly wins the tie. Tombstones are stricter and hide same-age stale
sources so deletion cannot resurrect through clock granularity. Generated
files are never write surfaces: writers must target the source path instead.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator

PROJECTION_DIRNAME = "projection"
PROJECTION_MANIFEST = "index.json"
PROJECTION_VERSION = 1

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_link_or_reparse(path) -> bool:
    """True for symlinks/junctions/reparse points without following them.

    Windows directory junctions are reparse points, NOT symlinks:
    ``Path.is_symlink()`` returns False for them, yet ``os.walk`` descends
    into them — so a junction planted inside a file domain would leak
    out-of-tree content into the overlay union (klanker#312).  Mirrors
    klanker's linkguard; kept self-contained because agents-workspace is
    the suite's bottom layer."""
    import stat as _stat

    try:
        st = os.lstat(path)
    except OSError:
        return False
    if _stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


@dataclass(frozen=True)
class EffectiveFile:
    """One live file in the source+projection union."""

    rel: str
    path: Path
    origin: str  # "source" or "projection"
    source_path: Path | None
    projection_path: Path | None
    ord: str
    ord_ms: int


def projection_root(domain_root: Path) -> Path:
    """Reserved generated overlay root below one file-domain root."""

    return Path(domain_root) / PROJECTION_DIRNAME


def manifest_path(domain_root: Path) -> Path:
    return projection_root(domain_root) / PROJECTION_MANIFEST


def is_projection_part(name: str) -> bool:
    """Case-insensitive wire comparison for the reserved first-level directory.

    The overlay contract is portable across case-sensitive and case-insensitive
    filesystems, so every casing of ``projection`` is reserved everywhere.
    """
    return str(name).lower() == PROJECTION_DIRNAME


def valid_overlay_rel(rel: str) -> bool:
    """Portable domain-relative posix path, or False.

    The wire format is posix-shaped.  Backslashes are rejected rather than
    normalized because Windows would otherwise treat them as separators in
    a path join while POSIX treats them as ordinary characters.
    """

    raw = str(rel or "")
    if not raw or "\x00" in raw or "\\" in raw or ":" in raw:
        return False
    if raw.startswith("/") or raw.endswith("/"):
        return False
    win = PureWindowsPath(raw)
    if win.drive or win.is_absolute():
        return False
    posix = PurePosixPath(raw)
    if not posix.parts or not posix.name or ".." in posix.parts:
        return False
    # The first-level generated tree is reserved in every domain. Nested
    # directories may still use the word ``projection`` (for example inside
    # a skill bundle) because only the root position is special.
    return not is_projection_part(posix.parts[0])


def _join_overlay(root: Path, rel: str) -> Path | None:
    if not valid_overlay_rel(rel):
        return None
    return projection_root(root).joinpath(*PurePosixPath(rel).parts)


def read_projection_manifest(domain_root: Path) -> dict[str, dict[str, Any]]:
    """Validated ``rel -> manifest row`` map; malformed/missing means empty.

    Consumers deliberately degrade to local source files when the generated
    manifest is absent or corrupt.  Klanker rewrites the manifest atomically
    on the next render; a parse failure here must not make prompt assembly or
    schedule enumeration fail closed.
    """

    path = manifest_path(domain_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or data.get("version") != PROJECTION_VERSION:
        return {}
    files = data.get("files")
    if not isinstance(files, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for rel, row in files.items():
        # One malformed row invalidates the whole generated manifest. Trusting
        # the valid remainder would let a partial/corrupt write selectively
        # resurrect or hide files; falling back to sources is the conservative
        # read behavior until klanker's next atomic render.
        if not valid_overlay_rel(str(rel)) or not isinstance(row, dict):
            return {}
        if not isinstance(row.get("ord"), str) or not row.get("ord") \
                or type(row.get("ms")) is not int or row.get("ms") < 0 \
                or type(row.get("deleted")) is not bool \
                or not isinstance(row.get("host"), str):
            return {}
        clean = dict(row)
        source_sha256 = clean.get("source_sha256")
        source_mtime_ms = clean.get("source_mtime_ms")
        if (source_sha256 is None) != (source_mtime_ms is None):
            return {}
        if source_sha256 is not None and (
                not isinstance(source_sha256, str)
                or len(source_sha256) != 64
                or any(c not in "0123456789abcdef" for c in source_sha256)
                or type(source_mtime_ms) is not int
                or source_mtime_ms < 0):
            return {}
        if not clean["deleted"]:
            sha256 = clean.get("sha256")
            if type(clean.get("size")) is not int or clean.get("size") < 0 \
                    or type(clean.get("mtime_ms")) is not int \
                    or clean.get("mtime_ms") < 0 \
                    or clean.get("encoding") not in ("utf-8", "base64") \
                    or not isinstance(sha256, str) or len(sha256) != 64 \
                    or any(c not in "0123456789abcdef" for c in sha256):
                return {}
        out[str(rel)] = clean
    return out


def _iter_source_files(root: Path) -> Iterator[tuple[str, Path]]:
    """Source files below ``root``, excluding only the reserved overlay root."""

    root = Path(root)
    if not root.is_dir() or is_link_or_reparse(root):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        try:
            rel_dir = base.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel_dir == ".":
            rel_dir = ""
        kept = []
        for name in dirnames:
            # Only the first-level ``projection`` directory is reserved.  A
            # nested skill or rules folder may legitimately use that name.
            if not rel_dir and is_projection_part(name):
                continue
            # os.walk descends into Windows junctions (reparse points,
            # not symlinks): prune them or out-of-tree content enters the
            # overlay union read surface (klanker#312).
            if is_link_or_reparse(base / name):
                continue
            kept.append(name)
        dirnames[:] = kept
        for filename in filenames:
            path = base / filename
            if is_link_or_reparse(path):
                continue
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            if valid_overlay_rel(rel):
                yield rel, path


def _mtime_ms(path: Path) -> int:
    try:
        return int(path.stat().st_mtime_ns // 1_000_000)
    except OSError:
        return 0


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _source_is_projected_loser(row: dict[str, Any], source: Path, source_ms: int) -> bool:
    """True when this exact source version already entered the HLC race.

    Klanker stamps the manifest with the last locally projected source
    hash/mtime pair.  On a same-millisecond tie that evidence distinguishes
    an already-projected losing write (the projection must win by the store's
    counter/node HLC tie-break) from a brand-new local edit that merely has
    not reached the next projection tick yet (the editable source wins).
    """

    state_hash = row.get("source_sha256")
    state_ms = row.get("source_mtime_ms")
    if not isinstance(state_hash, str) or type(state_ms) is not int:
        return False
    if source_ms > state_ms:
        return False
    source_hash = _sha256_file(source)
    if not state_hash or source_hash != state_hash:
        return False
    # If the winning projection is byte-identical to the source, either side
    # of the tie reads the same file. Prefer the editable source in that case;
    # the HLC tie-break only needs to force a choice when bytes diverge.
    return row.get("sha256") != source_hash


def _is_own_copy(row: dict[str, Any], source: Path, source_ms: int) -> bool:
    """True when the projection is the unchanged copy of this very source.

    Its clock can be ahead of the file time: a name that is used again right
    after its deletion is stamped after the tombstone. The file is still the
    one of this host, so it stays editable and removable here.
    """

    copied = row.get("source_sha256")
    return (
        bool(copied)
        and copied == row.get("sha256")
        and row.get("source_mtime_ms") == source_ms
        and _sha256_file(source) == copied
    )


def effective_entries(domain_root: Path) -> dict[str, EffectiveFile]:
    """Live source+projection union below one file-domain root.

    The caller decides which relative shapes are meaningful for its domain
    (for example ``*/SKILL.md`` or direct ``*.json`` schedule manifests).
    Returned entries are always live files; tombstoned or absent files are
    omitted.  ``origin`` tells mutation surfaces whether the visible file is
    a real source write surface or a generated replica.
    """

    root = Path(domain_root)
    manifest = read_projection_manifest(root)
    sources: dict[str, Path] = {}
    for rel, path in _iter_source_files(root):
        if path.is_file():
            sources[rel] = path

    out: dict[str, EffectiveFile] = {}
    for rel in sorted(set(sources) | set(manifest)):
        source = sources.get(rel)
        source_ms = _mtime_ms(source) if source is not None else 0
        row = manifest.get(rel)
        projection = _join_overlay(root, rel) if row is not None else None
        ord_key = str((row or {}).get("ord") or "")
        ord_ms = int((row or {}).get("ms") or 0)

        if row is not None:
            if row.get("deleted"):
                if source is None or ord_ms >= source_ms:
                    continue
            elif (
                projection is not None
                and projection.is_file()
                and (
                    source is None
                    or (ord_ms > source_ms and not _is_own_copy(row, source, source_ms))
                    or (
                        ord_ms == source_ms
                        and _source_is_projected_loser(row, source, source_ms)
                    )
                )
            ):
                out[rel] = EffectiveFile(
                    rel=rel,
                    path=projection,
                    origin="projection",
                    source_path=source,
                    projection_path=projection,
                    ord=ord_key,
                    ord_ms=ord_ms,
                )
                continue
        if source is not None:
            out[rel] = EffectiveFile(
                rel=rel,
                path=source,
                origin="source",
                source_path=source,
                projection_path=projection,
                ord=ord_key,
                ord_ms=ord_ms,
            )
    return out


def effective_file_entry(domain_root: Path, rel: str) -> EffectiveFile | None:
    """One live union entry, or None when tombstoned/absent."""

    if not valid_overlay_rel(rel):
        return None
    return effective_entries(domain_root).get(rel)


def effective_file(domain_root: Path, rel: str) -> Path | None:
    """Path of the live union winner for ``rel``, or None."""

    entry = effective_file_entry(domain_root, rel)
    return entry.path if entry is not None else None
