"""The per-call hook tells a background command that stopped writing (item 2 of the field report
2026-11-03 "no silent failures"; docs/DESIGN.md 4.14.5).

At the session's next tool call or prompt, a background command whose files have not changed for
30 minutes, or whose log ends in codex's "Reading additional input from stdin..." with nothing
since for 2 minutes, is told once, the way an interrupted subagent is. The field worker had no
subagent at all, which the gate used to answer without reading anything.

These tests run the real gate (`hooks_cli.dispatch("post-tool")`) on a shared frozen wall clock: transcript
times and file times are set relative to now. Synthetic data only: the fake session id, paths
under tmp_path.
"""

from __future__ import annotations

import io
import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from live_helpers import FAKE_UUID, notification, tool_result, tool_use, user, write_jsonl
from test_live_session import SLUG

from agent_postmortem import commands, hook_gate, hooks_cli, state

pytestmark = pytest.mark.usefixtures("frozen_wall_clock")

STDIN_LINE = "Reading additional input from stdin...\n"
TASK = "b00000001"
FIELD = 'codex exec --sandbox read-only "$(cat prompt.txt)" > review.md 2> review.log'


def _ago(seconds: float) -> datetime:
    return datetime.fromtimestamp(time.time(), timezone.utc) - timedelta(seconds=seconds)


class Worker:
    def __init__(self, tmp_path, launched_ago: float, command: str = FIELD):
        self.main = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
        self.cwd = tmp_path / "work"
        self.cwd.mkdir()
        self.task_output = tmp_path / "tasks" / f"{TASK}.output"
        self.task_output.parent.mkdir()
        self.task_output.touch()
        self.set_time(self.task_output, launched_ago)
        start = _ago(launched_ago + 60)
        at = _ago(launched_ago)
        text = (f"Command running in background with ID: {TASK}. Output is being written to: "
                f"{self.task_output}. You will be notified when it completes.")
        entries = [
            user(None, start, "start"),
            tool_use(None, at, "toolu_sh1", "Bash", {"command": command,
                                                     "run_in_background": True}),
            tool_result(None, at, "toolu_sh1", text, toolUseResult={"backgroundTaskId": TASK}),
        ]
        for entry in entries:
            entry["cwd"] = str(self.cwd)
        write_jsonl(self.main, entries)

    @staticmethod
    def set_time(path, ago: float) -> None:
        stamp = time.time() - ago
        os.utime(path, (stamp, stamp))

    def file(self, name: str, text: str, ago: float):
        path = self.cwd / name
        path.write_text(text, encoding="utf-8")
        self.set_time(path, ago)
        return path

    def payload(self) -> dict:
        return {"hook_event_name": "PostToolUse", "session_id": FAKE_UUID,
                "transcript_path": str(self.main), "tool_name": "Bash",
                "tool_input": {"command": "ls"}, "tool_response": {"stdout": ""}}


def _hook(monkeypatch, capsys, worker: Worker) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(worker.payload())))
    assert hooks_cli.dispatch("post-tool") == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def test_bare_script_on_path_does_not_read_a_quiet_cwd_collision(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=1900, command="work.sh arg")
    w.file("work.sh", "#!/bin/sh\n# postmortem: silent-wait\n", 1900)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    actual = binaries / "work.sh"
    actual.write_text("#!/bin/sh\nrun-work\n")
    actual.chmod(0o700)
    monkeypatch.setenv("PATH", str(binaries))
    text = _hook(monkeypatch, capsys, w)
    assert f"COMMAND {TASK}" in text and "has written nothing" in text, text


def test_the_field_command_waiting_on_stdin_is_told_at_the_next_call(tmp_path, monkeypatch,
                                                                      capsys):
    w = Worker(tmp_path, launched_ago=180)
    w.file("review.md", "", 180)
    w.file("review.log", STDIN_LINE, 178)
    text = _hook(monkeypatch, capsys, w)
    assert f"COMMAND {TASK}" in text and "waits on stdin" in text, text
    assert "TaskStop" in text and "</dev/null" in text
    assert len(text) <= 400


