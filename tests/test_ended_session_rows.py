"""An ended session is not read as live (field test 2026-11-18, "stale rows").

`status` of a session that ended 12 days earlier listed a subagent as `RUNNING quiet 14d`, and
`scan` marked 19 sessions `possibly live` minutes after they were stopped and removed. A subagent
runs inside its session's process, and every Claude Code process keeps a file in
`~/.claude/sessions/<pid>.json` naming its session (2.1.328: background, interactive and
`claude -p` alike), so when that folder can be read and no live process holds the session, it is
not running, and neither is its subagent. With no such folder nothing changes. Synthetic data only.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from live_helpers import FAKE_UUID, assistant_text, user, write_jsonl
from test_live_session import SLUG
from test_live_status import _busy_session

from agent_postmortem import stalls
from agent_postmortem.cli import main


def _sessions(tmp_path, held: str | None = None) -> None:
    """The sessions folder, with one live process (this test's own pid) holding `held`."""
    folder = tmp_path / "sessions"
    folder.mkdir(exist_ok=True)
    if held is not None:
        (folder / f"{os.getpid()}.json").write_text(json.dumps(
            {"pid": os.getpid(), "sessionId": held, "kind": "interactive"}), encoding="utf-8")


def _status(capsys, main_path, *flags) -> str:
    assert main(["status", str(main_path), *flags]) == 0
    return capsys.readouterr().out


# --- the shared reading ----------------------------------------------------------------------


def test_a_session_no_live_process_holds_has_ended(tmp_path):
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    assert stalls.session_ended(main_path) is False  # no sessions folder: cannot tell
    _sessions(tmp_path)
    assert stalls.session_ended(main_path) is True
    _sessions(tmp_path, held=FAKE_UUID)
    assert stalls.session_ended(main_path) is False


def test_a_dead_pid_does_not_hold_a_session(tmp_path):
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "999999.json").write_text(json.dumps(
        {"pid": 2 ** 22 + 12345, "sessionId": FAKE_UUID, "kind": "bg"}), encoding="utf-8")
    assert stalls.session_ended(main_path) is True  # a crash leaves the file, not the process


def test_more_session_files_than_are_read_cannot_tell(tmp_path, monkeypatch):
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    _sessions(tmp_path)
    monkeypatch.setattr(stalls, "_SESSION_FILES_MAX", 2)
    for n in range(3):
        (tmp_path / "sessions" / f"{n + 1}.json").write_text("{}", encoding="utf-8")
    assert stalls.session_ended(main_path) is False


# --- status ----------------------------------------------------------------------------------


def test_status_says_no_return_for_a_subagent_of_an_ended_session(tmp_path, capsys):
    main_path, (running, *_rest) = _busy_session(tmp_path)
    _sessions(tmp_path)
    out = _status(capsys, main_path, "--local")
    assert "(0 running, 2 returned, 1 interrupted, 0 failed, 1 with no return)" in out, out
    assert "RUNNING" not in out
    assert f"  NO RETURN    {running}  its session is not running" in out, out
    payload = json.loads(_status(capsys, main_path, "--json", "--local"))
    (row,) = [r for r in payload["subagents"] if r["agent_id"] == running]
    assert row["state"] == "unknown" and payload["counts"]["unknown"] == 1


@pytest.mark.parametrize("held", [pytest.param(FAKE_UUID, id="its process is live"),
                                  pytest.param(None, id="no sessions folder")])
def test_status_keeps_running_when_the_session_may_be_live(tmp_path, capsys, held):
    main_path, (running, *_rest) = _busy_session(tmp_path)
    if held is not None:
        _sessions(tmp_path, held=held)
    out = _status(capsys, main_path, "--local")
    assert "(1 running, 2 returned, 1 interrupted, 0 failed)" in out, out
    assert f"  RUNNING      {running}" in out, out


# --- run and scan ----------------------------------------------------------------------------


def _recent_session(tmp_path) -> object:
    now = datetime.now(timezone.utc)
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    write_jsonl(main_path, [user(None, now - timedelta(minutes=3), "start"),
                            assistant_text(None, now - timedelta(minutes=2), "on it")])
    return main_path


def test_run_does_not_call_an_ended_session_possibly_running(tmp_path, capsys):
    main_path = _recent_session(tmp_path)
    _sessions(tmp_path)
    main(["run", str(main_path)])
    head = capsys.readouterr().out.splitlines()[0]
    assert head.startswith("SESSION s_") and "possibly running" not in head, head
    _sessions(tmp_path, held=FAKE_UUID)
    main(["run", str(main_path)])
    assert "possibly running" in capsys.readouterr().out.splitlines()[0]


def test_scan_does_not_list_an_ended_session_as_possibly_live(tmp_path, capsys):
    main_path = _recent_session(tmp_path)
    _sessions(tmp_path)
    main(["scan", "--root", str(tmp_path / "projects"), "--json"])
    (row,) = json.loads(capsys.readouterr().out)["rows"]
    assert row["possibly_live"] is False and row["age"] != "possibly live", row
    _sessions(tmp_path, held=FAKE_UUID)
    main(["scan", "--root", str(tmp_path / "projects"), "--json"])
    (row,) = json.loads(capsys.readouterr().out)["rows"]
    assert row["possibly_live"] is True, row
    assert main_path.exists()


@pytest.mark.parametrize("content", [
    pytest.param("{not json", id="malformed"),
    pytest.param("x" * 70000, id="oversized"),
])
def test_a_session_file_that_cannot_be_read_means_it_cannot_tell(tmp_path, content):
    """Review round 1: the unread file may be the very session asked about."""
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    _sessions(tmp_path)
    (tmp_path / "sessions" / "4242.json").write_text(content, encoding="utf-8")
    assert stalls.session_ended(main_path) is False


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs directory permissions")
def test_a_sessions_folder_that_cannot_be_listed_means_it_cannot_tell(tmp_path):
    """Review round 1: a folder that can be entered but not listed hides every live record."""
    main_path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    _sessions(tmp_path, held=FAKE_UUID)
    folder = tmp_path / "sessions"
    folder.chmod(0o300)  # write and search, no read: a listing fails
    try:
        assert stalls.live_session_ids(folder) is None
        assert stalls.session_ended(main_path) is False
    finally:
        folder.chmod(0o700)
