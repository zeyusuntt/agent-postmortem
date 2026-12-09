"""A worker that stops, crashes or disappears before it finished (docs/DESIGN.md 4.14.5).

Field test 2026-11-18: a worker stopped by a person, and one whose process was SIGKILLed and
restarted by Claude Code, both left the session that launched them hearing nothing, while the
job files said `stopped` and `crashed`. Measured on 2.1.328: a killed worker's job reads
`crashed / idle` for about 10 s, then `resuming / active`, `running / idle` (about 2 min) and
`working / active` again under a new pid; a fresh launch and a resumed worker pass through none of
those three words.

A stop this session ran itself (`claude stop <id>`, `claude rm <id>`) is its own choice and is not
told; nor is a stop or a removal after the worker delivered. Synthetic data only.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone

import pytest
from live_helpers import notification, tool_result, tool_use, user, write_jsonl
from test_stop_watch import Life, _manager
from test_worker_notice import SHORT, Manager, _ago, _hook

from agent_postmortem import hook_gate, hooks_cli, workers
from agent_postmortem import state as ap_state

pytestmark = pytest.mark.usefixtures("frozen_wall_clock")

STOPPED_BY_OTHERS = "this session ran"


def _ran(m: Manager, command: str, ago: float = 20.0, stdout: str = "") -> None:
    """A Bash call of this session, as its transcript holds it."""
    m.calls += 1
    tool = f"toolu_cmd{m.calls}"
    m.append(tool_use(None, _ago(ago), tool, "Bash", {"command": command}),
             tool_result(None, _ago(ago - 1), tool, stdout,
                         toolUseResult={"stdout": stdout, "stderr": ""}))


# --- stopped ---------------------------------------------------------------------------------


def test_a_worker_stopped_by_someone_else_before_it_finished_is_told(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="stopped", tempo="idle", mtime_ago=90)
    text = _hook(monkeypatch, capsys, m)
    assert text.startswith(f"WORKER night-run ({SHORT}) was stopped 90s ago"), text
    assert "before it finished" in text and STOPPED_BY_OTHERS in text, text
    assert f"claude logs {SHORT}" in text and len(text) <= 400
    assert _hook(monkeypatch, capsys, m) == ""  # once


@pytest.mark.parametrize("command", [
    pytest.param(f"claude stop {SHORT}", id="by its id"),
    pytest.param("claude stop night-run", id="by its name"),
    pytest.param(f"cd /tmp && claude stop {SHORT} && claude rm {SHORT}", id="in a chain"),
    pytest.param(f"claude rm {SHORT}", id="removed"),
])
def test_a_worker_this_session_stopped_is_not_told(tmp_path, monkeypatch, capsys, command):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _ran(m, command)
    m.job(state="stopped", tempo="idle", mtime_ago=15)
    assert _hook(monkeypatch, capsys, m) == ""


def test_the_stop_in_the_calls_own_payload_counts_before_the_transcript_shows_it(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="stopped", tempo="idle", mtime_ago=1)
    assert _hook(monkeypatch, capsys, m, m.payload(f"claude stop {SHORT}")) == ""
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("command", [
    pytest.param(f"echo claude stop {SHORT}", id="an echo"),
    pytest.param(f"grep 'claude stop {SHORT}' notes.md", id="a grep"),
    pytest.param("claude stop 0f0f0f0f", id="another worker"),
    pytest.param(f"claude logs {SHORT}", id="another subcommand"),
])
def test_a_command_that_only_names_the_stop_is_no_stop(tmp_path, monkeypatch, capsys, command):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _ran(m, command)
    m.job(state="stopped", tempo="idle", mtime_ago=15)
    assert STOPPED_BY_OTHERS in _hook(monkeypatch, capsys, m)


def test_a_stop_after_the_worker_delivered_is_not_told(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    m.job(state="done", tempo="idle", output={"result": "r"}, mtime_ago=60)
    assert "finished" in _hook(monkeypatch, capsys, m)
    m.job(state="stopped", tempo="idle", output={"result": "r"}, mtime_ago=5)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_stop_after_a_told_failure_is_not_told_again(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    m.job(state="failed", tempo="idle", mtime_ago=60)
    assert "failed" in _hook(monkeypatch, capsys, m)
    m.job(state="stopped", tempo="idle", mtime_ago=5)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_stop_on_a_prompt_is_a_stop_not_a_prompt(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="stopped", tempo="blocked", needs="approve Bash", mtime_ago=30)
    text = _hook(monkeypatch, capsys, m)
    assert "was stopped" in text and "approve" not in text, text


def test_a_stop_found_at_the_first_look_a_day_later_is_recorded_not_told(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path, launched_ago=3 * 86400)
    m.launched(ago=3 * 86400, job={"state": "stopped", "tempo": "idle"})
    m.job(state="stopped", tempo="idle", created_ago=3 * 86400, mtime_ago=2 * 86400)
    assert _hook(monkeypatch, capsys, m) == ""


# --- crashed and restarted -------------------------------------------------------------------


def test_a_crashed_worker_is_told_once_through_its_restart(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="crashed", tempo="idle", mtime_ago=4)
    text = _hook(monkeypatch, capsys, m)
    assert text.startswith(f"WORKER night-run ({SHORT}) exited unexpectedly 4s ago"), text
    assert "restart" in text and f"claude logs {SHORT}" in text and len(text) <= 400, text
    for fields in ({"state": "resuming", "tempo": "active"}, {"state": "running", "tempo": "idle"},
                   {"state": "running", "tempo": "active"}, {"state": "working", "tempo": "active"}):
        m.job(mtime_ago=1, **fields)
        assert _hook(monkeypatch, capsys, m) == "", fields
    m.job(state="crashed", tempo="idle", mtime_ago=2)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)  # a second crash is new


@pytest.mark.parametrize("fields", [
    pytest.param({"state": "resuming", "tempo": "active"}, id="resuming"),
    pytest.param({"state": "running", "tempo": "idle"}, id="running"),
])
def test_the_restart_words_alone_tell_nothing(tmp_path, monkeypatch, capsys, fields):
    """Only `crashed` says the process died; the others were not seen without it, and what they
    mean anywhere else is unknown."""
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(mtime_ago=5, **fields)
    assert _hook(monkeypatch, capsys, m) == ""


RESTART_TEXT = ("Continue from where you left off. Note: this session was automatically restarted "
                "after its process exited unexpectedly; the user has not sent a new message since "
                "the restart.")


def _worker_transcript(m: Manager, restarted_ago: float | list[float] | None,
                       short: str = SHORT) -> None:
    """The worker's own transcript, where Claude Code writes its restart note as a meta entry."""
    from live_helpers import write_jsonl
    from test_live_session import SLUG

    entries = [user(None, _ago(300), "the task")]
    ages = restarted_ago if isinstance(restarted_ago, list) else [restarted_ago]
    for age in ages:
        if age is not None:
            note = user(None, datetime.fromtimestamp(time.time() - age, timezone.utc), RESTART_TEXT)
            note["isMeta"] = True
            entries.append(note)
    write_jsonl(m.main.parent.parent / SLUG / f"{short}-0000-4000-8000-000000000000.jsonl",
                entries)


