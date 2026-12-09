"""`status --failed` says a command was ended by an outside signal and names the likely sender
(docs/DESIGN.md 4.14.4, 0.6.3): exit 143 or 137 with no self stop, no low-memory stop and no
runtime timeout, and a kill command on record in the 120 s before the end."""

import json
import os
from datetime import timedelta

import pytest
from live_helpers import FAKE_UUID, tool_result, tool_use, user, write_jsonl
from test_live_session import SLUG, T0
from test_status_commands import _command, _end, _task_stop

from agent_postmortem import commands, sender, status
from agent_postmortem.cli import main

END = T0 + timedelta(minutes=40)
DEAD = "codex exec --model x /tmp/review.md"


def _main(tmp_path, entries, *, command=DEAD, code=143, word="failed", started=T0):
    path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    use, result = _command(1, started, command)
    write_jsonl(path, [user(None, T0, "start"), use, result, *entries,
                       _end(1, END, word, f"failed with exit code {code}")])
    return path


def _kill_entry(at, command, n=1):
    return tool_use(None, at, f"toolu_k{n}", "Bash", {"command": command})


def _other(tmp_path, entries, slug="-home-user-other"):
    return write_jsonl(tmp_path / "projects" / slug / f"{FAKE_UUID}.jsonl", entries)


def _text(capsys, path, *flags):
    assert main(["status", str(path), "--failed", *flags]) == 0
    return capsys.readouterr().out


def _row_lines(text):
    return [line.strip() for line in text.splitlines()]


def test_pkill_in_another_session_is_named_with_its_age(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=12), 'pkill -f "codex exec"')])
    text = _text(capsys, path)
    assert "exit 143: ended by an outside SIGTERM" in text
    assert "likely sender: session s_" in text and "12s before the end" in text
    assert 'pkill -f "codex exec"' in text
    assert "this session" not in text.split("likely sender")[1]


def test_pkill_in_this_session_says_this_session(tmp_path, capsys):
    path = _main(tmp_path, [_kill_entry(T0 + timedelta(minutes=39, seconds=48),
                                        'echo go; pkill -f "codex exec"')])
    text = _text(capsys, path)
    assert "likely sender: this session, 12s before the end: pkill -f" in text


def test_killall_matches_a_segment_program(tmp_path, capsys):
    path = _main(tmp_path, [], command="cd /tmp && nohup timeout 600 /usr/bin/codex exec x")
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=3), "killall -9 codex")])
    text = _text(capsys, path)
    assert "likely sender: session s_" in text and "killall -9 codex" in text
    assert "SIGTERM" in text


def test_pkill_without_f_matches_program_name_not_arguments(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=3), "pkill review")])
    assert "no kill command on record matches it" in _text(capsys, path)


def test_exit_137_is_sigkill(tmp_path, capsys):
    path = _main(tmp_path, [], code=137, word="killed")
    assert "exit 137: ended by an outside SIGKILL" in _text(capsys, path)


def test_kill_outside_window_or_not_matching_is_not_named(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [
        _kill_entry(END - timedelta(seconds=300), 'pkill -f "codex exec"', 1),
        _kill_entry(END + timedelta(seconds=30), 'pkill -f "codex exec"', 2),
        _kill_entry(END - timedelta(seconds=5), "pkill -f nothing-here", 3),
        _kill_entry(END - timedelta(seconds=5), "kill 4242", 4),
    ])
    text = _text(capsys, path)
    assert "no kill command on record matches it" in text
    assert "likely sender" not in text and "4242" not in text


def test_closest_in_time_wins(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=40), "pkill -f codex", 1),
                      _kill_entry(END - timedelta(seconds=4), "pkill -f exec", 2)])
    text = _text(capsys, path)
    assert "4s before the end" in text and "pkill -f exec" in text


@pytest.mark.parametrize("code,word", [(124, "failed"), (1, "failed"), (None, "failed")])
def test_other_exit_codes_are_not_outside_signals(tmp_path, capsys, code, word):
    path = _main(tmp_path, [], code=code if code is not None else "x", word=word)
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), 'pkill -f "codex exec"')])
    text = _text(capsys, path)
    assert "outside" not in text and "no kill command" not in text