def test_a_command_silent_for_thirty_minutes_is_told(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=40 * 60, command="make long > build.log 2>&1")
    w.file("build.log", "step 1\n", 35 * 60)
    text = _hook(monkeypatch, capsys, w)
    assert f"COMMAND {TASK}" in text and "written nothing for 35m" in text, text


def test_a_command_that_still_writes_is_not_told(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=40 * 60, command="make long > build.log 2>&1")
    w.file("build.log", "step 9\n", 60)
    assert _hook(monkeypatch, capsys, w) == ""


def test_a_silent_command_is_told_once(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=180)
    w.file("review.md", "", 180)
    w.file("review.log", STDIN_LINE, 178)
    assert "COMMAND" in _hook(monkeypatch, capsys, w)
    assert _hook(monkeypatch, capsys, w) == ""
    assert _hook(monkeypatch, capsys, w) == ""


def test_the_gate_opens_again_when_a_command_can_have_gone_silent(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=60)
    out = w.file("review.md", "", 60)
    log = w.file("review.log", STDIN_LINE, 58)
    assert _hook(monkeypatch, capsys, w) == ""  # 58 s: not yet a wait on stdin
    gate_path = hook_gate._gate_path(str(w.main))
    gate = json.loads(state.read_private_bytes(gate_path))
    assert gate["recheck_at"] == time.time() - 58 + 120
    # two minutes pass: every file ages, and the gate's recheck time is due
    for path, ago in ((w.task_output, 180), (out, 180), (log, 178)):
        w.set_time(path, ago)
    gate["recheck_at"] = time.time() - 1
    state.write_private_bytes(gate_path, json.dumps(gate).encode())
    text = _hook(monkeypatch, capsys, w)
    assert "waits on stdin" in text, text


def test_a_session_with_no_subagent_and_no_background_command_writes_nothing(tmp_path,
                                                                           monkeypatch, capsys):
    main = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    write_jsonl(main, [user(None, _ago(60), "start")])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "hook_event_name": "PostToolUse", "session_id": FAKE_UUID, "transcript_path": str(main),
        "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": {}})))
    assert hooks_cli.dispatch("post-tool") == 0
    assert capsys.readouterr().out == ""
    assert not hook_gate._gate_path(str(main)).exists()


# --- further cases ------------------------------------------------------------------------------


def _two_silent(tmp_path):
    w = Worker(tmp_path, launched_ago=180)
    w.file("review.md", "", 180)
    w.file("review.log", STDIN_LINE, 178)
    second = tmp_path / "tasks" / "b00000002.output"
    second.touch()
    Worker.set_time(second, 40 * 60)
    text = (f"Command running in background with ID: b00000002. Output is being written to: "
            f"{second}. You will be notified when it completes.")
    at = _ago(40 * 60)
    entries = [tool_use(None, at, "toolu_sh2", "Bash", {"command": "wait-for-it",
                                                        "run_in_background": True}),
               tool_result(None, at, "toolu_sh2", text,
                           toolUseResult={"backgroundTaskId": "b00000002"})]
    for entry in entries:
        entry["cwd"] = str(w.cwd)
    write_jsonl(w.main, entries, mode="a")
    return w


def test_every_silent_command_is_named_at_some_call(tmp_path, monkeypatch, capsys):
    w = _two_silent(tmp_path)
    named = set()
    for _ in range(3):
        text = _hook(monkeypatch, capsys, w)
        assert len(text) <= 400
        named |= {task for task in ("b00000001", "b00000002") if f"COMMAND {task}" in text}
    assert named == {"b00000001", "b00000002"}


def test_a_command_whose_files_cannot_be_inspected_is_checked_again(monkeypatch):
    from agent_postmortem import stalls
    shell = {"ts": time.time() - 40 * 60, "outputs": ["/nonexistent/dir/out.log"]}
    state = stalls.command_state("b00000001", shell, time.time())
    assert state["silent"] is False and state["recheck_seconds"] is not None