def test_a_restart_seen_only_after_the_crash_is_told_from_the_workers_note(
        tmp_path, monkeypatch, capsys):
    """The check can miss the 10 s of `crashed`: a busy manager calls a tool every few minutes."""
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, restarted_ago=1)
    m.job(state="running", tempo="idle", mtime_ago=0)
    text = _hook(monkeypatch, capsys, m)
    assert text.startswith(f"WORKER night-run ({SHORT}) exited unexpectedly"), text
    m.job(state="running", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="working", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_restart_missed_whole_is_told_once_at_the_next_restart_word(
        tmp_path, monkeypatch, capsys):
    """Review round 2: counting notes only from the last look lost real ones, since the gate moves
    that look on without reading the transcript. A note after the launch and not yet told is told,
    late, once; its age is the note's."""
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    _worker_transcript(m, restarted_ago=100)
    assert _hook(monkeypatch, capsys, m) == ""  # working: no restart word, nothing read
    m.job(state="running", tempo="idle", mtime_ago=0)
    assert "exited unexpectedly 100s ago" in _hook(monkeypatch, capsys, m)
    m.job(state="running", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_restart_note_a_day_old_is_not_news(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path, launched_ago=3 * 86400)
    m.launched(ago=3 * 86400, job={"state": "working", "tempo": "active"})
    _worker_transcript(m, restarted_ago=2 * 86400)
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="running", tempo="idle", created_ago=3 * 86400, mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_crashed_worker_that_then_finishes_is_told_finishing(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    m.job(state="crashed", tempo="idle", mtime_ago=4)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)
    m.job(state="done", tempo="idle", output={"result": "r"}, mtime_ago=1)
    assert "finished" in _hook(monkeypatch, capsys, m)


# --- gone ------------------------------------------------------------------------------------


def test_a_worker_whose_job_was_removed_while_it_worked_is_told(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    shutil.rmtree(m.jobs / SHORT)
    text = _hook(monkeypatch, capsys, m)
    assert text.startswith(f"WORKER night-run ({SHORT}) is gone"), text
    assert "before it finished" in text and STOPPED_BY_OTHERS in text and len(text) <= 400, text
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("first", [
    pytest.param({"state": "done", "tempo": "idle", "output": {"result": "r"}}, id="delivered"),
    pytest.param({"state": "stopped", "tempo": "idle"}, id="stopped"),
    pytest.param({"state": "failed", "tempo": "idle"}, id="failed"),
])
def test_removing_an_ended_worker_says_nothing(tmp_path, monkeypatch, capsys, first):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(mtime_ago=30, **first)
    _hook(monkeypatch, capsys, m)  # told or not, by the rules above
    shutil.rmtree(m.jobs / SHORT)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_worker_this_session_removed_is_not_told_gone(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _ran(m, f"claude stop {SHORT}; claude rm {SHORT}")
    shutil.rmtree(m.jobs / SHORT)
    assert _hook(monkeypatch, capsys, m) == ""


def test_every_job_gone_at_once_is_no_worker_gone(tmp_path, monkeypatch, capsys):
    """A missing jobs folder is a moved or cleared configuration, not a removed worker."""
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    shutil.rmtree(m.jobs)
    assert _hook(monkeypatch, capsys, m) == ""


# --- the idle watcher tells them too ---------------------------------------------------------


@pytest.mark.parametrize("event,expected", [
    pytest.param(lambda m: m.job(state="stopped", tempo="idle", mtime_ago=10), "was stopped",
                 id="stopped"),
    pytest.param(lambda m: m.job(state="crashed", tempo="idle", mtime_ago=10),
                 "exited unexpectedly", id="crashed"),
    pytest.param(lambda m: shutil.rmtree(m.jobs / SHORT), "is gone", id="gone"),
])
def test_an_idle_manager_is_woken_for_them(tmp_path, monkeypatch, capsys, event, expected):
    m = _manager(tmp_path, monkeypatch, capsys)
    life = Life(m, {2: lambda: event(m)})
    assert life.run() == 2
    err = capsys.readouterr().err
    assert f"WORKER night-run ({SHORT})" in err and expected in err, err
    assert _hook(monkeypatch, capsys, m) == ""  # claimed: the per-call hook does not repeat it


def test_the_watcher_stays_for_a_worker_that_is_restarting(tmp_path, monkeypatch, capsys):
    m = _manager(tmp_path, monkeypatch, capsys)
    life = Life(m, {
        1: lambda: m.job(state="crashed", tempo="idle", mtime_ago=1),
        2: lambda: m.job(state="running", tempo="idle", mtime_ago=1),
    })
    assert life.run() == 2
    assert "exited unexpectedly" in capsys.readouterr().err
    later = Life(m, {
        2: lambda: m.job(state="blocked", needs="awaiting input", mtime_ago=5),
    })
    later.now = life.now
    assert later.run() == 2
    assert "waiting for an answer" in capsys.readouterr().err


# --- the words -------------------------------------------------------------------------------


def test_the_new_lines_carry_none_of_the_workers_words():
    for cls in (workers.STOPPED_OUTSIDE, workers.CRASHED, workers.GONE):
        line = workers.line({"short": SHORT, "name": "night-run", "class": cls, "label": None,
                             "age": 30.0, "identity": "x"})
        assert line.startswith(f"WORKER night-run ({SHORT}) ") and len(line) <= 400, line


# --- review round 1 --------------------------------------------------------------------------


def test_removals_past_the_line_budget_are_told_at_later_calls(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    shorts = [f"0c0c0c0{n}" for n in range(1, 4)]
    for short in shorts:
        m.launched(short, name=f"w{short[-1]}")
    assert _hook(monkeypatch, capsys, m) == ""
    for short in shorts:
        shutil.rmtree(m.jobs / short)
    told = []
    for _ in range(4):
        text = _hook(monkeypatch, capsys, m)
        told += [s for s in shorts if f"({s}) is gone" in text]
    assert sorted(told) == shorts, told  # each once, what did not fit at a later call


@pytest.mark.parametrize("states", [
    pytest.param([("resuming", "active")], id="resuming, active"),
    pytest.param([("running", "active")], id="running, active"),
])
def test_an_active_restart_state_is_read_for_the_note(tmp_path, monkeypatch, capsys, states):
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, restarted_ago=1)
    for state, tempo in states:
        m.job(state=state, tempo=tempo, mtime_ago=0)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)


def test_one_restart_note_is_told_once_however_often_the_job_changes(
        tmp_path, monkeypatch, capsys):
    """Another worker's changes keep the full check running (review round 1)."""
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    m.launched("0d0d0d0d", name="busy", job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, restarted_ago=1)
    m.job(state="running", tempo="idle", mtime_ago=0)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)
    for n in range(3):
        m.job(state="running", tempo="active", mtime_ago=0, detail=f"step {n}")
        m.job("0d0d0d0d", name="busy", state="blocked" if n % 2 == 0 else "working",
              tempo="blocked" if n % 2 == 0 else "active", needs="awaiting input", mtime_ago=0)
        assert "exited unexpectedly" not in _hook(monkeypatch, capsys, m), n


def test_the_note_after_a_told_crash_is_that_crash(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    m.job(state="crashed", tempo="idle", mtime_ago=10)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)
    m.job(state="resuming", tempo="active", mtime_ago=4)
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, restarted_ago=2)
    m.job(state="running", tempo="idle", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""


def test_an_old_stop_of_the_same_name_is_not_this_workers(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path, launched_ago=900)
    _ran(m, "claude stop night-run", ago=800)  # an earlier worker of that name
    m.launched(ago=120)
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="stopped", tempo="idle", mtime_ago=10)
    assert STOPPED_BY_OTHERS in _hook(monkeypatch, capsys, m)


# --- review round 2 --------------------------------------------------------------------------


def test_removing_a_renamed_worker_does_not_hide_another_removal(tmp_path, monkeypatch, capsys):
    """Review round 2: a removal by a name no launch had once counted for any worker gone in the
    next 2 minutes, and so hid B. Now only a launch name or short id counts, so A, renamed after
    its launch and removed by its new name, is told too (the stated limit)."""
    m = Manager(tmp_path)
    m.launched("0e0e0e01", name="a")
    m.launched("0e0e0e02", name="b")
    assert _hook(monkeypatch, capsys, m) == ""
    m.job("0e0e0e01", name="new-a", state="working", tempo="active", mtime_ago=3)
    assert _hook(monkeypatch, capsys, m) == ""  # the rename is seen
    _ran(m, "claude rm new-a", ago=2)
    shutil.rmtree(m.jobs / "0e0e0e01")
    shutil.rmtree(m.jobs / "0e0e0e02")  # by someone else, in the same minute
    text = _hook(monkeypatch, capsys, m)
    assert "(0e0e0e02) is gone" in text, text


def test_a_prompt_while_the_job_reads_running_keeps_its_digest(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="running", tempo="blocked", needs="approve Bash: one", mtime_ago=5)
    assert "approve Bash" in _hook(monkeypatch, capsys, m)
    m.job(state="running", tempo="blocked", needs="approve Write: two", mtime_ago=5)
    assert "approve Write" in _hook(monkeypatch, capsys, m)  # a second prompt is new
    m.job(state="resuming", tempo="blocked", needs="approve Write: two", mtime_ago=5)
    assert _hook(monkeypatch, capsys, m) == ""  # the same prompt under another word is not


@pytest.mark.parametrize("refreshed,after", [
    pytest.param(True, ("running", "idle"), id="refreshed, then running"),
    pytest.param(True, ("working", "active"), id="refreshed, then working"),
    pytest.param(False, ("working", "active"), id="straight to working"),
])
def test_a_note_written_after_the_first_look_at_the_restart_is_found(
        tmp_path, monkeypatch, capsys, refreshed, after):
    """Whole-release review: a look at `resuming` before the note and the next at `working` both
    stayed silent, since only a restart word opened the transcript. The last look's restart word
    keeps that read pending into the first look at `working`."""
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="resuming", tempo="active", mtime_ago=20)
    assert _hook(monkeypatch, capsys, m) == ""  # no note yet
    _worker_transcript(m, restarted_ago=16)
    if refreshed:
        m.job(state="resuming", tempo="active", mtime_ago=10, detail="refreshed")
        assert _hook(monkeypatch, capsys, m) == ""  # the gate's fast path moves the signature on
    state, tempo = after
    m.job(state=state, tempo=tempo, mtime_ago=0)
    text = _hook(monkeypatch, capsys, m)
    assert "exited unexpectedly 16s ago" in text, text  # the note's age, not 0 s
    m.job(state="working", tempo="active", mtime_ago=0, detail="next step")
    assert _hook(monkeypatch, capsys, m) == ""  # once