def test_self_stopped_143_is_not_an_outside_signal(tmp_path, capsys):
    use, result = _command(1, T0, DEAD)
    path = tmp_path / "projects" / SLUG / f"{FAKE_UUID}.jsonl"
    write_jsonl(path, [user(None, T0, "start"), use, result,
                       *_task_stop(1, END - timedelta(seconds=2)),
                       _end(1, END, "killed", "failed with exit code 143")])
    assert "outside" not in _text(capsys, path)


def test_low_memory_143_is_not_an_outside_signal(tmp_path, capsys):
    path = _main(tmp_path, [], word="killed")
    text = path.read_text().replace(
        "failed with exit code 143",
        "was stopped because the system is running low on memory (exit code 143)")
    path.write_text(text)
    out = _text(capsys, path)
    assert "(low memory)" in out and "outside" not in out


def test_the_runtime_timeout_is_not_an_outside_signal(tmp_path, capsys):
    path = _main(tmp_path, [])
    path.write_text(path.read_text().replace(
        "failed with exit code 143", "Command timed out after 10m 0s (exit code 143)"))
    assert "outside" not in _text(capsys, path)


def test_redaction_of_the_kill_command(tmp_path, capsys):
    path = _main(tmp_path, [], command="python /opt/secret/very-private/run.py")
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5),
                                  "pkill -f /opt/secret/very-private/run.py")])
    shared = _text(capsys, path)
    assert "likely sender" in shared and "very-private" not in shared
    assert "/opt/secret" not in shared
    raw = _text(capsys, path, "--raw")
    assert "pkill -f /opt/secret/very-private/run.py" in raw
    assert FAKE_UUID in raw.split("likely sender")[1]


def test_json_carries_the_signal_and_sender(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=12), 'pkill -f "codex exec"')])
    assert main(["status", str(path), "--failed", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["failed_commands"]
    assert row["signal"] == "SIGTERM"
    assert row["sender"]["before_seconds"] == 12 and row["sender"]["own"] is False
    assert "codex exec" in row["sender"]["command"]


def test_plain_status_hint_only_with_an_outside_signal(tmp_path, capsys):
    path = _main(tmp_path, [])
    assert main(["status", str(path)]) == 0
    out = capsys.readouterr().out
    assert "1 ended by an outside signal (status --failed names the sender)" in out
    assert "likely sender" not in out
    plain = _main(tmp_path / "b", [], code=1)
    assert main(["status", str(plain)]) == 0
    assert "outside signal" not in capsys.readouterr().out


def test_unreadable_and_non_json_lines_are_skipped(tmp_path, capsys):
    path = _main(tmp_path, [])
    bad = tmp_path / "projects" / "-home-user-bad" / f"{FAKE_UUID}.jsonl"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"kill {not json\n\xff\xfekill\n")
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), 'pkill -f "codex exec"')])
    assert "likely sender" in _text(capsys, path)


def test_classifier_and_matcher_units():
    assert status.outside_signal({"exit_code": 143, "end": "failed"}) == "SIGTERM"
    assert status.outside_signal({"exit_code": 137, "end": "stopped"}) is None
    assert status.outside_signal({"exit_code": 143, "end": "failed", "self_stopped": True}) is None


