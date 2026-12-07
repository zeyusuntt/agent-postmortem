"""scan and a live session's silent background command (field report 2026-11-10 "silent
background ssh command caught by the hook; scan called the same session CLEAN";
docs/DESIGN.md 4.7, LIVE NOW).

The field shape: a session still in use launched `ssh <host> '... timeout 300 ... | tail -2'` in
the background. The remote side had a deadline, the ssh had none, and it wrote nothing for 2
hours. The per-call hook told the session `COMMAND <task> ... has written nothing for 2h`, and in
the same turn `scan` listed that session under LIVE NOW as `possibly live  CLEAN`, with nothing
about the command. STALLED does not apply: the session was not idle, and an interactive one never
is STALLED.

Synthetic data only: the repository's fake session id and paths under tmp_path.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

from live_helpers import user
from test_stalls import LAUNCH, STDIN_LINE, Session, _scan

from agent_postmortem import live

FIELD = "ssh build-host 'cd work && timeout 300 make test 2>&1 | tail -2'"
NOW = LAUNCH + timedelta(hours=2)


def _live_session(tmp_path, command: str = FIELD, *, wrote_at=None) -> Session:
    """A session in use now (its last entry a minute ago) with one background command, whose
    task output last changed at `wrote_at` (its launch when None)."""
    s = Session(tmp_path).launch(command)
    if wrote_at is not None:
        import os
        os.utime(s.task_output, (wrote_at.timestamp(),) * 2)
    s.entries.append(s._here(user(None, NOW - timedelta(minutes=1), "go on")))
    s.write()
    return s


def test_live_now_says_the_field_command_is_silent(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    public = live.session_public_id(s.main)
    assert "LIVE NOW (1 of 1 runs)" in out
    assert (f"  {public}  possibly live  CLEAN; 1 background command silent 2h  "
            f"agent-postmortem status {public}") in out
    assert "NEEDS ATTENTION (0 of 1 runs)" in out  # told, not raised: it may be on purpose


def test_live_now_says_a_command_waits_on_stdin(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path, "codex exec review > review.md 2> review.log")
    s.file("review.md", "")
    s.file("review.log", STDIN_LINE)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "possibly live  CLEAN; 1 background command silent 2h, waiting on stdin  " in out


def test_live_now_is_unchanged_for_a_command_that_still_writes(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path, wrote_at=NOW - timedelta(minutes=1))
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    public = live.session_public_id(s.main)
    assert f"  {public}  possibly live  CLEAN  agent-postmortem run {public}" in out
    assert "silent" not in out


def test_live_now_is_unchanged_for_a_command_under_a_timeout(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path, "timeout 9000 make test > build.log 2>&1")
    s.file("build.log", "")
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "silent" not in out


def test_scan_json_lists_the_silent_command(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW, "--json")
    public = live.session_public_id(s.main)
    assert json.loads(out)["silent_commands"] == [
        {"session": public, "commands": 1, "waiting_on_stdin": 0, "silent_seconds": 7200,
         "next_command": f"agent-postmortem status {public}"}]


def test_scan_json_keeps_its_shape_with_no_silent_command(tmp_path, monkeypatch, capsys):
    _live_session(tmp_path, wrote_at=NOW - timedelta(minutes=1))
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW, "--json")
    assert "silent_commands" not in json.loads(out)


def test_a_session_no_longer_live_is_not_read(tmp_path, monkeypatch, capsys):
    """Past LIVE NOW's 10 minutes the session is the person's or STALLED's (a background one),
    and scan reads no transcript for it."""
    _live_session(tmp_path)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW + timedelta(minutes=30))
    assert "silent" not in out


def test_a_live_candidate_keeps_its_reason_and_command_and_adds_the_command():
    from agent_postmortem.cli import _fold_silent

    run = SimpleNamespace(run_id="s_0000000001")
    candidates = [{"run": run, "reason": "2 subagents interrupted",
                   "command": "agent-postmortem run s_0000000001"}]
    live_now: list[dict] = []
    _fold_silent({"s_0000000001": {"commands": 2, "waiting_on_stdin": 0,
                                   "silent_seconds": 7200}}, candidates, live_now)
    assert candidates[0]["reason"] == \
        "2 subagents interrupted; 2 background commands silent 2h"
    assert candidates[0]["command"] == "agent-postmortem run s_0000000001"


def test_scan_writes_no_live_state_for_it(tmp_path, monkeypatch, capsys):
    """The read starts from the live store and saves nothing: scan is no hook."""
    from agent_postmortem import state

    _live_session(tmp_path)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "1 background command silent 2h" in out
    assert not state.live_store_path().exists()


def test_a_blocked_live_session_keeps_the_command_on_its_row(tmp_path, monkeypatch, capsys):
    """BLOCKED replaces the LIVE NOW entry; the note goes on the row that replaced it."""
    s = _live_session(tmp_path)
    s.job("blocked", at=NOW - timedelta(minutes=20))
    s.write()
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    public = live.session_public_id(s.main)
    (row,) = [line for line in out.splitlines() if line.startswith(f"  {public}")]
    assert "  BLOCKED  " in row and row.endswith("; 1 background command silent 2h")
    assert "LIVE NOW" not in out


def test_a_cold_transcript_over_the_read_bound_is_not_read(tmp_path, monkeypatch, capsys):
    """With no live store entry the whole transcript would be read into memory (the largest here
    is over 200 MB): past the bound scan says nothing rather than read it."""
    from agent_postmortem import status

    s = _live_session(tmp_path)
    monkeypatch.setattr(status, "_SCAN_READ_BYTES", s.main.stat().st_size - 1)
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "possibly live  CLEAN  agent-postmortem run" in out
    assert "silent" not in out


def test_the_bound_counts_only_what_the_live_store_has_not_read(tmp_path, monkeypatch, capsys):
    from agent_postmortem import status

    s = _live_session(tmp_path)
    status.snapshot(s.main, now=lambda: NOW.timestamp())  # what a hook call leaves in the store
    read = s.main.stat().st_size
    s.entries.append(s._here(user(None, NOW - timedelta(seconds=30), "and on")))
    s.write()
    # under the whole file, over what was appended since the store's read
    monkeypatch.setattr(status, "_SCAN_READ_BYTES", read - 1)
    assert s.main.stat().st_size - read < read - 1 < s.main.stat().st_size
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "possibly live  CLEAN; 1 background command silent 2h" in out


def test_only_the_main_transcripts_facts_are_restored(tmp_path, monkeypatch):
    """A store holding subagent facts: none is rebuilt for this read."""
    from agent_postmortem import status

    s = _live_session(tmp_path)
    sub = s.main.parent / s.main.stem / "subagents" / "agent-a0000000000000001.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(json.dumps(user(None, NOW - timedelta(minutes=3), "sub")) + "\n")
    status.snapshot(s.main, now=lambda: NOW.timestamp())

    def rebuilt(_data):
        raise AssertionError("a subagent's facts were rebuilt")

    monkeypatch.setattr(live.SubFacts, "from_dict", staticmethod(rebuilt))
    found = status.silent_commands({"s": s.main}, NOW.timestamp())
    assert found["s"]["commands"] == 1


def test_a_replaced_transcript_counts_from_its_first_byte(tmp_path, monkeypatch):
    """A new inode is read again from 0 (live.Tail), so the bound is its whole size."""
    import os
    import shutil

    from agent_postmortem import status

    s = _live_session(tmp_path)
    status.snapshot(s.main, now=lambda: NOW.timestamp())
    read = s.main.stat().st_size
    s.entries.append(s._here(user(None, NOW - timedelta(seconds=30), "and on")))
    s.write()
    copy = s.main.with_suffix(".new")
    shutil.copy2(s.main, copy)
    os.replace(copy, s.main)  # same path, a new inode, longer than the store's offset
    monkeypatch.setattr(status, "_SCAN_READ_BYTES", read - 1)
    assert status.silent_commands({"s": s.main}, NOW.timestamp()) == {}


def test_an_oversized_cold_transcript_is_not_probed_for_a_fork(tmp_path, monkeypatch):
    from agent_postmortem import reader, status

    s = _live_session(tmp_path)

    def probed(_path):
        raise AssertionError("the fork probe read an oversized transcript")

    monkeypatch.setattr(status, "_SCAN_READ_BYTES", s.main.stat().st_size - 1)
    monkeypatch.setattr(reader, "_fork_scan", probed)
    assert status.silent_commands({"s": s.main}, NOW.timestamp()) == {}


def test_live_now_uses_progress_written_inside_the_script(tmp_path, monkeypatch, capsys):
    s = _live_session(tmp_path, "./work.sh")
    s.file("work.sh", "#!/bin/bash\nrun-work >> progress.log 2>&1\necho done\n")
    s.file("progress.log", "step 7\n", at=NOW - timedelta(minutes=1))
    _code, out = _scan(tmp_path, monkeypatch, capsys, NOW)
    assert "silent" not in out