def test_working_after_a_restart_word_with_no_note_tells_nothing(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active"})
    _worker_transcript(m, restarted_ago=None)
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="resuming", tempo="active", mtime_ago=5)
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="working", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, restarted_ago=1)  # one look only: not every change of a working job
    m.job(state="working", tempo="active", mtime_ago=0, detail="next step")
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_stop_in_the_call_that_launched_a_worker_of_that_name_is_not_its(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(command="claude stop night-run; claude --bg -n night-run -- go")
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="stopped", tempo="idle", mtime_ago=10)
    assert STOPPED_BY_OTHERS in _hook(monkeypatch, capsys, m)


def test_an_untimed_stop_proves_nothing():
    worker = {"short": SHORT, "name": "night-run", "class": workers.STOPPED, "identity": "x"}
    settled = workers.settle(worker, "working/working/", {"night-run": None}, launched_at=100.0,
                             launch_end=101.0)
    assert settled["class"] == workers.STOPPED_OUTSIDE


# --- review round 3 (batch 2 review) ---------------------------------------------------------


def test_the_launching_calls_own_payload_stop_is_not_the_new_workers(
        tmp_path, monkeypatch, capsys):
    """The stop and the launch in one call, the replacement stopped by someone else before that
    call's own PostToolUse runs: the payload's stop must not count for the worker it launched."""
    m = Manager(tmp_path)
    command = "claude stop night-run; claude --bg -n night-run -- go"
    m.launched(command=command)
    m.job(state="stopped", tempo="idle", mtime_ago=1)
    from test_worker_notice import _stdout
    assert STOPPED_BY_OTHERS in _hook(monkeypatch, capsys, m, m.payload(command, _stdout(SHORT)))


# --- repeated native restarts ---------------------------------------------------------------


def _loop_line(count: int, span: str, short: str = SHORT, name: str = "night-run") -> str:
    return (f"WORKER {name} ({short}) restarted {count} times in {span}: something keeps ending "
            "its process, and each restart may run its last step again. Find what kills it before "
            f"it repeats more work: claude logs {short}")


def test_native_kill_restart_sequence_warns_at_three_then_six_notes(
        tmp_path, monkeypatch, capsys):
    """2.1.318: crash lasts 10 s, then restart note, then working under a new pid."""
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = Manager(tmp_path)
    m.launched(job={"state": "working", "tempo": "active", "pid": 100})
    assert _hook(monkeypatch, capsys, m) == ""
    notes = []
    for kill in range(1, 7):
        clock[0] += 20
        m.job(state="crashed", tempo="idle", mtime_ago=0, pid=100 + kill - 1)
        text = _hook(monkeypatch, capsys, m)
        # The third pre-note crash still has only two notes: existing crash behavior applies.
        assert ("exited unexpectedly" in text) if kill <= 3 else text == "", (kill, text)
        clock[0] += 9
        m.job(state="resuming", tempo="active", mtime_ago=0, pid=100 + kill)
        assert _hook(monkeypatch, capsys, m) == ""
        clock[0] += 1
        notes.append(clock[0])
        _worker_transcript(m, [clock[0] - at for at in notes])
        m.job(state="running", tempo="idle", mtime_ago=0, pid=100 + kill)
        text = _hook(monkeypatch, capsys, m)
        expected = _loop_line(kill, "60s" if kill == 3 else "2m") if kill in (3, 6) else ""
        assert text == expected, (kill, text)
        m.job(state="working", tempo="active", mtime_ago=0, pid=100 + kill)
        assert _hook(monkeypatch, capsys, m) == ""
    from agent_postmortem import live, state
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(m.main)]
    assert record["worker_loops"][SHORT] == 6


def test_two_crashes_twenty_minutes_apart_keep_the_existing_crash_lines(
        tmp_path, monkeypatch, capsys):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    for advance in (0, 1200):
        clock[0] += advance
        m.job(state="crashed", tempo="idle", mtime_ago=0)
        assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)
        _worker_transcript(m, [advance, 0] if advance else [0])
        m.job(state="running", tempo="active", mtime_ago=0)
        assert _hook(monkeypatch, capsys, m) == ""
        m.job(state="working", tempo="active", mtime_ago=0)
        assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("first_working", [False, True], ids=["running", "first-working"])