@pytest.mark.parametrize("command,code,word", [
    ("timeout -s KILL 1 sleep 3", 137, "killed"),
    ("timeout -k 30 1800 sleep 3", 137, "killed"),
    ("timeout --preserve-status 1 sleep 3", 143, "failed"),
])
def test_a_commands_own_deadline_is_not_an_outside_signal(tmp_path, capsys, command, code, word):
    path = _main(tmp_path, [], command=command, code=code, word=word)
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), "pkill -f sleep")])
    text = _text(capsys, path)
    assert f"exit {code}: its own deadline ended it: " in text
    assert "outside" not in text and "likely sender" not in text and "no kill command" not in text
    assert main(["status", str(path)]) == 0
    assert "outside signal" not in capsys.readouterr().out
    assert main(["status", str(path), "--failed", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["failed_commands"]
    assert "signal" not in row and "sender" not in row and row["own_deadline"] is True


def test_a_perl_alarm_ends_142_so_a_143_under_it_is_an_outside_signal():
    command = "perl -e 'alarm 60; exec @ARGV' sleep 3"
    for code in (143, 137):
        row = {"exit_code": code, "end": "failed", "command": command}
        assert status.own_deadline(row) is False
        assert status.outside_signal(row) is not None


def _own(command, code, run=None):
    row = {"exit_code": code, "end": "failed", "command": command}
    if run is not None:
        row.update(ts=1000.0, end_ts=1000.0 + run)
    return status.own_deadline(row)


@pytest.mark.parametrize("command,code,own", [
    ("timeout 1 sleep 3", 143, False),                       # an outside TERM: no preserve-status
    ("timeout 1 sleep 3", 137, False),                       # an outside KILL: no KILL signal
    ("timeout -s KILL 1 sleep 3", 137, True),
    ("timeout -s 9 1 sleep 3", 137, True),
    ("timeout -sKILL 1 sleep 3", 137, True),
    ("timeout --signal=KILL 1 sleep 3", 137, True),
    ("timeout --signal KILL 1 sleep 3", 137, True),
    ("timeout -s SIGKILL 1 sleep 3", 137, True),
    ("timeout -s KILL 1 sleep 3", 143, False),
    ("timeout -k 1 1 sh -c 'trap \"\" TERM; sleep 4'", 137, True),
    ("timeout --kill-after=1 1 sleep 3", 137, True),
    ("timeout --preserve-status 1 sleep 3", 143, True),
    ("timeout --preserve-status 1 sleep 3", 137, False),
    ("timeout --preserve-status -s TERM 1 sleep 3", 143, True),
    ("timeout --preserve-status -s KILL 1 sleep 3", 143, False),
    ("timeout 1800 codex exec x </dev/null", 143, False),
    ("nohup timeout -s KILL 1 sleep 3", 137, False),         # not wholly bounded as is_bounded reads it
])
def test_which_exit_code_a_timeout_makes_its_own(command, code, own):
    assert _own(command, code) is own


def test_a_kill_after_run_must_last_the_duration_and_a_plain_one_the_duration_less_a_second():
    assert _own("timeout -k 30 1800 cmd", 137, 60) is False
    assert _own("timeout -k 30 1800 cmd", 137, 1830) is True
    assert _own("timeout -s KILL 10 cmd", 137, 8.5) is False
    assert _own("timeout -s KILL 10 cmd", 137, 9) is True
    assert _own("timeout --preserve-status 2m cmd", 143, 30) is False
    assert _own("timeout --preserve-status 2m cmd", 143, 119) is True


@pytest.mark.parametrize("command,code,run,own", [
    ("timeout --preserve-status -k 5 30 cmd", 143, 29.98, True),   # -k delays only TERM then KILL
    ("timeout -s KILL -k 5 30 cmd", 137, 29.98, True),
    ("timeout -k 5 30 cmd", 137, 29.98, False),                    # TERM ignored, KILL after -k
    ("timeout -k 5 30 cmd", 137, 35, True),
])
def test_a_kill_after_needs_the_full_duration_only_for_a_137_by_a_non_kill_signal(
        command, code, run, own):
    assert _own(command, code, run) is own


def test_timeout_terms_read_the_wrappers_before_timeout_and_give_up_on_the_unknown():
    terms = commands.timeout_terms("nohup caffeinate -i timeout -k 5 -s KILL 2m cmd")
    assert terms is not None and terms.seconds == 120 and terms.kills and terms.kill_after
    assert commands.timeout_terms("timeout --odd 1 cmd") is None
    assert commands.timeout_terms("timeout 1 a; timeout 2 b") is None
    assert commands.timeout_terms("cmd") is None


def test_a_killed_timeout_worker_is_an_outside_signal_with_its_sender_named(tmp_path, capsys):
    command = "timeout 1800 codex exec x </dev/null"
    path = _main(tmp_path, [], command=command)
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), PKILL)])
    text = _text(capsys, path)
    assert "exit 143: ended by an outside SIGTERM" in text
    assert "likely sender: session s_" in text and "its own deadline" not in text


def test_a_run_shorter_than_its_kill_after_deadline_is_outside_the_rows_say_so(tmp_path, capsys):
    path = _main(tmp_path, [], command="timeout -k 30 1800 cmd", code=137, word="killed",
                 started=END - timedelta(seconds=60))
    assert "exit 137: ended by an outside SIGKILL" in _text(capsys, path)
    tmp_path = tmp_path / "again"  # another session store: the first read is cached by path
    path = _main(tmp_path, [], command="timeout -k 30 1800 cmd", code=137, word="killed",
                 started=END - timedelta(seconds=1830))
    assert "its own deadline ended it" in _text(capsys, path)