def test_endings_and_commands_together_stay_within_400_characters():
    # the largest endings message the budget leaves when commands wait (400 less the reserve)
    endings = "KILL   " + "x" * (hooks_cli._HOOK_BUDGET - hooks_cli._COMMAND_RESERVE - 7)
    commands = [{"task_id": f"b0000000{n}", "launched_seconds": 2400, "silent_seconds": 2100,
                 "waiting_on_stdin": False} for n in range(1, 4)]
    text, shown = hooks_cli._with_commands(endings, commands)
    assert len(text) <= 400
    assert shown < len(commands) and "more: agent-postmortem status" in text


# --- further cases ------------------------------------------------------------------------------


def test_a_command_dropped_while_claiming_is_not_recorded(tmp_path, monkeypatch, capsys):
    # another channel wins an ending between the check and its delivery; the endings left re-render
    # longer and the command no longer fits: its key must stay unclaimed, to be told at a later call
    from agent_postmortem import live

    w = Worker(tmp_path, launched_ago=40 * 60, command="make long > build.log 2>&1")
    w.file("build.log", "step 1\n", 35 * 60)
    real = hooks_cli._with_commands
    calls = []

    def squeezed(endings, commands, more=0):
        calls.append(len(commands))
        if len(calls) == 2:  # inside the claim: as if the endings left took the room
            return real("x" * 390, commands, more)
        return real(endings, commands, more)

    monkeypatch.setattr(hooks_cli, "_with_commands", squeezed)
    text = _hook(monkeypatch, capsys, w)
    assert "COMMAND" not in text
    assert "cmd:b00000001:silent" not in live.delivered_keys(w.main)
    monkeypatch.setattr(hooks_cli, "_with_commands", real)
    assert "COMMAND b00000001" in _hook(monkeypatch, capsys, w)


def test_an_output_that_cannot_be_read_is_checked_again(tmp_path, monkeypatch):
    from agent_postmortem import stalls
    log = tmp_path / "build.log"
    log.write_text("step 1\n")
    stamp = time.time() - 60
    os.utime(log, (stamp, stamp))
    real_open = os.open

    def denied(path, *args, **kwargs):
        if os.fspath(path) == str(log):
            raise PermissionError("no read")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    shell = {"ts": time.time() - 40 * 60, "outputs": [str(log)]}
    state = stalls.command_state("b00000001", shell, time.time())
    assert state["recheck_seconds"] == 60.0
    assert state["silent_seconds"] is None


# --- a command that ends in `tail` shows nothing until it ends ----------


TAILED = "render-the-video --long 2>&1 | tail -n 20"


def test_the_field_command_is_told_softly_and_once(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=1900, command=TAILED)
    text = _hook(monkeypatch, capsys, w)
    assert "ends in `tail`, which prints only when it ends, so that may be fine" in text, text
    assert "has written nothing" not in text and f"TaskStop {TASK}" in text, text
    assert "its output in a file" in text, text
    assert _hook(monkeypatch, capsys, w) == ""


def test_a_file_it_can_watch_still_means_silence(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=1900, command="render-the-video > r.log | tail -5")
    w.file("r.log", "", 1900)
    text = _hook(monkeypatch, capsys, w)
    assert "has written nothing" in text and "may be fine" not in text, text


def test_the_soft_line_stays_within_the_budget():
    from agent_postmortem.hooks_cli import _HOOK_BUDGET, _command_line

    line = _command_line({"task_id": "b0000000000000001", "launched_seconds": 360000,
                          "silent_seconds": 360000, "end_only": "tail"})
    assert len(line) < _HOOK_BUDGET - 100, line