def test_loop_line_waits_for_budget_before_its_count_is_told(
        tmp_path, monkeypatch, capsys, first_working):
    from agent_postmortem import hooks_cli, live, state
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    if first_working:
        m.job(state="resuming", tempo="active", mtime_ago=0)
        assert _hook(monkeypatch, capsys, m) == ""  # native note has not landed yet
    _worker_transcript(m, [61, 31, 1])
    m.job(state="working" if first_working else "running", tempo="active", mtime_ago=0)
    with monkeypatch.context() as patch:
        patch.setattr(hooks_cli, "_HOOK_BUDGET", 200)
        assert "restarted 3 times" not in _hook(monkeypatch, capsys, m)
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(m.main)]
    assert SHORT not in record.get("worker_loops", {})
    assert _hook(monkeypatch, capsys, m) == _loop_line(3, "60s")
    assert _hook(monkeypatch, capsys, m) == ""
    if first_working:
        reads = []
        monkeypatch.setattr(workers, "restart_times", lambda *a, **kw: reads.append(a) or [])
        m.job(state="working", tempo="active", mtime_ago=0, detail="next healthy step")
        assert _hook(monkeypatch, capsys, m) == ""
        assert reads == []  # the delivered loop does not keep the working retry pending


def test_loop_doubling_uses_the_locked_told_count_and_prunes_only_unknown_workers():
    worker = {"short": SHORT, "name": "night-run", "class": workers.RESTART_LOOP,
              "age": 0.0, "loop_count": 6, "loop_span": 150.0,
              "identity": "running/restart-loop/6", "restart_at": 100.0}
    # A different raw state after an already delivered loop does not tell that loop again.
    lines, quiet = workers.due({SHORT: "crashed/restart-loop/6"}, [worker], loops={SHORT: 6})
    assert lines == [] and quiet == {SHORT: worker["identity"]}
    lines, quiet = workers.due({}, [worker], loops={SHORT: 3})
    assert lines == [worker] and quiet == {}
    record = {"worker_loops": {SHORT: 3, "0f0f0f0f": 12}}
    workers.save_told(record, {SHORT}, {}, [])
    assert record["worker_loops"] == {SHORT: 3}  # observed is never the same as delivered
    workers.save_told(record, {SHORT}, {}, lines)
    assert record["worker_loops"] == {SHORT: 6}
    assert record["worker_restarts"] == {SHORT: 100.0}


def test_restart_times_use_only_native_notes_in_the_window_after_launch(tmp_path):
    from live_helpers import write_jsonl
    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    def note(at, **fields):
        return {"type": "user", "isMeta": True, "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(),
                "message": {"content": RESTART_TEXT}, **fields}
    write_jsonl(path, [note(99), note(100), note(200), note(999), note(1000), note(1001),
                       note(300, type="assistant"), note(400, isMeta=False)])
    data = {"sessionId": "worker-session"}
    assert workers.LOOP_WINDOW_SECONDS == 900 and workers.LOOP_RESTARTS == 3
    assert workers.restart_times(root, data, 200, 1000) == [200, 999, 1000]
    assert workers.restart_times(root, data, 0, 1000) == [100, 200, 999, 1000]


def _spy_range_reads(monkeypatch, reads):
    """Record the length of each bounded read of a file made through workers.read_regular_range."""
    real = workers.read_regular_range

    def spy(path, offset, length):
        reads.append(length)
        return real(path, offset, length)

    monkeypatch.setattr(workers, "read_regular_range", spy)


def test_restart_times_read_only_the_last_256kb_of_a_regular_file(tmp_path, monkeypatch):
    from live_helpers import write_jsonl
    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    entry = {"type": "user", "isMeta": True, "timestamp": datetime.fromtimestamp(999, timezone.utc).isoformat(),
             "message": {"content": RESTART_TEXT}}
    write_jsonl(path, [entry, {"padding": "x" * (1 << 19)}, entry])
    from pathlib import Path
    original = Path.open
    reads = []
    class ReadSpy:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.handle.close()
        def seek(self, *args):
            return self.handle.seek(*args)
        def read(self, size):
            reads.append(size)
            return self.handle.read(size)
        def readline(self, size):
            assert size <= (4 << 20) + 1  # the fallback scans bounded lines, not whole JSON
            return self.handle.readline(size)
    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: ReadSpy(original(self, *a, **kw)))
    _spy_range_reads(monkeypatch, reads)
    data = {"sessionId": "worker-session"}
    assert workers.restart_times(root, data, 0, 1000) == [999]
    assert reads == [1 << 18]
    path.unlink()
    path.mkdir()
    assert workers.restart_times(root, data, 0, 1000) == []
    assert reads == [1 << 18]  # never open a directory or FIFO


def test_healthy_worker_never_reads_restart_counts(tmp_path, monkeypatch, capsys):
    reads = []
    monkeypatch.setattr(workers, "restart_times", lambda *a, **kw: reads.append(a) or [])
    m = Manager(tmp_path)
    m.launched()
    m.launched("0d0d0d0d", name="busy")
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="working", tempo="active", mtime_ago=0, detail="new step")
    m.job("0d0d0d0d", name="busy", state="blocked", needs="awaiting input", mtime_ago=0)
    assert "waiting for an answer" in _hook(monkeypatch, capsys, m)
    assert reads == []


@pytest.mark.parametrize("state,tempo", [("crashed", "idle"), ("resuming", "active"),
                                       ("running", "active"), ("working", "active")])