def test_an_unwrapped_command_ending_143_is_still_an_outside_signal(tmp_path, capsys):
    path = _main(tmp_path, [], command="codex exec x")
    assert "exit 143: ended by an outside SIGTERM" in _text(capsys, path)
    assert status.own_deadline({"exit_code": 143, "end": "failed", "command": "codex exec x"}) is False


def test_a_kill_before_the_dead_commands_launch_is_not_its_sender(tmp_path, capsys):
    # "kill the old one, relaunch": the pkill ran 10 s before the command it would match began
    path = _main(tmp_path, [_kill_entry(END - timedelta(seconds=100), PKILL)],
                 started=END - timedelta(seconds=90))
    text = _text(capsys, path)
    assert "exit 143: ended by an outside SIGTERM" in text
    assert "no kill command on record matches it" in text and "likely sender" not in text
    assert main(["status", str(path), "--failed", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["failed_commands"]
    assert row["sender"] is None and "launch_ts" not in row


def test_a_kill_written_before_the_launch_but_finished_after_it_is_named(tmp_path, capsys):
    # the tool_use waited (a permission prompt, the classifier) and its result came after the launch
    path = _main(tmp_path, [], started=END - timedelta(seconds=90))
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=100), PKILL),
                      tool_result(None, END - timedelta(seconds=1), "toolu_k1", "")])
    assert "likely sender: session s_" in _text(capsys, path)


def test_a_kill_whose_result_came_before_the_launch_is_not_named(tmp_path, capsys):
    path = _main(tmp_path, [], started=END - timedelta(seconds=90))
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=100), PKILL),
                      tool_result(None, END - timedelta(seconds=95), "toolu_k1", "")])
    text = _text(capsys, path)
    assert "no kill command on record matches it" in text and "likely sender" not in text


def test_a_kill_after_the_launch_is_still_named(tmp_path, capsys):
    path = _main(tmp_path, [_kill_entry(END - timedelta(seconds=80), PKILL)],
                 started=END - timedelta(seconds=90))
    assert "likely sender: this session, 80s before the end" in _text(capsys, path)


PKILL = 'pkill -f "codex exec"'


@pytest.mark.parametrize("reply", [
    "The user doesn't want to proceed with this tool use.",
    "Permission for this action was denied by the Claude Code auto mode classifier. x",
    "Permission to use Bash with command pkill -f codex has been denied.",
    "Security: pkill blocked in workspace",
    "PreToolUse:Bash hook blocking error from command: no pkill here",
    # the wording Claude Code 2.1.318 stores when a PreToolUse hook blocks a Bash call
    "PreToolUse:Bash hook error: gate-guard: pkill is not allowed here",
    "Error: PreToolUse:Bash hook error: gate-guard: pkill is not allowed here",
])
def test_a_kill_that_was_refused_or_blocked_is_not_the_sender(tmp_path, capsys, reply):
    path = _main(tmp_path, [])
    at = END - timedelta(seconds=10)
    _other(tmp_path, [_kill_entry(at, PKILL), tool_result(None, at, "toolu_k1", reply, True)])
    text = _text(capsys, path)
    assert "no kill command on record matches it" in text and "likely sender:" not in text


def test_a_line_that_is_not_an_object_among_the_results_does_not_stop_the_search(
        tmp_path, capsys):
    path = _main(tmp_path, [])
    other = _other(tmp_path, [_kill_entry(END - timedelta(seconds=10), PKILL)])
    with other.open("a") as handle:
        handle.write(json.dumps(["toolu_k1", "tool_result"]) + "\n")
    assert "likely sender: session s_" in _text(capsys, path)


def test_a_kill_that_ran_and_exited_non_zero_is_still_the_sender(tmp_path, capsys):
    path = _main(tmp_path, [])
    at = END - timedelta(seconds=10)
    _other(tmp_path, [_kill_entry(at, PKILL),
                      tool_result(None, at, "toolu_k1", "Exit code 1", True)])
    assert "likely sender: session s_" in _text(capsys, path)


