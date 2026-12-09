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


def _swapped_in_fifo(monkeypatch, fifo, tmp_path):
    """The regular-file pre-check sees a regular file at `fifo`; the path on disk is a FIFO, as when
    one is swapped in between the check and the open."""
    regular = tmp_path / "regular.txt"
    regular.write_text('{"a": 1}\n' * 20, encoding="utf-8")
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(fifo):
            return real_stat(regular)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fake_stat)
    return real_stat(regular)


def _call_with(fn, *args):
    box: dict = {}
    thread = threading.Thread(target=lambda: box.setdefault("v", fn(*args)), daemon=True)
    thread.start()
    thread.join(5)
    return thread, box


def test_live_session_ids_does_not_hang_on_a_fifo_swapped_in_after_the_check(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir()
    os.mkfifo(root / "123.json")
    _swapped_in_fifo(monkeypatch, root / "123.json", tmp_path)
    thread, box = _call(stalls.live_session_ids, root)
    assert not thread.is_alive(), "live_session_ids blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_live_sessions_does_not_hang_on_a_fifo_swapped_in_after_the_check(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir()
    os.mkfifo(root / "123.json")
    _swapped_in_fifo(monkeypatch, root / "123.json", tmp_path)
    thread, box = _call(stalls.live_sessions, root)
    assert not thread.is_alive(), "live_sessions blocked on a FIFO swapped in after the check"
    assert box["v"] == {}


def test_read_job_does_not_hang_on_a_fifo_swapped_in_after_the_check(tmp_path, monkeypatch):
    from agent_postmortem import workers

    job = tmp_path / "state.json"
    os.mkfifo(job)
    _swapped_in_fifo(monkeypatch, job, tmp_path)
    thread, box = _call(workers.read_job, str(job))
    assert not thread.is_alive(), "read_job blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_last_line_of_a_command_output_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    out = tmp_path / "out.txt"
    os.mkfifo(out)
    _swapped_in_fifo(monkeypatch, out, tmp_path)
    thread, box = _call_with(stalls.command_state, "t1", {"outputs": [str(out)], "ts": 1.0}, 5000.0)
    assert not thread.is_alive(), "command_state blocked on a FIFO swapped in after the check"
    assert box["v"]["waiting_on_stdin"] is False


def test_tail_lines_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    info = _swapped_in_fifo(monkeypatch, main, tmp_path)
    thread, box = _call_with(stalls._tail_lines, main, info)
    assert not thread.is_alive(), "_tail_lines blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_manager_record_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import worker_sends

    main = tmp_path / "projects" / "p" / "mainsession.jsonl"
    main.parent.mkdir(parents=True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    os.mkfifo(sessions / "123.json")
    _swapped_in_fifo(monkeypatch, sessions / "123.json", tmp_path)
    thread, box = _call_with(worker_sends.manager, main)
    assert not thread.is_alive(), "manager blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_worker_send_read_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import worker_sends

    session = "synthetic-" + "worker".replace("o", "0")
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)
    path = projects / "p" / f"{session}.jsonl"
    os.mkfifo(path)
    _swapped_in_fifo(monkeypatch, path, tmp_path)
    cursor = {"sessionId": session}
    thread, box = _call_with(worker_sends._read, projects, "short", cursor, {}, [])
    assert not thread.is_alive(), "_read blocked on a FIFO swapped in after the check"
    assert box["v"] is False


def test_transcript_tail_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import workers

    session = "synthetic-" + "worker".replace("o", "0")
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)
    path = projects / "p" / f"{session}.jsonl"
    os.mkfifo(path)
    _swapped_in_fifo(monkeypatch, path, tmp_path)
    thread, box = _call_with(workers._transcript_tail, projects, {"sessionId": session})
    assert not thread.is_alive(), "_transcript_tail blocked on a FIFO swapped in after the check"
    assert box["v"] == b""


def test_sender_collect_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import sender

    own = tmp_path / "own.jsonl"
    os.mkfifo(own)
    monkeypatch.setattr(sender, "_transcripts", lambda root, mine, low, failed=None: ([mine], 0))  # listed as regular
    thread, box = _call_with(sender.collect, tmp_path / "projects", own, 0.0, 10.0**10)
    assert not thread.is_alive(), "collect blocked on a FIFO swapped in after the check"
    assert box["v"].kills == []