def test_third_note_after_a_restart_transition_is_found(
        tmp_path, monkeypatch, capsys, state, tempo):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, None)
    before = "running" if state == "resuming" else "resuming"
    m.job(state=before, tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, [61, 31, 1])
    m.job(state=state, tempo=tempo, mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == _loop_line(3, "60s")


def test_a_restart_loop_does_not_replace_a_permission_prompt(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, [61, 31, 1])
    m.job(state="running", tempo="blocked", needs="approve Write: synthetic", mtime_ago=0)
    assert "waiting for a permission approval (approve Write)" in _hook(monkeypatch, capsys, m)


def test_expired_loop_returns_to_existing_crash_behavior(tmp_path, monkeypatch, capsys):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, [61, 31, 1])
    m.job(state="running", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == _loop_line(3, "60s")
    clock[0] += 901
    m.job(state="crashed", tempo="idle", mtime_ago=0)
    assert "exited unexpectedly" in _hook(monkeypatch, capsys, m)


def test_the_idle_watcher_delivers_a_loop_once_and_leaves_doubling_to_the_hook(
        tmp_path, monkeypatch, capsys):
    m = _manager(tmp_path, monkeypatch, capsys)
    _worker_transcript(m, [61, 31, 1])
    m.job(state="running", tempo="active", mtime_ago=0)
    assert Life(m).run() == 2
    assert _loop_line(3, "60s") in capsys.readouterr().err
    m.job(state="crashed", tempo="idle", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""
    life = Life(m, {2: lambda: setattr(life, "parent", 1)})
    assert life.run() == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("count,told,due", [(3, 0, True), (4, 3, False), (5, 3, False),
                                          (6, 3, True), (11, 6, False), (12, 6, True)])
def test_restart_loop_repeats_only_at_doubling(count, told, due):
    worker = {"short": SHORT, "class": workers.RESTART_LOOP, "age": 0,
              "loop_count": count, "identity": f"running/restart-loop/{count}"}
    lines, _quiet = workers.due({}, [worker], loops={SHORT: told})
    assert bool(lines) is due



def test_sixth_note_on_working_after_a_silently_recorded_fifth_restart_is_told(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path, launched_ago=300)
    m.launched(ago=300)
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, [151, 121, 91])
    m.job(state="running", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == _loop_line(3, "60s")
    _worker_transcript(m, [151, 121, 91, 61, 31])
    m.job(state="crashed", tempo="idle", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""  # fifth count is recorded, never told
    _worker_transcript(m, [151, 121, 91, 61, 31, 1])
    m.job(state="working", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == _loop_line(6, "2m")


def test_an_unshown_working_loop_is_rechecked_against_the_current_window(
        tmp_path, monkeypatch, capsys):
    from agent_postmortem import hooks_cli, live, state
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="resuming", tempo="active", mtime_ago=0)
    assert _hook(monkeypatch, capsys, m) == ""
    _worker_transcript(m, [61, 31, 1])
    m.job(state="working", tempo="active", mtime_ago=0)
    with monkeypatch.context() as patch:
        patch.setattr(hooks_cli, "_HOOK_BUDGET", 200)
        assert "restarted 3 times" not in _hook(monkeypatch, capsys, m)
    clock[0] += 901
    text = _hook(monkeypatch, capsys, m)
    assert "exited unexpectedly" in text and "restarted 3 times" not in text
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(m.main)]
    assert SHORT not in record.get("worker_loops", {})


# --- a worker loses a background command to the native memory reaper ----------------------------

LOW_MEMORY_SUMMARY = ('Background command "private synthetic command" was stopped because the '
                      'system is running low on memory. private synthetic output')


def _reaped_commands(m, *, summary=LOW_MEMORY_SUMMARY, stopped=False, tasks=(1,), status="killed"):
    entries = [user(None, _ago(7200), "the task")]
    for n in tasks:
        task, tool = f"b{n:08d}", f"toolu_reap{n}"
        entries.extend([
            tool_use(None, _ago(3600), tool, "Bash", {"command": "synthetic-work",
                                                       "run_in_background": True}),
            tool_result(None, _ago(3600), tool, "backgrounded",
                        toolUseResult={"backgroundTaskId": task}),
        ])
        if stopped:
            entries.append(tool_use(None, _ago(100), f"toolu_stop{n}", "TaskStop",
                                    {"task_id": task}))
        entries.append(notification(_ago(90), task, tool, status, summary))
    path = m.main.parent / f"{SHORT}-0000-4000-8000-000000000000.jsonl"
    write_jsonl(path, entries)
    m.job(state="working", tempo="active", created_ago=7200, mtime_ago=3600)
    return path


def _recheck_reaper(m):
    gate_path = hook_gate._gate_path(str(m.main))
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    gate["recheck_at"] = time.time() - 1
    ap_state.write_private_bytes(gate_path, json.dumps(gate).encode())
    # A new job signature must not make an already delivered command new again.
    m.job(state="working", tempo="active", created_ago=7200, mtime_ago=3600)


def test_a_workers_reaped_commands_are_told_once_each_across_rechecks(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    _reaped_commands(m, tasks=(1, 2))
    expected = (f"WORKER night-run ({SHORT}) lost a background command 90s ago: Claude Code "
                "stopped it because the system ran low on memory. The worker wakes with that "
                f"notice; check that it reruns or reports the work: claude logs {SHORT}")
    for _ in range(2):
        assert _hook(monkeypatch, capsys, m) == expected
        _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""
    # A later command has its own identity; neither earlier one comes back after it.
    _reaped_commands(m, tasks=(1, 2, 3))
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == expected
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("summary,stopped,status", [
    pytest.param("Background command was killed for another reason", False, "killed", id="other-reason"),
    pytest.param(LOW_MEMORY_SUMMARY, True, "killed", id="worker-issued-TaskStop"),
    pytest.param(LOW_MEMORY_SUMMARY, False, "failed", id="non-killed-reason-phrase"),
])
def test_other_kills_and_a_workers_own_taskstop_add_no_manager_line(
        tmp_path, monkeypatch, capsys, summary, stopped, status):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    _reaped_commands(m, summary=summary, stopped=stopped, status=status)
    assert _hook(monkeypatch, capsys, m) == ""
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("early", [False, True], ids=["known-command", "before-launch-result"])
def test_a_workers_own_taskstop_survives_the_stop_history_cache_bound(
        tmp_path, monkeypatch, capsys, early):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m, stopped=True)
    if early:
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        launch_result = entries.pop(2)
        write_jsonl(path, [*entries, launch_result])
    assert _hook(monkeypatch, capsys, m) == ""  # facts have now been serialized and restored
    later_stops = [tool_use(None, _ago(30), f"toolu_other{n}", "TaskStop",
                           {"task_id": f"c{n:08d}"}) for n in range(200)]
    write_jsonl(path, later_stops, mode="a")
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_stale_reaped_observation_is_suppressed_under_the_delivery_lock():
    first = {"short": SHORT, "identity": "working/low_memory/b00000001",
             "class": workers.LOW_MEMORY, "age": 90, "command_task": "b00000001"}
    second = {**first, "identity": "working/low_memory/b00000002", "command_task": "b00000002"}
    record = {}
    workers.save_told(record, [SHORT], {}, [first, second])
    # The state has advanced to B, but a concurrent channel still holds its observation of A.
    assert workers.due(record["workers"], [first], commands=record["worker_commands"]) == ([], {})


def test_a_reaped_command_recorded_quietly_does_not_hide_the_next_one():
    old = {"short": SHORT, "identity": "working/low_memory/b00000001",
           "class": workers.LOW_MEMORY, "age": 2 * 86400, "command_task": "b00000001"}
    lines, quiet = workers.due({}, [old])
    assert lines == []
    record = {}
    workers.save_told(record, [SHORT], quiet, lines)
    assert record["worker_commands"][SHORT] == ["b00000001"]


def test_the_reaper_check_keeps_the_existing_stall_read_budget(tmp_path, monkeypatch, capsys):
    import os

    from agent_postmortem import hooks_cli, live, status

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    reads = []
    original = live.Tail.read
    opened = os.open
    fallback_reads = []

    def opened_worker(target, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_open_regular":
            return opened(target, *args, **kwargs)  # a bounded helper read, not the full read counted here
        if target == path:
            fallback_reads.append(target)
        return opened(target, *args, **kwargs)

    def read(tail, *args, **kwargs):
        if tail.path == path:
            reads.append(tail.path)
        return original(tail, *args, **kwargs)

    monkeypatch.setattr(live.Tail, "read", read)
    monkeypatch.setattr(os, "open", opened_worker)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert fallback_reads == [path]  # one bounded stop-history read consumes the full-read budget
    assert reads == []  # do not add a STALLED snapshot read of the same transcript
    _recheck_reaper(m)
    monkeypatch.setattr(hooks_cli, "_STALL_READ_BYTES", 1)
    monkeypatch.setattr(hooks_cli, "_unread_bytes", lambda main, cache: 2)
    monkeypatch.setattr(status, "_job_stall", lambda *a, **k: pytest.fail("oversized read"))
    assert _hook(monkeypatch, capsys, m) == ""


def test_an_idle_manager_is_woken_once_for_a_workers_reaped_command(
        tmp_path, monkeypatch, capsys):
    m = _manager(tmp_path, monkeypatch, capsys)
    life = Life(m, {2: lambda: _reaped_commands(m)})
    assert life.run() == 2
    assert "lost a background command" in capsys.readouterr().err
    _recheck_reaper(m)
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("after", ["working", "done"])
def test_a_reaped_command_is_told_when_the_idle_worker_immediately_wakes(
        tmp_path, monkeypatch, capsys, after):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])  # command still runs while its worker is idle
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=100)
    assert "finished" in _hook(monkeypatch, capsys, m)
    write_jsonl(path, [notification(_ago(1), "b00000001", "toolu_reap1", "killed",
                                    LOW_MEMORY_SUMMARY)], mode="a")
    m.job(state="working", tempo="active", created_ago=7200)
    if after == "done":
        m.job(state="done", tempo="idle", created_ago=7200)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)
    m.job(state="working", tempo="active", created_ago=7200)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)


