"""A move that fails, because a program holds a file, changes nothing."""
import os

import pytest

from agents_workspace import Host
from agents_workspace.migrate import execute_migration, plan_migration


def test_a_folder_in_use_leaves_everything_for_the_next_try(tmp_path, monkeypatch):
    root = tmp_path / ".agents"
    for name in ("memory", "traces"):
        (root / name).mkdir(parents=True)
        (root / name / "a.md").write_text(name, encoding="utf-8")
    host = Host(dir=root)
    rename = os.rename

    def busy(src, dst, *args, **kwargs):
        # What Windows says when a program has a file in the folder open.
        if os.path.basename(src) == "traces" and "workspaces" in str(dst):
            raise PermissionError(13, "in use")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", busy)
    with pytest.raises(PermissionError):
        execute_migration(plan_migration(host), host)
    assert host.has_legacy_layout(), "the next start would take the empty new folder for the data"
    for name in ("memory", "traces"):
        assert (root / name / "a.md").read_text(encoding="utf-8") == name

    monkeypatch.setattr(os, "rename", rename)
    execute_migration(plan_migration(host), host)
    assert not host.has_legacy_layout()
    for name in ("memory", "traces"):
        assert (root / "workspaces" / "default" / name / "a.md").read_text(encoding="utf-8") == name