def test_tail_read_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import live

    path = tmp_path / "main.jsonl"
    os.mkfifo(path)
    _swapped_in_fifo(monkeypatch, path, tmp_path)
    tail = live.Tail(path)
    thread, box = _call_with(tail.read)
    assert not thread.is_alive(), "Tail.read blocked on a FIFO swapped in after the check"
    assert box["v"] == [] and tail.failed


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_live_sessions_reports_an_unreadable_folder_as_live_session_ids_does(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    (root / "123.json").write_text("{}", encoding="utf-8")
    root.chmod(0)
    try:
        assert stalls.live_session_ids(root) is None
        assert stalls.live_sessions(root) is None
        assert stalls.live_session_kind("synthetic-session", root) is None
    finally:
        root.chmod(0o700)


def test_live_sessions_tells_a_folder_with_no_record_from_one_that_cannot_be_listed(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    assert stalls.live_sessions(root) == {}
    assert stalls.live_sessions(tmp_path / "missing") is None  # no folder: cannot be told either


def test_a_partial_record_still_names_a_live_session(tmp_path):
    # one record that cannot be read makes liveness unknown, but the listing worked
    root = tmp_path / "sessions"
    root.mkdir()
    (root / "1.json").write_text("not json", encoding="utf-8")
    (root / f"{os.getpid()}.json").write_text(
        json.dumps({"sessionId": "synthetic-session", "pid": os.getpid(), "kind": "bg"}),
        encoding="utf-8")
    assert stalls.live_session_ids(root) is None
    assert stalls.live_sessions(root) == {"synthetic-session": "bg"}


def test_hook_gate_read_range_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import hook_gate

    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    _swapped_in_fifo(monkeypatch, main, tmp_path)
    thread, box = _call_with(hook_gate._read_range, str(main), 0, 100)
    assert not thread.is_alive(), "_read_range blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_hook_gate_read_range_reads_the_range_of_a_regular_file(tmp_path):
    from agent_postmortem import hook_gate

    main = tmp_path / "main.jsonl"
    main.write_bytes(b"0123456789")
    assert hook_gate._read_range(str(main), 2, 6) == b"2345"
    assert hook_gate._read_range(str(tmp_path / "missing"), 0, 5) is None


def test_launcher_read_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import launcher

    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    info = _swapped_in_fifo(monkeypatch, main, tmp_path)
    thread, box = _call_with(launcher._launched, main, info, "a1b2c3d4")
    assert not thread.is_alive(), "_launched blocked on a FIFO swapped in after the check"
    assert box["v"] is False


def test_watcher_transcript_version_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import watcher

    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    _swapped_in_fifo(monkeypatch, main, tmp_path)
    thread, box = _call_with(watcher.transcript_version, str(main))
    assert not thread.is_alive(), "transcript_version blocked on a FIFO swapped in after the check"
    assert box["v"] is None


def test_watcher_enabled_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    from agent_postmortem import watcher

    monkeypatch.delenv("AGENT_POSTMORTEM_WAKE", raising=False)
    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    _swapped_in_fifo(monkeypatch, main, tmp_path)
    thread, box = _call_with(watcher.enabled, str(main))
    assert not thread.is_alive(), "enabled blocked on a FIFO swapped in after the check"
    assert box["v"] is False


def test_watcher_active_again_does_not_hang_on_a_swapped_in_fifo(tmp_path, monkeypatch):
    import types

    from agent_postmortem import watcher

    main = tmp_path / "main.jsonl"
    os.mkfifo(main)
    _swapped_in_fifo(monkeypatch, main, tmp_path)
    watch = types.SimpleNamespace(main_path=main, offset=0, started=0.0, _size=lambda: 100)
    thread, box = _call_with(watcher._Watch.active_again, watch)
    assert not thread.is_alive(), "active_again blocked on a FIFO swapped in after the check"
    assert box["v"] is False
    assert watch.offset == 0


def test_watcher_reads_a_regular_transcript_as_before(tmp_path):
    import types

    from agent_postmortem import watcher

    main = tmp_path / "main.jsonl"
    line = '{"type": "user", "timestamp": "2026-10-30T12:00:05.000Z", "version": "2.1.318"}\n'
    main.write_text('{"version": "2.1.10"}\n' + line, encoding="utf-8")
    assert watcher.transcript_version(str(main)) == (2, 1, 318)
    watch = types.SimpleNamespace(main_path=main, offset=len('{"version": "2.1.10"}\n'),
                                  started=0.0, _size=lambda: main.stat().st_size)
    assert watcher._Watch.active_again(watch) is True
    assert watch.offset == main.stat().st_size