def test_a_changed_job_tells_an_unrecorded_reaper_notice_after_launch(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=10)
    assert "finished" in _hook(monkeypatch, capsys, m)
    write_jsonl(path, entries[-1:], mode="a")  # older than the job look, still after launch
    m.job(state="working", tempo="active", created_ago=7200)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)


@pytest.mark.parametrize("state", ["running", "resuming"])
def test_an_unclassified_restart_job_still_tells_its_new_reaper_notice(
        tmp_path, monkeypatch, capsys, state):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])  # no restart note and no command end yet
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=100)
    assert "finished" in _hook(monkeypatch, capsys, m)
    write_jsonl(path, [notification(_ago(1), "b00000001", "toolu_reap1", "killed",
                                    LOW_MEMORY_SUMMARY)], mode="a")
    m.job(state=state, tempo="idle", created_ago=7200)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    m.job(state="working", tempo="active", created_ago=7200)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)


def test_an_unchanged_recent_job_does_not_read_its_transcript(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    write_jsonl(path, [user(None, _ago(7200), "the task")])
    m.job(state="working", tempo="active", created_ago=7200)
    assert _hook(monkeypatch, capsys, m) == ""
    reads = []
    original = os.open

    def opened(target, *args, **kwargs):
        # every transcript read goes through workers._open_regular or iter_regular_lines: os.open
        if os.fspath(target) == str(path):
            reads.append(target)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(os, "open", opened)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""
    assert reads == []


def test_changed_job_reaper_read_is_bounded_and_accepts_notice_without_launch(
        tmp_path, monkeypatch):
    from pathlib import Path

    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    notice = notification(datetime.fromtimestamp(999, timezone.utc), "b00000001",
                          "toolu_reap1", "killed", LOW_MEMORY_SUMMARY)
    old = notification(datetime.fromtimestamp(998, timezone.utc), "b00000002",
                       "toolu_reap2", "killed", LOW_MEMORY_SUMMARY)
    write_jsonl(path, [old, {"padding": "x" * (1 << 19)}, notice])
    original = Path.open
    reads = []

    class ReadSpy:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.handle.close()
        def seek(self, *args):
            return self.handle.seek(*args)
        def read(self, size):
            reads.append(size)
            return self.handle.read(size)
        def readline(self, size):
            assert size <= (4 << 20) + 1  # the fallback scans bounded lines, not whole JSON
            return self.handle.readline(size)

    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: ReadSpy(original(self, *a, **kw)))
    _spy_range_reads(monkeypatch, reads)
    data = {"sessionId": "worker-session"}
    # The lower bound is inclusive worker launch minus the usual five seconds of slack.
    assert hooks_cli.reaped_commands_since(root, data, 1004) == [("b00000001", 999)]
    assert hooks_cli.reaped_commands_since(root, data, 1004.001) == []
    assert reads == [1 << 18, 1 << 18]
    path.unlink()
    path.mkdir()
    assert hooks_cli.reaped_commands_since(root, data, 0) == []
    assert reads == [1 << 18, 1 << 18]  # never open a directory or FIFO


def test_multiple_reaped_commands_survive_the_changed_job_delivery_budget(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    write_jsonl(path, [user(None, _ago(7200), "the task")])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=100)
    assert "finished" in _hook(monkeypatch, capsys, m)
    notices = [notification(_ago(1), f"b{n:08d}", f"toolu_reap{n}", "killed",
                            LOW_MEMORY_SUMMARY) for n in (1, 2)]
    write_jsonl(path, notices, mode="a")
    m.job(state="done", tempo="idle", created_ago=7200)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)




def test_a_partial_reaper_notice_is_delivered_after_a_later_job_update(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=300)
    assert "finished" in _hook(monkeypatch, capsys, m)
    gate_path = hook_gate._gate_path(str(m.main))
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    gate["pending"] = False
    gate.pop("recheck_at", None)
    ap_state.write_private_bytes(gate_path, json.dumps(gate).encode())
    original = hooks_cli._post_tool_check_with_inventory
    calls = []

    def checked(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(hooks_cli, "_post_tool_check_with_inventory", checked)
    notice = json.dumps(notification(_ago(250), "b00000001", "toolu_reap1", "killed",
                                     LOW_MEMORY_SUMMARY))
    # Relative times 100 -> 200 -> 250: the notice at 150 is incomplete at the middle look.
    with path.open("a") as handle:
        handle.write(notice[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=200)
    assert _hook(monkeypatch, capsys, m) == ""
    assert calls == [True]  # even an incomplete final notice must open the full check
    with path.open("a") as handle:
        handle.write("}\n")
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=150)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)


def test_a_recorded_reaper_notice_does_not_reopen_the_changed_job_gate(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=100)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    _hook(monkeypatch, capsys, m)  # consume any delivery identity still due
    gate_path = hook_gate._gate_path(str(m.main))
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    gate["pending"] = False
    gate.pop("recheck_at", None)
    ap_state.write_private_bytes(gate_path, json.dumps(gate).encode())
    original = hooks_cli._post_tool_check_with_inventory
    calls = []

    def checked(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(hooks_cli, "_post_tool_check_with_inventory", checked)
    # The job mtime remains before the old notice, so a time-only gate falsely reopens.
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=95)
    assert _hook(monkeypatch, capsys, m) == ""
    assert calls == []
    write_jsonl(path, [notification(_ago(80), "b00000002", "toolu_reap2", "killed",
                                    LOW_MEMORY_SUMMARY)], mode="a")
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=85)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert calls == [True]


@pytest.mark.parametrize("cached", [False, True], ids=["no-cache", "retained-facts"])
def test_a_workers_own_taskstop_before_the_notice_tail_adds_no_manager_line(
        tmp_path, monkeypatch, capsys, cached):
    from agent_postmortem import live

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m, stopped=True)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    if cached:
        facts = live.MainFacts()
        facts.update(entries[:-1])
        info = path.stat()
        cache = ap_state.read_cache(ap_state.live_store_path())
        cache.setdefault("transcripts", {})[str(path)] = {
            "facts_version": live.MAIN_FACTS_VERSION, "inode": info.st_ino,
            "offset": info.st_size, "facts": facts.to_dict(), "seen": time.time(),
        }
        with ap_state.cache_transaction(ap_state.live_store_path()) as saved:
            saved.update(cache)
    write_jsonl(path, [{"type": "progress", "padding": "x" * 2048}] * 160, mode="a")
    write_jsonl(path, entries[-1:], mode="a")
    # A recent changed job takes the notice-tail path, without the full STALLED read.
    m.job(state="working", tempo="active", created_ago=7200, mtime_ago=1)
    assert _hook(monkeypatch, capsys, m) == ""