@pytest.mark.parametrize(
    "command,word",
    [
        pytest.param("x | tail", "tail", id="tail"),
        pytest.param("x | tail -5", "tail", id="tail -N"),
        pytest.param("x | tail -n 5", "tail", id="tail -n N"),
        pytest.param("x | tail -n5", "tail", id="tail -nN"),
        pytest.param("x | tail -c 100", "tail", id="tail -c N"),
        pytest.param("x | tail --lines=5", "tail", id="tail --lines="),
        pytest.param("x | /usr/bin/tail -5", "tail", id="by path"),
        pytest.param("x |& tail -5", "tail", id="both streams"),
        pytest.param("x 2>&1 | tail -5", "tail", id="stderr merged"),
        pytest.param("cd /tmp/w && x 2>&1 | tail -20", "tail", id="after a cd"),
        pytest.param('run "$(cat prompt)" | tail -20', "tail", id="a substitution upstream"),
        pytest.param('x | tail -5; echo "exit $?"', "tail", id="then a report of the exit"),
        pytest.param("x | tail -5\n", "tail", id="a final newline"),
        pytest.param("x | a | tail -5", "tail", id="three stages"),
        pytest.param("x | sort -u", "sort", id="sort"),
        pytest.param("x | wc -l", "wc", id="wc"),
        pytest.param("x | tac", "tac", id="tac"),
        pytest.param("x | sort -k2 -rn", "sort", id="sort with flags"),
        pytest.param("x | tail -n +1", None, id="tail -n +N streams"),
        pytest.param("x | tail -c +1", None, id="tail -c +N streams"),
        pytest.param("x | tail -n+1", None, id="tail -n+N streams"),
        pytest.param("x | tail +1", None, id="tail +N streams"),
        pytest.param("x | sort -m", None, id="sort -m streams"),
        pytest.param("x | sort --merge", None, id="sort --merge streams"),
        pytest.param("x | sort -um", None, id="a cluster with m"),
        pytest.param("x | wc -l done.txt", None, id="wc of a file, not the pipe"),
        pytest.param("x | sort done.txt", None, id="sort of a file, not the pipe"),
        pytest.param("x | tac done.txt", None, id="tac of a file, not the pipe"),
        pytest.param("x | sort --files0-from=names", None, id="sort reading a list of files"),
        pytest.param("x | wc --files0-from=names", None, id="wc reading a list of files"),
        pytest.param('true | tail -5; echo "$(cat)"', None, id="a substitution after it can hang"),
        pytest.param("true | tail -5; echo `cat`", None, id="the older spelling"),
        pytest.param("x | tail -5 & echo started", None, id="the pipe backgrounded"),
        pytest.param("x | tail -5 && echo done", "tail", id="then a word of success"),
        pytest.param("x | tail -f", None, id="tail -f follows"),
        pytest.param("x | tail -F", None, id="tail -F follows"),
        pytest.param("x | tail -fn5", None, id="a cluster with f"),
        pytest.param("x | tail --follow", None, id="tail --follow"),
        pytest.param("x | tail other.log", None, id="tail of a file, not the pipe"),
        pytest.param("x | tail -n", None, id="no count"),
        pytest.param("tail -5 out.log", None, id="no pipe"),
        pytest.param("x | head -5", None, id="head prints at once"),
        pytest.param("x | grep y", None, id="grep prints as it goes"),
        pytest.param("x | tail -5; y", None, id="another command after it"),
        pytest.param("x | tail -5 && y", None, id="another command after it, joined"),
        pytest.param("x | tail -5 > out", None, id="its own redirect"),
        pytest.param("x | tail -5 &", None, id="backgrounded by the shell"),
        pytest.param("x | tee log", None, id="tee prints as it goes"),
        pytest.param("", None, id="nothing"),
    ],
)
def test_which_commands_write_only_at_their_end(command, word):
    assert commands.writes_only_at_its_end(command) == word


# --- a deliberate wait (field case: a wait until a set time, and a deadline with a report after it) -


def test_a_command_that_starts_by_sleeping_is_not_silent_while_it_sleeps(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=1900, command='sleep 27000; echo "deadline"; tail -2 out.log')
    assert _hook(monkeypatch, capsys, w) == ""


def test_past_its_sleep_the_usual_mark_runs_from_the_end_of_it(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=900 + 1900, command="sleep 900; run-the-phase")
    text = _hook(monkeypatch, capsys, w)
    assert "COMMAND" in text and "has written nothing for 31m" in text, text


def test_just_past_its_sleep_nothing_is_said_yet(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=900 + 600, command="sleep 900; run-the-phase")
    assert _hook(monkeypatch, capsys, w) == ""


