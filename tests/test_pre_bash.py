"""`hook pre-bash` warns before a background `codex exec` with no stdin redirect runs (item 5 of
the field report 2026-11-03 "no silent failures"; docs/DESIGN.md 4.14.5).

A warning beside the call, never a deny: over 30 days on the reference machine, 276 foreground
and 51 of 60 background `codex exec` runs with no redirect finished, and one background run hung
26 hours on the stdin nobody closed.

Synthetic commands only.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_postmortem import entry

SRC = Path(__file__).resolve().parent.parent / "src"
FIELD = ('cd /tmp/w; cat > p.txt <<\'EOF\'\nreview this\nEOF\n'
         'codex exec --sandbox read-only "$(cat p.txt)" > review.md 2> review.log; echo "exit=$?"')


def _pre(monkeypatch, capsys, command, *, background=True, tool="Bash", **extra) -> str:
    tool_input = {"command": command, "description": "x"}
    if background:
        tool_input["run_in_background"] = True
    payload = {"hook_event_name": "PreToolUse", "session_id": "x", "tool_name": tool,
               "tool_input": tool_input, **extra}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert entry.main(["hook", "pre-bash"]) == 0
    out = capsys.readouterr().out.strip()
    if not out:
        return ""
    data = json.loads(out)["hookSpecificOutput"]
    assert "permissionDecision" not in data  # a warning, never a deny or an ask
    return data["additionalContext"]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(FIELD, id="the field command"),
        pytest.param("codex exec 'review the diff' > out.md", id="a plain prompt"),
        pytest.param("timeout 900 codex exec x > out.md 2> err.log", id="under timeout"),
        pytest.param("cd /tmp/w && codex e x", id="the short form"),
    ],
)
def test_a_background_codex_exec_without_stdin_redirect_is_warned(monkeypatch, capsys, command):
    text = _pre(monkeypatch, capsys, command)
    assert text.startswith("STDIN") and "</dev/null" in text, text
    assert len(text) <= 400


@pytest.mark.parametrize(
    "command,background",
    [
        pytest.param("codex exec x < /dev/null > out.md", True, id="stdin from /dev/null"),
        pytest.param("codex exec - < prompt.txt > out.md", True, id="stdin from a file"),
        pytest.param("cat prompt.txt | codex exec - > out.md", True, id="fed by a pipe"),
        pytest.param("codex exec - <<'EOF'\nreview\nEOF", True, id="a heredoc"),
        pytest.param("codex exec x <<< 'review'", True, id="a here-string"),
        pytest.param("codex exec x > out.md", False, id="in the foreground"),
        pytest.param("echo codex exec is a tool", True, id="codex only in an echo's words"),
        pytest.param("ls -la", True, id="no codex at all"),
    ],
)
def test_no_warning(monkeypatch, capsys, command, background):
    assert _pre(monkeypatch, capsys, command, background=background) == ""


def test_a_subagents_own_call_is_warned_too(monkeypatch, capsys):
    # the warning is about the caller's own call, so it goes to whoever makes it
    assert _pre(monkeypatch, capsys, "codex exec x > out.md", agent_id="a0000000000000001")


def test_a_call_with_no_codex_imports_nothing_past_json():
    code = ("import io, json, sys; sys.stdin = io.StringIO(json.dumps({'hook_event_name': "
            "'PreToolUse', 'tool_name': 'Bash', 'tool_input': {'command': 'ls', "
            "'run_in_background': True}})); from agent_postmortem import entry; "
            "entry.main(['hook', 'pre-bash']); "
            "print(sorted(m for m in sys.modules if m.startswith('agent_postmortem')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"}, check=True)
    loaded = json.loads(out.stdout.strip().replace("'", '"'))
    assert loaded == ["agent_postmortem", "agent_postmortem.entry", "agent_postmortem.pre_bash"]


# --- further cases ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("env -u SOME_VAR codex exec x", id="env with -u"),
        pytest.param("time -p codex exec x", id="time -p"),
        pytest.param("command -- codex exec x", id="command --"),
        pytest.param("timeout -s TERM 900 codex exec x", id="timeout with a signal"),
        pytest.param("timeout --kill-after=5 900 codex exec x", id="timeout --kill-after="),
        pytest.param("codex exec review $(cat </dev/null)", id="a redirect inside a substitution"),
        pytest.param('co"dex" exec x', id="a quoted command word"),
    ],
)
def test_round_one_missed_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command).startswith("STDIN"), command


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("{ echo ready; codex exec x; } </dev/null", id="a group given stdin"),
        pytest.param("printf review | { echo ready; codex exec -; }", id="a group fed by a pipe"),
        pytest.param("codex exec x 3</dev/null 0<&3", id="stdin duplicated from another fd"),
        pytest.param("codex exec x 0<&-", id="stdin closed"),
    ],
)
def test_round_one_false_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command) == ""


# --- further cases ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("codex --sandbox read-only exec review", id="a global option first"),
        pytest.param("codex -c model=x -m gpt exec review", id="global options with values"),
        pytest.param("codex exec review >$(printf /dev/null </dev/null)",
                     id="a substitution in a redirect target"),
        pytest.param('env -S "codex exec review"', id="env -S"),
        pytest.param('env --split-string="codex exec review"', id="env --split-string="),
        pytest.param("env -iu HOME codex exec review", id="clustered env options"),
        pytest.param("co\\\ndex exec review", id="a line continuation in the word"),
    ],
)
def test_round_two_missed_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command).startswith("STDIN"), command


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("codex exec $(printf review) </dev/null", id="a substitution beside a real redirect"),
        pytest.param("exec </dev/null; codex exec review", id="stdin closed for the whole shell"),
        pytest.param("codex exec review 0>&-", id="fd 0 closed by an output form"),
        pytest.param("command -v codex exec", id="command -v only looks it up"),
        pytest.param("command -V codex exec", id="command -V only describes it"),
    ],
)
def test_round_two_false_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command) == ""


# --- further cases -------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("codex exec review $(cat </dev/null )", id="a spaced substitution"),
        pytest.param("codex exec review >$(printf /dev/null </dev/null )",
                     id="a spaced substitution in a redirect operand"),
        pytest.param("codex --add-dir /tmp exec review", id="--add-dir takes a value"),
        pytest.param("env -S \"co'dex' exec review\"", id="quoting inside env -S"),
        pytest.param('env -S "env codex exec review"', id="a wrapper inside env -S"),
        pytest.param("false && exec </dev/null; codex exec review", id="an exec that may not run"),
        pytest.param("printf x | exec </dev/null; codex exec review", id="an exec in a pipe"),
        pytest.param("exec </dev/null & codex exec review", id="an exec in the background"),
    ],
)
def test_round_three_missed_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command).startswith("STDIN"), command


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("codex exec review <<< 'review foo()'", id="a literal paren in a here-string"),
        pytest.param("codex exec $(printf review) </dev/null", id="a substitution and a real redirect"),
        pytest.param('codex exec "$(cat p.txt)" < /dev/null > out.md', id="the safe field shape"),
    ],
)
def test_round_three_false_warnings(monkeypatch, capsys, command):
    assert _pre(monkeypatch, capsys, command) == ""




@pytest.mark.parametrize("command,supplied", [
    pytest.param("printf ready </dev/null; codex exec review", False, id="unrelated-redirect"),
    pytest.param("codex exec first </dev/null; codex exec second", False, id="mixed-first-fed"),
    pytest.param("codex exec first; codex exec second </dev/null", False, id="mixed-last-fed"),
    pytest.param("printf x | codex exec first; codex exec second", False, id="mixed-pipe"),
    pytest.param("codex exec first </dev/null; codex exec second <prompt", True, id="all-fed"),
    pytest.param("{ printf ready; codex exec review; } </dev/null", True, id="brace-redirect"),
    pytest.param("(printf ready; codex exec review) </dev/null", True, id="subshell-redirect"),
    pytest.param("printf x | (codex exec review)", True, id="subshell-pipe"),
    pytest.param("printf x | { codex exec review; }", True, id="brace-pipe"),
    pytest.param("{ codex exec first; } </dev/null; codex exec second", False,
                 id="group-does-not-feed-next-command"),
    pytest.param("{ codex exec first; codex exec second <prompt; }", False,
                 id="group-local-redirect"),
    pytest.param("{ (codex exec review); } </dev/null", True, id="nested-groups"),
    pytest.param("codex exec 'literal () { }' $(cat </dev/null)", False,
                 id="quoted-groups-and-substitution"),
    pytest.param("exec </dev/null; codex exec review", True, id="commandless-exec"),
    pytest.param("false && exec </dev/null; codex exec review", False, id="conditional-exec"),
    pytest.param("printf x | exec </dev/null; codex exec review", False, id="piped-exec"),
    pytest.param("exec </dev/null & codex exec review", False, id="background-exec"),
    pytest.param("if true; then codex exec review; fi </dev/null", True, id="if-redirect"),
    pytest.param("if true; then { codex exec review; } </dev/null; fi", True,
                 id="brace-after-then"),
    pytest.param("if true; then (codex exec review) </dev/null; fi", True,
                 id="subshell-after-then"),
    pytest.param("if true; then printf ready </dev/null; codex exec review; fi", False,
                 id="if-unrelated-redirect"),
])
def test_supplied_stdin_belongs_to_every_codex_invocation(command, supplied):
    from agent_postmortem.pre_bash import stdin_supplied

    assert stdin_supplied(command) is supplied




@pytest.mark.parametrize("heredoc", [
    "<<}\nprompt\n}\n",
    "<< }\nprompt\n}\n",
    "<<'('\nprompt\n(\n",
    "<<')'\nprompt\n)\n",
    "<<-}\n\tprompt\n\t}\n",
    "<<EOF\n'\nEOF\n",
    "<<} <<'('\nfirst\n}\nsecond\n(\n",
])
@pytest.mark.parametrize("supplied", [False, True])
def test_heredoc_punctuation_preserves_following_codex_invocations(heredoc, supplied):
    from agent_postmortem.pre_bash import stdin_supplied

    second = "(codex exec second) </dev/null" if supplied else "codex exec second >run.err"
    assert stdin_supplied(f"codex exec first {heredoc}{second}") is supplied



def _bracketed(pattern: str) -> str:
    """The suggestion the warning gives: the first letter in brackets ('.*[s]tand_in...')."""
    index = next(i for i, char in enumerate(pattern) if char.isascii() and char.isalnum())
    return (pattern[:index] + "[" + pattern[index] + "]" + pattern[index + 1:])[:62]


@pytest.mark.parametrize("condition,pattern", [
    ("pgrep -f 'stand_in_controls.py'", "stand_in_controls.py"),
    ('pgrep -fl "stand_in_controls.py"', "stand_in_controls.py"),
    ("pgrep -f -x '.*stand_in_controls.py.*'", ".*stand_in_controls.py.*"),
    ("pgrep -lf stand_in_controls.py", "stand_in_controls.py"),
    ("pgrep -fi 'STAND_IN_CONTROLS.PY'", "STAND_IN_CONTROLS.PY"),
    ("pgrep -f -u somebody 'stand_in_controls.py'", "stand_in_controls.py"),
    ("pgrep --full -- 'stand_in_controls.py'", "stand_in_controls.py"),
    ("pgrep -f -- 'stand_in_'controls.py", "stand_in_controls.py"),
    (r"pgrep -f 'stand_in_\$controls.py'", r"stand_in_\$controls.py"),
    ("pgrep -f '" + "a" * 80 + "'", "a" * 80),
])
@pytest.mark.parametrize("loop,background", [("while", True), ("until", False)])
def test_self_matching_pgrep_loop_warns_without_blocking(monkeypatch, capsys, condition,
                                                        pattern, loop, background):
    # Regex matching uses the full original command, before shell quote removal.
    suffix = " # stand_in_controls.py" if "'stand_in_'" in condition else ""
    if pattern == r"stand_in_\$controls.py":
        suffix = " # stand_in_$controls.py"
    if "-fi" in condition:
        suffix = " # stand_in_controls.py"
    command = f"{loop} {condition} >/dev/null; do sleep 2; done{suffix}"
    text = _pre(monkeypatch, capsys, command, background=background)
    consequence = (" and the loop never ends" if loop == "while" else
                   " at once and the loop ends before what it waits for")
    assert text == (
        f"This loop waits {loop} pgrep -f finds {pattern[:60]}, but the pattern is in this "
        f"command's own text, so pgrep finds this shell{consequence}. "
        f"Match it so it cannot find itself, for example pgrep -f '{_bracketed(pattern)}', "
        "or wait on a pid."
    )
    for safe in [
        "while pgrep -f '[s]tand_in_controls.py'; do sleep 2; done",
        "while pgrep -f '^worker$'; do sleep 2; done",
        "while pgrep -fx stand_in_controls.py; do sleep 2; done",
        "while pgrep stand_in_controls.py; do sleep 2; done",
        "pgrep -f stand_in_controls.py; sleep 2",
        "while true; do pgrep -f stand_in_controls.py; done",
        "while pgrep -f '$PATTERN'; do sleep 2; done",
        'while pgrep -f "$PATTERN"; do sleep 2; done',
        'while pgrep -f "$(printf stand_in_controls.py)"; do sleep 2; done',
        'while pgrep -f "`printf stand_in_controls.py`"; do sleep 2; done',
        "while pgrep -f '['; do sleep 2; done",
        "echo 'while pgrep -f stand_in_controls.py; do sleep 2; done'",
        "echo while pgrep -f stand_in_controls.py; do sleep 2; done",
        "'while' pgrep -f stand_in_controls.py; do sleep 2; done",
    ]:
        assert _pre(monkeypatch, capsys, safe, background=background) == "", safe
    assert _pre(monkeypatch, capsys, "codex exec review", background=True).startswith("STDIN")


def test_literal_substitution_marker_patterns_warn_but_substitutions_do_not(monkeypatch, capsys):
    for literal in ["'SUBSTITUTION'", '"prefix_SUBSTITUTION_suffix"']:
        command = f"while pgrep -f {literal}; do sleep 2; done"
        assert "This loop waits while pgrep -f finds" in _pre(monkeypatch, capsys, command)
    for expression in ['"$(printf SUBSTITUTION)"', '"`printf SUBSTITUTION`"',
                       'prefix_$(printf SUBSTITUTION)_suffix']:
        assert _pre(monkeypatch, capsys,
                    f"while pgrep -f {expression}; do sleep 2; done # SUBSTITUTION") == ""


def test_unquoted_brace_expansions_are_not_literal_pgrep_patterns(monkeypatch, capsys):
    for pattern in ["stand_in_{controls,analysis}.py", "stand_in_{1..3}.py"]:
        assert _pre(monkeypatch, capsys,
                    f"while pgrep -f {pattern}; do sleep 2; done") == ""
    for literal in ["'stand_in_{controls,analysis}.py'", '"stand_in_{controls,analysis}.py"',
                    r"stand_in_\{controls,analysis\}.py"]:
        # Escaping changes the command text, so provide a literal match in the comment too.
        assert "This loop waits while pgrep -f finds" in _pre(
            monkeypatch, capsys,
            f"while pgrep -f {literal}; do sleep 2; done # stand_in_{{controls,analysis}}.py")


def test_the_suggestion_is_built_from_the_pattern_itself(monkeypatch, capsys):
    text = _pre(monkeypatch, capsys,
                "while pgrep -f 'nightly-build.py' >/dev/null; do sleep 5; done", background=True)
    assert "for example pgrep -f '[n]ightly-build.py'" in text
    assert "stand_in" not in text


@pytest.mark.parametrize("outer,inner", [("while", "until"), ("until", "while")])
def test_nested_pgrep_warning_uses_the_loop_with_the_matching_condition(
        monkeypatch, capsys, outer, inner):
    command = f"{outer} true; do {inner} pgrep -f worker.py; do sleep 2; done; done"
    text = _pre(monkeypatch, capsys, command)
    assert text.startswith(f"This loop waits {inner} pgrep -f finds worker.py,")
    from agent_postmortem.pre_bash import self_matching_pgrep

    assert self_matching_pgrep(command) == "worker.py"


@pytest.mark.parametrize("loop,ends", [("until", "and the loop never ends"),
                                        ("while", "at once and the loop ends before what it waits for")])
def test_a_negated_self_matching_pgrep_is_told_the_other_way(monkeypatch, capsys, loop, ends):
    # pgrep always finds the shell, so `! pgrep` is always false: `until !` never ends and
    # `while !` ends at once (review of 8c54a8e).
    command = f"{loop} ! pgrep -f sleepy >/dev/null; do sleep 1; done # sleepy"
    text = _pre(monkeypatch, capsys, command)
    assert text.startswith(f"This loop waits {loop} pgrep -f does not find sleepy, ")
    assert f"so pgrep finds this shell {ends}." in text


@pytest.mark.parametrize("loop,condition_negated", [
    ("while", False), ("while", True), ("until", False), ("until", True),
])
def test_negating_a_whole_loop_does_not_negate_its_pgrep_condition(
        monkeypatch, capsys, loop, condition_negated):
    condition = "! " if condition_negated else ""
    text = _pre(monkeypatch, capsys,
                f"! {loop} {condition}pgrep -f stand_in_controls.py; do sleep 2; done")
    finds = "does not find" if condition_negated else "finds"
    assert f"This loop waits {loop} pgrep -f {finds}" in text
    if (loop == "while") != condition_negated:
        assert "the loop never ends" in text
    else:
        assert "the loop ends before what it waits for" in text