def test_the_reaper_gate_decodes_only_notice_word_lines(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    notice = notification(datetime.fromtimestamp(150, timezone.utc), "b00000001",
                          "toolu_reap1", "killed", LOW_MEMORY_SUMMARY)
    write_jsonl(path, [{"ordinary": "progress"}, notice, {"ordinary": "more progress"}])
    original = json.loads
    decoded = []

    def loads(raw, *args, **kwargs):
        assert workers.REAPED_WORDS in raw
        decoded.append(raw)
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(workers.json, "loads", loads)
    data = {"sessionId": "worker-session"}
    assert workers.reaped_notice_since(root, data, 100, now=time.time())
    assert len(decoded) == 1
    assert not workers.reaped_notice_since(root, data, 100, ["b00000001"], now=time.time())
    assert len(decoded) == 1  # handled task ids need no JSON decode


@pytest.mark.parametrize("boundary", ["size", "line", "deadline", "partial"])
def test_an_incomplete_worker_stop_scan_adds_no_reaper_claim(tmp_path, monkeypatch, boundary):
    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    notice = notification(datetime.fromtimestamp(150, timezone.utc), "b00000001",
                          "toolu_reap1", "killed", LOW_MEMORY_SUMMARY)
    if boundary == "line":
        write_jsonl(path, [{"padding": "x" * ((4 << 20) + 1)}, notice])
    else:
        write_jsonl(path, [{"ordinary": "progress"}, notice])
    if boundary == "size":
        monkeypatch.setattr(hooks_cli, "_STALL_READ_BYTES", path.stat().st_size - 1)
    if boundary == "partial":
        with path.open("ab") as handle:
            handle.write(b'{"ordinary": "incomplete')
    deadline = 0.0 if boundary == "deadline" else None
    assert hooks_cli.reaped_commands_since(root, {"sessionId": "worker-session"}, 100,
                                           deadline=deadline) == []


@pytest.mark.parametrize("first", ["notice", "own-stop", "cached-own-stop"])
def test_worker_notice_fallbacks_share_one_full_read_and_defer_the_rest(
        tmp_path, monkeypatch, capsys, first):
    import os

    from agent_postmortem import live

    m = Manager(tmp_path)
    paths = []
    for index, short in enumerate((SHORT, "a1b2c3d5"), 1):
        m.launched(short, ago=7200, name=f"worker-{index}")
        task = f"b{index:08d}"
        entries = [user(None, _ago(7200), "the task")]
        if index == 1 and first != "notice":
            entries.append(tool_use(None, _ago(100), "toolu_ownstop", "TaskStop",
                                    {"task_id": task}))
        path = m.main.parent / f"{short}-0000-4000-8000-000000000000.jsonl"
        write_jsonl(path, entries)
        if index == 1 and first == "cached-own-stop":
            facts = live.MainFacts()
            facts.update(entries)
            with ap_state.cache_transaction(ap_state.live_store_path()) as saved:
                saved.setdefault("transcripts", {})[str(path)] = {
                    "facts_version": live.MAIN_FACTS_VERSION, "inode": path.stat().st_ino,
                    "offset": path.stat().st_size, "facts": facts.to_dict(),
                }
        # Two individually eligible files exceed the shared 32 MB budget together.
        write_jsonl(path, [{"type": "progress", "padding": "x" * 2048}] * 10000, mode="a")
        write_jsonl(path, [notification(_ago(90), task, f"toolu_reap{index}", "killed",
                                        LOW_MEMORY_SUMMARY)], mode="a")
        m.job(short, state="done", tempo="idle", created_ago=7200, mtime_ago=100,
              name=f"worker-{index}")
        paths.append(path)
    original = os.open
    full_reads = []

    def opened(path, flags, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_open_regular":
            return original(path, flags, *args, **kwargs)  # a bounded helper read, not the full read counted here
        if path in paths:
            full_reads.append(path)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opened)
    _hook(monkeypatch, capsys, m)
    assert full_reads == [paths[1] if first == "cached-own-stop" else paths[0]]
    assert sum(path.stat().st_size for path in full_reads) <= 32 << 20
    expected = {SHORT: ["b00000001"], "a1b2c3d5": ["b00000002"]}
    if first != "notice":
        del expected[SHORT]
    for _ in range(5):
        record = ap_state.read_cache(ap_state.live_store_path())["sessions"][live.session_key(m.main)]
        if record.get("worker_commands") == expected:
            break
        full_reads.clear()
        _hook(monkeypatch, capsys, m)
        assert len(full_reads) <= 1
        assert sum(path.stat().st_size for path in full_reads) <= 32 << 20
    assert record.get("worker_commands") == expected  # deferred candidates remain reachable


def test_a_notice_fallback_leaves_the_full_stall_read_for_the_next_call(
        tmp_path, monkeypatch, capsys):
    from agent_postmortem import status

    m = Manager(tmp_path)
    m.launched(ago=7200)
    _reaped_commands(m)
    stall_reads = []

    def stalled(*args, **kwargs):
        stall_reads.append(args[0])
        return status.STALL_UNKNOWN

    monkeypatch.setattr(status, "_job_stall", stalled)
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert stall_reads == []  # the fallback already consumed this call's one full worker read
    gate = json.loads(ap_state.read_private_bytes(hook_gate._gate_path(str(m.main))))
    assert gate["recheck_at"] > time.time()  # keep the existing working-worker recheck clock
    _hook(monkeypatch, capsys, m)
    assert len(stall_reads) == 1  # the ordinary rotating stall read resumes on the next check


@pytest.mark.parametrize("cut", ["last-brace", "before-memory", "early"])
def test_a_partial_reaper_notice_finishes_without_another_job_update(
        tmp_path, monkeypatch, capsys, cut):
    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=300)
    assert "finished" in _hook(monkeypatch, capsys, m)
    notice = json.dumps(entries[-1])
    boundary = {"last-brace": len(notice) - 1,
                "before-memory": notice.index("low on memory"), "early": 20}[cut]
    with path.open("a") as handle:
        handle.write(notice[:boundary])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=200)
    assert _hook(monkeypatch, capsys, m) == ""
    signature = workers.job_signature(workers.job_file(m.jobs, SHORT))
    gate = json.loads(ap_state.read_private_bytes(hook_gate._gate_path(str(m.main))))
    assert gate["pending"]
    assert gate["workers"][SHORT][:2] != signature
    with path.open("a") as handle:
        handle.write(notice[boundary:] + "\n")
    # Completing the transcript line is the only write between these two hook calls.
    assert "lost a background command" in _hook(monkeypatch, capsys, m)
    assert workers.job_signature(workers.job_file(m.jobs, SHORT)) == signature
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)


@pytest.mark.parametrize("cut", ["last-brace", "before-memory", "early"])
def test_an_unfinished_worker_line_expires_in_gate_and_full_notice_checks(tmp_path, cut):
    import os

    root = tmp_path / "projects"
    path = root / "synthetic" / "worker-session.jsonl"
    path.parent.mkdir(parents=True)
    notice = json.dumps(notification(_ago(1), "b00000001", "toolu_reap1", "killed",
                                     LOW_MEMORY_SUMMARY))
    boundary = {"last-brace": len(notice) - 1,
                "before-memory": notice.index("low on memory"), "early": 20}[cut]
    path.write_text(notice[:boundary])
    data = {"sessionId": "worker-session"}
    now = time.time()
    assert workers.reaped_notice_since(root, data, now - 7200, now=now)
    check = hooks_cli._WorkerCheck()
    assert hooks_cli.reaped_commands_since(root, data, 0, budget=check) == []
    assert check.reap_deferred == {"worker-session"}

    stamp = now - 600
    os.utime(path, (stamp, stamp))
    assert not workers.reaped_notice_since(root, data, now - 7200, now=now)
    check = hooks_cli._WorkerCheck()
    assert hooks_cli.reaped_commands_since(root, data, 0, budget=check) == []
    assert check.reap_deferred == set()