def test_the_dead_commands_own_launch_is_not_its_sender(tmp_path, capsys):
    started = END - timedelta(seconds=60)
    path = _main(tmp_path, [], command=PKILL + "; codex exec x", started=started)
    assert "no kill command on record matches it" in _text(capsys, path)


def test_the_latest_kill_before_the_end_wins_over_a_closer_one_after(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=30), PKILL, 1),
                      _kill_entry(END + timedelta(seconds=2), PKILL, 2)])
    text = _text(capsys, path)
    assert "30s before the end" in text


def test_only_after_the_end_the_earliest_is_named_at_the_end(tmp_path, capsys):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END + timedelta(seconds=4), PKILL, 1),
                      _kill_entry(END + timedelta(seconds=1), 'pkill -f "codex"', 2)])
    text = _text(capsys, path)
    assert "likely sender: session s_" in text and "at the end: pkill -f \"codex\"" in text
    assert "0s before" not in text


# --- how the sender search reads pkill, killall and the dead command's wrappers (0.6.3) -------


def _kills(command):
    from pathlib import Path

    return sender._kills_of(command, 1.0, Path("/tmp/x.jsonl"))


def _hit(kill_command, dead):
    kills = _kills(kill_command)
    return bool(kills) and sender.likely_sender(kills, dead, 1.0) is not None


@pytest.mark.parametrize("kill,dead,expected", [
    ("pkill -n codex", "codex exec x", True),             # -n is newest, a flag
    ("pkill -o codex", "codex exec x", True),             # -o is oldest, a flag
    ("pkill --signal TERM codex", "codex exec x", True),
    ("pkill --signal=TERM codex", "codex exec x", True),
    ("pkill --signal KILL", "codex exec x", False),       # no pattern left: no kill to name
    ("pkill -i CODEX", "codex exec x", True),
    ("pkill CODEX", "codex exec x", False),
    ("pkill -x codex", "codex exec x", True),
    ("pkill -x code", "codex exec x", False),
    ("pkill -fx 'codex exec x'", "codex exec x", True),
    ("pkill -fx 'codex exec'", "codex exec x", False),
    ("sudo pkill codex", "codex exec x", True),
    ("sudo -u root pkill -9 codex", "codex exec x", True),
    ("sudo -g wheel -E pkill codex", "codex exec x", True),
    ("killall -u me codex", "codex exec x", True),
    ("killall -t ttys001 codex", "codex exec x", True),
    ("killall -c codex codex", "codex exec x", True),
    ("killall -s TERM codex", "codex exec x", True),
    ("killall -SIGTERM codex", "codex exec x", True),
    ("killall -s TERM", "codex exec x", False),
    ("killall -u codex", "codex exec x", False),          # codex is the user, no name given
])
def test_pkill_and_killall_options_are_read_as_the_tools_define_them(
        kill, dead, expected, monkeypatch):
    monkeypatch.setattr(sender.sys, "platform", "linux")  # killall -s is the signal value here
    assert _hit(kill, dead) is expected


@pytest.mark.parametrize("kill,dead,expected", [
    ("killall -s codex", "codex exec x", False),          # -s: print, send no signal
    ("killall -s TERM codex", "codex exec x", False),
    ("killall -ds codex", "codex exec x", False),
    ("killall -d codex", "codex exec x", False),          # -d: debug, send no signal
    ("killall -9 codex", "codex exec x", True),
    ("killall -c codex codex", "codex exec x", True),     # -c takes a name here
    ("killall -u me codex", "codex exec x", True),
    ("pkill nothing codex", "codex exec x", True),         # every pattern, not only the first
    ("pkill -f nothing 'codex exec'", "codex exec x", True),
    ("pkill nothing other", "codex exec x", False),
])
def test_on_macos_killall_s_and_d_send_nothing_and_pkill_reads_every_pattern(
        kill, dead, expected, monkeypatch):
    monkeypatch.setattr(sender.sys, "platform", "darwin")
    assert _hit(kill, dead) is expected


@pytest.mark.parametrize("kill,dead,expected", [
    ("killall -s TERM codex", "codex exec x", True),      # -s SIGNAL
    ("killall -d codex", "codex exec x", True),           # no such option there: an unknown flag
    ("pkill nothing codex", "codex exec x", False),       # only the first pattern
    ("pkill codex nothing", "codex exec x", True),
])
def test_on_linux_killall_s_is_the_signal_and_pkill_reads_the_first_pattern(
        kill, dead, expected, monkeypatch):
    monkeypatch.setattr(sender.sys, "platform", "linux")
    assert _hit(kill, dead) is expected