def test_the_stdin_rule_still_speaks_during_a_sleep(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=180, command=f"sleep 9000; {FIELD}")
    w.file("review.md", "", 180)
    w.file("review.log", STDIN_LINE, 178)
    assert "waits on stdin" in _hook(monkeypatch, capsys, w)


def test_the_plain_line_says_it_may_be_waiting_on_purpose(tmp_path, monkeypatch, capsys):
    """A wait inside a script looks the same from here: following the old words would have killed a
    queued paid phase."""
    w = Worker(tmp_path, launched_ago=1900, command="caffeinate -i ./wait-then-run.sh")
    text = _hook(monkeypatch, capsys, w)
    assert "may be waiting on purpose" in text and "look at what it is first" in text, text
    assert len(text) < 400, text


@pytest.mark.parametrize(
    "command,seconds",
    [
        pytest.param("sleep 900", 900, id="alone"),
        pytest.param('sleep 900; echo "done"', 900, id="then a word"),
        pytest.param("sleep 900 && run-it", 900, id="and then a command"),
        pytest.param("sleep 900\nrun-it", 900, id="on its own line"),
        pytest.param("sleep 5m; x", 300, id="minutes"),
        pytest.param("sleep 2h; x", 7200, id="hours"),
        pytest.param("sleep 1d; x", 86400, id="days"),
        pytest.param("sleep 1.5; x", 1.5, id="a fraction"),
        pytest.param("/bin/sleep 900; x", 900, id="by path"),
        pytest.param("caffeinate -i sleep 900; x", 900, id="kept awake"),
        pytest.param("caffeinate -dim sleep 900; x", 900, id="kept awake with more flags"),
        pytest.param("x; sleep 900", None, id="not first"),
        pytest.param("sleep $N; x", None, id="not a number it can read"),
        pytest.param("sleep 900 > log; x", None, id="a redirect on it"),
        pytest.param("sleep 900 | x", None, id="piped"),
        pytest.param("sleep 900 || x", None, id="the next runs only if it fails"),
        pytest.param("sleep 900 & x", None, id="backgrounded by the shell"),
        pytest.param("sleep 0; x", None, id="no time at all"),
        pytest.param("sleep 1 2; x", None, id="two words"),
        pytest.param("caffeinate -i ./wait.sh", None, id="a script"),
        pytest.param("caffeinate -t 60 sleep 900", None, id="caffeinate's own timer"),
        pytest.param("caffeinate -it 600; make", 600, id="caffeinate's own timer first"),
        pytest.param("caffeinate -s -i -t 43200 && make", 43200, id="its timer, flags apart"),
        pytest.param("caffeinate -t600 ./build.sh", None, id="timer then a command word"),
        pytest.param("caffeinate -t 0; make", None, id="timer of zero"),
        pytest.param("", None, id="nothing"),
    ],
)
def test_how_long_a_command_sleeps_first(command, seconds):
    assert commands.leading_sleep_seconds(command) == seconds


@pytest.mark.parametrize("command,timer", [("caffeinate -i sleep 900", True),
                                           ('caffeinate -i sleep 900; echo "x"', True),
                                           ("caffeinate -i ./wait.sh", False)])
def test_a_timer_kept_awake_is_a_timer(command, timer):
    assert commands.is_timer(command) is timer


def test_a_final_semicolon_does_not_hide_a_sleep():
    assert commands.leading_sleep_seconds("sleep 900; run-it;") == 900


SLEEP_LOOP = 'END=9999999999\nwhile [ $(date +%s) -lt $END ]; do sleep 30; done\nrun-work\n'
WAIT_WORDS = ("but it is built to wait (a loop that sleeps), so that may be fine. If what it "
              "waits for should have happened by now, look at it before stopping it")


def test_zsh_script_marker_suppresses_the_wait_warning(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, 1900, "zsh -f work.sh")
    w.file("work.sh", "#!/bin/zsh\n# postmortem: silent-wait\n" + SLEEP_LOOP, 1900)
    assert _hook(monkeypatch, capsys, w) == ""