def test_an_expired_unfinished_worker_line_releases_the_job_signature(
        tmp_path, monkeypatch, capsys):
    import os

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=300)
    assert "finished" in _hook(monkeypatch, capsys, m)
    with path.open("a") as handle:
        handle.write(json.dumps(entries[-1])[:-1])
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=200)
    assert _hook(monkeypatch, capsys, m) == ""
    gate_path = hook_gate._gate_path(str(m.main))
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    signature = workers.job_signature(workers.job_file(m.jobs, SHORT))
    assert gate["pending"]
    assert gate["workers"][SHORT][:2] != signature

    stamp = time.time() - 600
    os.utime(path, (stamp, stamp))
    assert _hook(monkeypatch, capsys, m) == ""
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    assert gate["workers"][SHORT][:2] == signature
    # A full check may queue its send cursor once; the unchanged follow-up must settle.
    assert _hook(monkeypatch, capsys, m) == ""
    gate = json.loads(ap_state.read_private_bytes(gate_path))
    assert not gate["pending"]


def test_a_self_stopped_reaper_notice_with_busy_job_does_not_starve_a_stalled_sibling(
        tmp_path, monkeypatch, capsys):
    import os

    from agent_postmortem import live, status

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m, stopped=True)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    write_jsonl(path, [{"type": "progress", "padding": "x" * 2048}] * 160, mode="a")
    write_jsonl(path, entries[-1:], mode="a")
    assert b'"TaskStop"' not in path.read_bytes()[-(1 << 18):]
    sibling = "a1b2c3d5"
    m.launched(sibling, ago=7200, name="stalled-sibling")
    m.job(sibling, state="working", tempo="idle", created_ago=7200, mtime_ago=2400,
          name="stalled-sibling")
    sibling_path = m.main.parent / f"{sibling}-0000-4000-8000-000000000000.jsonl"
    write_jsonl(sibling_path, [{}])
    original = os.open
    full_reads = []
    stall_reads = []

    def opened(opened_path, flags, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_open_regular":
            return original(opened_path, flags, *args, **kwargs)  # a bounded helper read, not the full read counted here
        if opened_path == path:
            full_reads.append(path)
        return original(opened_path, flags, *args, **kwargs)

    def stalled(main, *args, **kwargs):
        stall_reads.append(main)
        assert main == sibling_path
        return {"idle_seconds": 2400, "waiting_on_stdin": 1}

    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(status, "_job_stall", stalled)
    texts = []
    for _ in range(2):
        # Every check sees a changed job, while the same self-stop notice remains in its tail.
        m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=1)
        texts.append(_hook(monkeypatch, capsys, m))
        assert "lost a background command" not in texts[-1]
    assert any(f"({sibling}) stalled:" in text for text in texts), texts
    assert stall_reads == [sibling_path]
    assert full_reads == [path]  # the first scan's stop facts survive the next job update
    saved = ap_state.read_cache(ap_state.live_store_path())
    assert str(path) not in saved.get("transcripts", {})  # no STALLED facts hid a repeated scan
    scan = saved["sessions"][live.session_key(m.main)]["worker_command_scans"][path.stem]
    assert scan["stopped"] == ["b00000001"]
    assert scan["checked"] == ["b00000001"]


def test_a_shrunken_self_stop_transcript_does_not_keep_starving_a_stalled_sibling(
        tmp_path, monkeypatch, capsys):
    import os

    from agent_postmortem import live, status

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m, stopped=True)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    write_jsonl(path, [{"type": "progress", "padding": "x" * 4096}] * 160, mode="a")
    write_jsonl(path, entries[-1:], mode="a")
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=1)
    assert "finished" in _hook(monkeypatch, capsys, m)
    old_info = path.stat()
    saved = ap_state.read_cache(ap_state.live_store_path())
    old_scan = saved["sessions"][live.session_key(m.main)]["worker_command_scans"][path.stem]
    assert old_scan["offset"] == old_info.st_size
    assert old_scan["stopped"] == ["b00000001"]

    _reaped_commands(m, stopped=True, tasks=(2,))  # truncate in place, with a different task
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    write_jsonl(path, [{"type": "progress", "padding": "x" * 2048}] * 160, mode="a")
    write_jsonl(path, entries[-1:], mode="a")
    assert path.stat().st_ino == old_info.st_ino
    assert path.stat().st_size < old_info.st_size
    assert b'"TaskStop"' not in path.read_bytes()[-(1 << 18):]
    sibling = "a1b2c3d5"
    m.launched(sibling, ago=7200, name="stalled-sibling")
    m.job(sibling, state="working", tempo="idle", created_ago=7200, mtime_ago=2400,
          name="stalled-sibling")
    sibling_path = m.main.parent / f"{sibling}-0000-4000-8000-000000000000.jsonl"
    write_jsonl(sibling_path, [{}])
    original = os.open
    full_reads = []

    def opened(opened_path, flags, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_open_regular":
            return original(opened_path, flags, *args, **kwargs)  # a bounded helper read, not the full read counted here
        if opened_path == path:
            full_reads.append(path)
        return original(opened_path, flags, *args, **kwargs)

    def stalled(main, *args, **kwargs):
        assert main == sibling_path
        return {"idle_seconds": 2400, "waiting_on_stdin": 1}

    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(status, "_job_stall", stalled)
    texts = []
    for _ in range(2):
        m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=1)
        texts.append(_hook(monkeypatch, capsys, m))
        assert "lost a background command" not in texts[-1]
    assert any(f"({sibling}) stalled:" in text for text in texts), texts
    assert full_reads == [path]
    saved = ap_state.read_cache(ap_state.live_store_path())
    scan = saved["sessions"][live.session_key(m.main)]["worker_command_scans"][path.stem]
    assert scan["offset"] == path.stat().st_size
    assert scan["stopped"] == ["b00000002"]  # discard facts from before the truncation
    assert scan["checked"] == ["b00000002"]


@pytest.mark.parametrize("growth", [0, 100], ids=["same-look", "later-look"])
def test_a_concurrent_worker_stop_scan_preserves_both_channels_positive_facts(
        tmp_path, monkeypatch, capsys, growth):
    from agent_postmortem import live

    m = Manager(tmp_path)
    m.launched(ago=7200)
    path = _reaped_commands(m, stopped=True)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    write_jsonl(path, entries[:-1])
    # Another channel can check a different notice from the same worker before delivery.
    write_jsonl(path, [tool_use(None, _ago(80), "toolu_stop2", "TaskStop",
                                 {"task_id": "b00000002"})], mode="a")
    write_jsonl(path, [{"type": "progress", "padding": "x" * 2048}] * 160, mode="a")
    write_jsonl(path, entries[-1:], mode="a")
    m.job(state="done", tempo="idle", created_ago=7200, mtime_ago=1)
    original = hooks_cli.reaped_commands_since

    def concurrent(*args, **kwargs):
        result = original(*args, **kwargs)
        scan = kwargs["budget"].reap_scans[path.stem]
        if growth:
            write_jsonl(path, [{"padding": "x" * growth}], mode="a")
        with ap_state.cache_transaction(ap_state.live_store_path()) as saved:
            record = saved.setdefault("sessions", {}).setdefault(live.session_key(m.main), {})
            record.setdefault("worker_command_scans", {})[path.stem] = {
                **scan, "offset": path.stat().st_size,
                "stopped": ["b00000002"], "checked": ["b00000002"],
            }
        return result

    monkeypatch.setattr(hooks_cli, "reaped_commands_since", concurrent)
    assert "lost a background command" not in _hook(monkeypatch, capsys, m)
    saved = ap_state.read_cache(ap_state.live_store_path())
    scan = saved["sessions"][live.session_key(m.main)]["worker_command_scans"][path.stem]
    assert scan["offset"] == path.stat().st_size
    assert scan["stopped"] == ["b00000001", "b00000002"]
    assert scan["checked"] == (["b00000001", "b00000002"] if not growth else ["b00000002"])