@pytest.mark.parametrize("platform,kill,expected", [
    ("darwin", "killall -I CODEX", False),    # asks for confirmation: no tty, nothing is sent
    ("darwin", "pkill -I CODEX", False),
    ("darwin", "killall -i codex", False),    # not an option there: "unknown signal i"
    ("darwin", "pkill -i CODEX", True),
    ("linux", "killall -I CODEX", True),
    ("linux", "pkill -i CODEX", True),
    ("linux", "killall -i codex", False),     # asks for confirmation
])
def test_the_case_options_of_pkill_and_killall_are_read_by_platform(
        platform, kill, expected, monkeypatch):
    monkeypatch.setattr(sender.sys, "platform", platform)
    assert _hit(kill, "codex exec x") is expected


@pytest.mark.parametrize("command,names", [
    ("timeout -k 30 -s KILL 1800 codex exec x", ["codex"]),
    ("timeout --kill-after=5 --signal TERM --preserve-status --foreground 60 codex", ["codex"]),
    ("timeout -v 60 codex", ["codex"]),
    ("nice -n 10 codex exec", ["codex"]),
    ("nice codex", ["codex"]),
    ("sudo -u me -g staff -E codex", ["codex"]),
    ("env -i -u HOME FOO=1 codex", ["codex"]),
    ("env FOO=1 BAR=2 codex", ["codex"]),
    ("caffeinate -i -t 3600 -w 123 codex", ["codex"]),
    ("caffeinate -dimsu codex", ["codex"]),
    ("nohup codex &", ["codex"]),
    ("time -p codex", ["codex"]),
    ("command codex", ["codex"]),
    ("nohup nice -n 5 timeout 900 codex exec; sleep 1", ["codex", "sleep"]),
])
def test_program_names_skip_each_wrappers_options_and_operands(command, names):
    assert sender.program_names(command) == names


# --- "no kill command on record matches it" means it was looked for (0.6.3) -------------------


def _unread_text(capsys, path):
    return " ".join(line for line in _text(capsys, path).splitlines() if "no kill command" in line)


def test_rows_the_search_skipped_get_no_sender_line(tmp_path, capsys):
    rows = [{"task_id": "b1", "signal": "SIGTERM", "end_ts": None, "command": DEAD},
            {"task_id": "b2", "signal": "SIGTERM", "end_ts": 5.0, "command": None}]
    status._senders(rows, tmp_path / "m.jsonl", tmp_path / "projects", tmp_path / "jobs")
    assert all("sender" not in row for row in rows)
    path = _main(tmp_path, [])
    lines = path.read_text().splitlines()
    last = json.loads(lines[-1])
    del last["timestamp"]  # an end the search cannot place in time
    path.write_text("\n".join([*lines[:-1], json.dumps(last)]) + "\n")
    text = _text(capsys, path)
    assert "exit 143: ended by an outside SIGTERM" in text
    assert "no kill command" not in text and "likely sender" not in text


def test_a_transcript_too_large_to_read_is_said(tmp_path, capsys, monkeypatch):
    path = _main(tmp_path, [])
    big = _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), PKILL)])
    monkeypatch.setattr(sender, "MAX_BYTES", big.stat().st_size - 1)
    own_size = path.stat().st_size
    assert own_size > big.stat().st_size  # the session's own transcript is over the limit too
    text = _unread_text(capsys, path)
    assert text.strip().endswith("no kill command on record matches it (2 transcripts were "
                                 "too large, too many or unreadable)"), text


def test_transcripts_beyond_the_newest_200_are_said_and_the_own_one_counts_within_them(
        tmp_path, capsys, monkeypatch):
    path = _main(tmp_path, [])
    for n in range(3):
        _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), "pkill nothing")],
               slug=f"-home-user-p{n}")
    monkeypatch.setattr(sender, "MAX_TRANSCRIPTS", 2)
    text = _unread_text(capsys, path)
    assert "(2 transcripts were too large, too many or unreadable)" in text, text