def test_zsh_script_sleep_loop_gets_wait_words_once(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, 1900, "zsh -f work.sh")
    w.file("work.sh", "#!/bin/zsh\n" + SLEEP_LOOP, 1900)
    text = _hook(monkeypatch, capsys, w)
    assert WAIT_WORDS in text, text
    assert f"TaskStop {TASK}" in text and len(text) <= 400
    assert _hook(monkeypatch, capsys, w) == ""


def test_extensionless_shebang_script_uses_first_program_not_script_argument(tmp_path, monkeypatch,
                                                                          capsys):
    w = Worker(tmp_path, 1900, f"{tmp_path}/work/bin/heavy tools/job_a.sh > log 2>&1")
    (w.cwd / "bin").mkdir()
    (w.cwd / "tools").mkdir()
    w.file("bin/heavy", "#!/usr/bin/env bash\nwhile slots-full; do sleep 5; done\nrun-work\n", 1900)
    w.file("tools/job_a.sh", "# postmortem: silent-wait\n", 1900)
    w.file("log", "", 1900)
    text = _hook(monkeypatch, capsys, w)
    assert WAIT_WORDS in text, text


@pytest.mark.parametrize("command", ["caffeinate", "caffeinate -dims"])
def test_bare_caffeinate_gets_wait_words_once(tmp_path, monkeypatch, capsys, command):
    w = Worker(tmp_path, 1900, command)
    text = _hook(monkeypatch, capsys, w)
    assert "but it is built to wait (caffeinate), so that may be fine" in text, text
    assert f"TaskStop {TASK}" in text and len(text) <= 400
    assert _hook(monkeypatch, capsys, w) == ""


@pytest.mark.parametrize("command", ["while ready; do sleep 5; done",
                                       "until ready; do\n/bin/sleep 5\ndone",
                                       "while ready; do sleep 5; done | tail -5"])
def test_command_line_sleep_loop_gets_wait_words(tmp_path, monkeypatch, capsys, command):
    # Loops make call redirects unwatchable today. Check the parsed wait fact and render it
    # against a watchable task file so this doesn't change that existing policy.
    from agent_postmortem import live, stalls
    facts = live.MainFacts()
    facts._bash_call("toolu_sh1", {"command": command}, str(tmp_path), time.time() - 1900)
    call = facts.pending_bash["toolu_sh1"]
    assert call.get("waits") == "a loop that sleeps"
    output = tmp_path / "output"
    output.touch()
    Worker.set_time(output, 1900)
    shell = {**call, "outputs": [str(output)]}
    result = stalls.command_state(TASK, shell, time.time())
    assert WAIT_WORDS in hooks_cli._command_line(result)


@pytest.mark.parametrize("body", ['echo "while x; do sleep 5; done"\n',
                                    "# while x; do sleep 5; done\nrun-work\n",
                                    "while sleep 5; do run-work; done\n",
                                    "sleep 5\nrun-work\n",
                                    "cat <<'END'\nwhile x; do sleep 5; done\nEND\n"])
def test_sleep_loop_mentions_do_not_change_plain_script_words(tmp_path, monkeypatch, capsys, body):
    w = Worker(tmp_path, 1900, "./work.sh")
    w.file("work.sh", "#!/bin/bash\n" + body, 1900)
    text = _hook(monkeypatch, capsys, w)
    assert "may be waiting on purpose" in text, text
    assert "built to wait" not in text


def test_caffeinate_wrapped_timer_stays_quiet(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, 1900, "caffeinate -i sleep 10")
    assert commands.is_timer("caffeinate -i sleep 10")
    assert _hook(monkeypatch, capsys, w) == ""


def test_wait_words_do_not_override_stdin(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, 1900, "./work.sh")
    w.file("work.sh", "#!/bin/bash\n" + SLEEP_LOOP, 1900)
    w.file("unused", "", 1900)
    w.task_output.write_text(STDIN_LINE, encoding="utf-8")
    w.set_time(w.task_output, 1900)
    assert "waits on stdin" in _hook(monkeypatch, capsys, w)


