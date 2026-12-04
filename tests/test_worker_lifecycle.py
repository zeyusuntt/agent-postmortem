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

import re
import shutil

import pytest
from live_helpers import tool_result, tool_use, user
from test_stop_watch import Life, _manager
from test_worker_notice import SHORT, Manager, _ago, _hook

from agent_postmortem import workers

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


def _worker_transcript(m: Manager, restarted_ago: float | None) -> None:
    """The worker's own transcript, where Claude Code writes its restart note as a meta entry."""
    from live_helpers import write_jsonl
    from test_live_session import SLUG

    entries = [user(None, _ago(300), "the task")]
    if restarted_ago is not None:
        note = user(None, _ago(restarted_ago), RESTART_TEXT)
        note["isMeta"] = True
        entries.append(note)
    write_jsonl(m.main.parent.parent / SLUG / f"{SHORT}-0000-4000-8000-000000000000.jsonl",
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
    assert re.search(r"exited unexpectedly 1[6-9]s ago", text), text  # the note's age, not 0 s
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