def test_one_unread_transcript_is_said_in_the_singular(tmp_path, capsys, monkeypatch):
    path = _main(tmp_path, [])
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), "pkill nothing")])
    monkeypatch.setattr(sender, "MAX_BYTES", path.stat().st_size - 1)
    text = _unread_text(capsys, path)
    assert "(1 transcript was too large, too many or unreadable)" in text, text


needs_user = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                reason="root reads a chmod 000 file")


@needs_user
def test_a_transcript_that_cannot_be_opened_is_said(tmp_path, capsys):
    path = _main(tmp_path, [])
    shut = _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), PKILL)])
    shut.chmod(0)
    try:
        text = _unread_text(capsys, path)
    finally:
        shut.chmod(0o600)
    assert text.strip().endswith("no kill command on record matches it (1 transcript was "
                                 "too large, too many or unreadable)"), text


@needs_user
def test_a_folder_that_cannot_be_listed_is_said(tmp_path, capsys):
    path = _main(tmp_path, [])
    folder = _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), PKILL)]).parent
    folder.chmod(0)
    try:
        text = _unread_text(capsys, path)
    finally:
        folder.chmod(0o700)
    assert "(1 transcript was too large, too many or unreadable)" in text, text


@needs_user
def test_a_projects_folder_that_cannot_be_listed_is_said(tmp_path, capsys):
    path = _main(tmp_path, [_kill_entry(END - timedelta(seconds=5), 'pkill nothing')])
    root = tmp_path / "projects"
    root.chmod(0o100)  # searchable, not listable: the session's own transcript is still read
    try:
        text = _unread_text(capsys, path)
        assert main(["status", str(path), "--failed", "--json"]) == 0
        row, = json.loads(capsys.readouterr().out)["failed_commands"]
    finally:
        root.chmod(0o700)
    assert "the projects folder could not be listed" in text, text
    assert "transcript" not in text.replace("projects folder", ""), text
    assert row["projects_unlisted"] is True and "unread_transcripts" not in row


def test_json_carries_the_unread_count(tmp_path, capsys, monkeypatch):
    path = _main(tmp_path, [])
    monkeypatch.setattr(sender, "MAX_BYTES", path.stat().st_size - 1)
    assert main(["status", str(path), "--failed", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["failed_commands"]
    assert row["sender"] is None and row["unread_transcripts"] == 1


# --- the sender line follows the disclosure rules of the failed row above it (0.6.3) -----------

SECRET = "/opt/secret/very-private/run.py"


def _named_sender(tmp_path):
    path = _main(tmp_path, [], command=f"python {SECRET}")
    _other(tmp_path, [_kill_entry(END - timedelta(seconds=5), f"pkill -f {SECRET}")])
    job = tmp_path / "jobs" / "c0ffee01"
    job.mkdir(parents=True)
    (job / "state.json").write_text(json.dumps({"name": "night-run", "sessionId": FAKE_UUID,
                                                "cwd": "/tmp/w"}))
    return path


def _sender_pair(capsys, path, *flags):
    text = [line.strip() for line in _text(capsys, path, *flags).splitlines()
            if "likely sender" in line]
    assert main(["status", str(path), "--failed", "--json", *flags]) == 0
    found = json.loads(capsys.readouterr().out)["failed_commands"][0]["sender"]
    return text[0], found


def test_the_sender_line_is_not_redacted_a_second_time_at_local(tmp_path, capsys):
    line, found = _sender_pair(capsys, _named_sender(tmp_path), "--local")
    assert SECRET in found["command"] and found["name"] == "night-run"
    assert f"pkill -f {SECRET}" in line
    assert f"session {found['session']}  night-run, 5s before the end: " in line


def test_the_sender_line_at_raw_names_the_session_id_and_the_name(tmp_path, capsys):
    line, found = _sender_pair(capsys, _named_sender(tmp_path), "--raw")
    assert f"pkill -f {SECRET}" in line and found["command"].endswith(SECRET)
    assert f"session {FAKE_UUID}  night-run, 5s before the end: " in line
    assert found["session_id"] == FAKE_UUID


def test_the_sender_line_at_the_default_level_hides_the_path_and_the_name(tmp_path, capsys):
    line, found = _sender_pair(capsys, _named_sender(tmp_path))
    assert "very-private" not in line and "very-private" not in found["command"]
    assert "night-run" not in line and "name" not in found and "session_id" not in found
    assert line.startswith(f"likely sender: session {found['session']}, 5s before the end: ")