@pytest.mark.parametrize("command", ["caffeinate -w123", "caffeinate -it 7200 -w123"])
def test_bare_caffeinate_attached_and_bundled_values_get_wait_words_once(tmp_path, monkeypatch,
                                                                        capsys, command):
    w = Worker(tmp_path, 1900, command)
    text = _hook(monkeypatch, capsys, w)
    assert "built to wait (caffeinate), so that may be fine" in text, text
    assert _hook(monkeypatch, capsys, w) == ""


@pytest.mark.parametrize("command,seconds", [
    ("caffeinate -s -i -t 43200", 43200), ("caffeinate -i -t7200", 7200),
    ("caffeinate -dimst7200", 7200), ("caffeinate -it 600", 600), ("/usr/bin/caffeinate -t 5", 5)])
def test_caffeinate_with_a_timer_is_a_timer(command, seconds):
    assert commands.is_timer(command) and commands.quiet_by_design(command)
    assert commands.is_timer(command + "; echo done")
    assert commands.leading_sleep_seconds(command + "; make") == seconds


@pytest.mark.parametrize("command", ["caffeinate -t 0", "caffeinate -w 123", "caffeinate -t abc",
                                       "caffeinate -x -t 5", "caffeinate -t 5 -w 9", "caffeinate",
                                       "caffeinate -i", "caffeinate -t", "caffeinate -t 5 run-it",
                                       "caffeinate -t 1.5"])
def test_caffeinate_without_a_usable_timer_is_no_timer(command):
    assert not commands.is_timer(command) and not commands.quiet_by_design(command)
    assert commands.leading_sleep_seconds(command + "; make") is None


@pytest.mark.parametrize("command", ["caffeinate -i -t7200 sleep 10", "caffeinate -w123 run-work",
                                       "caffeinate -it 7200 run-work", "caffeinate -t",
                                       "caffeinate -tfoo", "caffeinate -w$PID"])
def test_caffeinate_option_values_do_not_hide_a_wrapped_command(command):
    assert commands.designed_wait(command) is None


def test_redirected_perl_codex_field_command_has_no_stdin_or_silent_notice(tmp_path,
                                                                         monkeypatch, capsys):
    from test_stalls import SAFE_FIELD
    w = Worker(tmp_path, launched_ago=180, command=SAFE_FIELD)
    w.file("run.err", STDIN_LINE, 178)
    w.file("run.jsonl", '{"progress": 1}\n', 150)
    assert _hook(monkeypatch, capsys, w) == ""


@pytest.mark.parametrize("case", ["unknown", "missing", "nonregular", "unreadable"])
def test_hook_never_calls_uninspectable_outputs_a_stdin_wait(tmp_path, monkeypatch, capsys, case):
    from agent_postmortem import stalls
    command = "codex exec x > review.md 2> review.log"
    if case == "unknown":
        command += " 1> /dev/null"
    w = Worker(tmp_path, launched_ago=180, command=command)
    w.file("review.log", STDIN_LINE, 178)
    if case == "nonregular":
        (w.cwd / "review.md").mkdir()
    elif case in ("unknown", "unreadable"):
        output = w.file("review.md", "progress\n", 180)
        if case == "unreadable":
            real_tail = stalls._last_line
            monkeypatch.setattr(stalls, "_last_line", lambda path, size:
                                stalls._UNREADABLE if path == str(output)
                                else real_tail(path, size))
    assert _hook(monkeypatch, capsys, w) == ""


@pytest.mark.parametrize("early", [False, True], ids=["known-command", "before-launch-result"])
@pytest.mark.parametrize("carrier", ["user", "queue-operation", "attachment"])
def test_command_memory_reason_survives_cache_without_keeping_summary(early, carrier):
    from agent_postmortem import live

    at = _ago(90)
    summary = ('Background command "private synthetic command" was stopped because the system '
               'is running low on memory. private synthetic output')
    notice = notification(at, TASK, "toolu_sh1", "killed", summary)
    text = notice["message"]["content"]
    if carrier == "queue-operation":
        notice = {"type": carrier, "operation": "enqueue", "content": text,
                  "timestamp": notice["timestamp"]}
    elif carrier == "attachment":
        notice = {"type": carrier, "attachment": {"type": "queued_command",
                  "commandMode": "task-notification", "prompt": text},
                  "timestamp": notice["timestamp"]}
    launch = tool_result(None, _ago(180), "toolu_sh1", "backgrounded",
                         toolUseResult={"backgroundTaskId": TASK})
    facts = live.MainFacts()
    facts.update([notice] if early else [launch, notice])
    cached = json.loads(json.dumps(facts.to_dict()))
    assert "private synthetic" not in json.dumps(cached)
    facts = live.MainFacts.from_dict(cached)
    if early:
        facts.update([launch])
    shell = facts.shells[TASK]
    assert shell["end"] == "killed"
    assert shell.get("low_memory") is True
    assert shell.get("end_ts") == pytest.approx(at.timestamp(), abs=1)


