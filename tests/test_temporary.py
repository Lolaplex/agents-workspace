import json
import os
import time
from types import SimpleNamespace

import pytest

from agents_workspace import temporary as t

SID = "ses_tmpabc12345"


@pytest.fixture
def ws(tmp_path):
    return SimpleNamespace(relay_state=tmp_path / "relay", traces=tmp_path / "traces")


def _run(ws, name, session):
    run = ws.relay_state / "runs" / name
    run.mkdir(parents=True)
    (run / "meta.json").write_text(json.dumps({"session_id": session}))
    return run


def test_only_a_real_id_counts():
    assert t.is_temporary(SID)
    for other in ("ses_abc12345", "", None, "ses_tmp", "ses_tmp../../x12", SID + "/.."):
        assert not t.is_temporary(other)


def test_a_normal_chat_never_gets_a_folder_that_can_be_deleted(ws):
    with pytest.raises(ValueError):
        t.close(ws, "ses_abc12345")
    assert t.traces(ws, "ses_abc12345") == ws.traces


def test_closing_removes_all_of_it_and_nothing_else(ws, tmp_path):
    env = t.environment(ws, SID)
    copy, other = tmp_path / "copy.txt", tmp_path / "other.txt"
    copy.write_text("x")
    other.write_text("x")
    t.note_copies(ws, SID, [copy])
    mine, foreign = _run(ws, "a", SID), _run(ws, "b", "ses_other")
    assert env["AGENTS_TRACES_DIR"].startswith(str(t.folder(ws, SID)))
    assert t.close(ws, SID)
    assert not t.folder(ws, SID).exists() and not mine.exists() and not copy.exists()
    assert foreign.exists() and other.exists()
    assert not t.close(ws, SID)


def test_a_forgotten_chat_goes_and_a_used_one_stays(ws):
    old, new = SID, "ses_tmpnew12345"
    for sid in (old, new):
        t.environment(ws, sid)
    long_ago = time.time() - 90000
    for path in (t.folder(ws, old), t.folder(ws, old) / "traces"):
        os.utime(path, (long_ago, long_ago))
    assert t.sweep(ws) == [old]
    assert t.folder(ws, new).exists()
