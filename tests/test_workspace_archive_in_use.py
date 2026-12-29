"""An archive of a folder that is in use changes nothing."""

import os

import pytest

from agents_workspace import Host


def test_a_folder_in_use_is_neither_copied_nor_half_deleted(tmp_path, monkeypatch):
    host = Host(dir=tmp_path / "host")
    host.set_home_workspace(host.create("").id)
    ws = host.create("")
    (ws.dir / "memory").mkdir(exist_ok=True)
    (ws.dir / "memory" / "note.md").write_text("keep me", encoding="utf-8")
    before = sorted(p.relative_to(ws.dir) for p in ws.dir.rglob("*"))

    def in_use(*_args, **_kwargs):
        raise PermissionError(13, "The process cannot access the file")

    with monkeypatch.context() as patched:
        patched.setattr(os, "rename", in_use)
        with pytest.raises(PermissionError):
            host.delete(ws.id)
    assert sorted(p.relative_to(ws.dir) for p in ws.dir.rglob("*")) == before
    assert host.list_archived_workspaces() == []

    host.delete(ws.id)
    archived = host.list_archived_workspaces()[0]["archive_id"]
    with monkeypatch.context() as patched:
        patched.setattr(os, "rename", in_use)
        with pytest.raises(PermissionError):
            host.restore_workspace(archived)
    assert not ws.dir.exists()
    assert host.restore_workspace(archived).id == ws.id