def test_a_sessions_own_reaped_command_adds_no_end_notice(tmp_path, monkeypatch, capsys):
    w = Worker(tmp_path, launched_ago=1900)
    notice = notification(_ago(90), TASK, "toolu_sh1", "killed",
                          "Background command was stopped because the system is running low on memory")
    write_jsonl(w.main, [notice], mode="a")
    assert _hook(monkeypatch, capsys, w) == ""
    assert _hook(monkeypatch, capsys, w) == ""


@pytest.mark.parametrize("early", [False, True], ids=["known-command", "before-launch-result"])
def test_a_delayed_command_notice_copy_preserves_the_original_end_time(early):
    from agent_postmortem import live

    ended, copied = _ago(1800), _ago(10)
    summary = "Background command was stopped because the system is running low on memory"
    copy = notification(copied, TASK, "toolu_sh1", "killed", summary)
    queued = {"type": "queue-operation", "operation": "enqueue",
              "timestamp": notification(ended, TASK, "toolu_sh1", "killed", summary)["timestamp"],
              "content": copy["message"]["content"]}
    launch = tool_result(None, _ago(3600), "toolu_sh1", "backgrounded",
                         toolUseResult={"backgroundTaskId": TASK})
    facts = live.MainFacts()
    facts.update([queued] if early else [launch, queued])
    facts = live.MainFacts.from_dict(json.loads(json.dumps(facts.to_dict())))
    facts.update([copy])
    if early:
        facts = live.MainFacts.from_dict(json.loads(json.dumps(facts.to_dict())))
        facts.update([launch])
    assert facts.shells[TASK]["end_ts"] == pytest.approx(ended.timestamp(), abs=1)
    # A genuinely different end still replaces the fixed facts and timestamp.
    revised = notification(copied, TASK, "toolu_sh1", "failed", "A different native end")
    facts.update([revised])
    assert facts.shells[TASK]["end"] == "failed"
    assert facts.shells[TASK]["low_memory"] is False
    assert facts.shells[TASK]["end_ts"] == pytest.approx(copied.timestamp(), abs=1)


@pytest.mark.parametrize("command", [
    "ssh -N -o ExitOnForwardFailure=yes -L 8080:localhost:80 host", "ssh -fN host",
    "ssh -NT -L 8080:localhost:80 host", "ssh -fNT host", "autossh -M 0 -N -L 1:a:2 host",
    "caffeinate -i ssh -N host", "nohup ssh -N host", "/usr/bin/ssh -N -p 22 user@host",
    "ssh -N -oStrictHostKeyChecking=no host", "ssh -N host > /tmp/t.log 2>&1",
    "ssh -N -- host", "ssh -N host ls", "nohup caffeinate -s ssh -N host"])
def test_an_ssh_tunnel_is_quiet_by_design(command):
    assert commands.quiet_by_design(command) is True


@pytest.mark.parametrize("command", [
    "ssh host", "ssh -o N host", "ssh -L N host", "ssh host -N", "ssh -oN host", "ssh -LN host",
    "ssh -i key host", "ssh -N host; echo done", "scp -N a b", "ssh", "ssh -N $H",
    "echo ssh -N host", "autossh -N host && x", "ssh -M host", "caffeinate -i ssh host",
    "ssh -N host | tee x", "ssh -N", "ssh -- -N host"])
def test_other_ssh_commands_are_not_quiet_by_design(command):
    assert commands.quiet_by_design(command) is False
