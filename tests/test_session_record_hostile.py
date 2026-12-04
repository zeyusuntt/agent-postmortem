"""Hostile session records: a FIFO or a huge pid must not hang or crash the live-session checks."""
from __future__ import annotations

import json
import os
import threading

import pytest

from agent_postmortem import stalls

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")


def _call(fn, root):
    box: dict = {}
    thread = threading.Thread(target=lambda: box.setdefault("v", fn(root)), daemon=True)
    thread.start()
    thread.join(5)
    return thread, box


def test_live_session_ids_does_not_hang_on_a_fifo_record(tmp_path):
    os.mkfifo(tmp_path / "123.json")
    thread, box = _call(stalls.live_session_ids, tmp_path)
    assert not thread.is_alive(), "live_session_ids blocked on a FIFO"
    assert box["v"] is None


def test_live_sessions_does_not_hang_on_a_fifo_record(tmp_path):
    os.mkfifo(tmp_path / "123.json")
    thread, box = _call(stalls.live_sessions, tmp_path)
    assert not thread.is_alive(), "live_sessions blocked on a FIFO"
    assert box["v"] == {}


def _huge_pid(tmp_path):
    record = {"sessionId": "synthetic-session", "pid": 10**30}
    (tmp_path / "1.json").write_text(json.dumps(record), encoding="utf-8")


def test_live_session_ids_huge_pid_is_cannot_tell(tmp_path):
    _huge_pid(tmp_path)
    assert stalls.live_session_ids(tmp_path) is None


def test_live_sessions_skips_a_huge_pid(tmp_path):
    _huge_pid(tmp_path)
    assert stalls.live_sessions(tmp_path) == {}


def _fifo_job(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    os.mkfifo(job / "state.json")
    return job


def test_live_read_job_state_does_not_hang_on_a_fifo(tmp_path):
    from agent_postmortem import live
    thread, box = _call(live._read_job_state, _fifo_job(tmp_path))
    assert not thread.is_alive(), "_read_job_state blocked on a FIFO"
    assert box["v"] == (None, None)


def test_status_job_name_and_cwd_does_not_hang_on_a_fifo(tmp_path):
    from agent_postmortem import status
    thread, box = _call(status._job_name_and_cwd, _fifo_job(tmp_path))
    assert not thread.is_alive(), "_job_name_and_cwd blocked on a FIFO"
    assert box["v"] == (None, None)
