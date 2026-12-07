"""`hook pre-bash` (docs/DESIGN.md 4.14.5): before a Bash call runs, warn when it starts
`codex exec` in the background with no stdin redirect.

codex exec reads stdin to its end when stdin is not a terminal. Under the Bash tool that is
usually harmless: over 30 days on the reference machine, 276 foreground and 51 of 60 background
runs with no redirect finished. A background one hung 26 h on 2026-11-02, its log holding only
"Reading additional input from stdin...". So this is a warning added beside the call
(`additionalContext`), never a deny: the call runs, and the agent sees the warning with the
launch result and can stop and rerun it.

PreToolUse fires on every Bash call, so this module answers almost every call from the payload
alone: no "codex" or "pgrep" in the command, no command-parser import.
"""

from __future__ import annotations

import json
import re
import sys

_STDIN_OPS = frozenset({"<", "<<", "<<-", "<<<", "<>", "<&"})  # `0<&3` and `0<&-` too

WARNING = (
    "STDIN this background `codex exec` has no stdin redirect. codex reads stdin to its end "
    "when it is not a terminal, and in the background an open stdin can hold it forever (one "
    "review hung 26 h, its log only \"Reading additional input from stdin...\"). Rerun it with "
    "</dev/null and a timeout: TaskStop the task this call starts if it is already running."
)

_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# the prefixes that run the command after them, each with its options that take a value
# (`env -u X`, `env -iu X`, `time -p`, `command --`, `timeout -s TERM
# 900` hid the command)
_WRAPPERS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "gtimeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "time": frozenset({"-o", "--output", "-f", "--format"}),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "nohup": frozenset(),
    "builtin": frozenset(),
}
# codex's own options that take a value, before its subcommand
_CODEX_VALUE_OPTIONS = frozenset({"-c", "--config", "-m", "--model", "-p", "--profile", "-s",
                                  "--sandbox", "-a", "--ask-for-approval", "-C", "--cd", "-i",
                                  "--image", "--enable", "--disable", "--local-provider",
                                  "--add-dir"})


def _command_words(words: list[str]) -> list[str] | None:
    """A segment's words from its command word on, after the prefixes that run it unchanged
    (assignments, the wrappers above with their options, clustered or not, and `--`, the
    duration of `timeout`, `mise exec|x ... --`); `env -S STRING` gives STRING's words. None
    when the segment runs no command (`command -v`, `command -V`: a lookup)."""
    i, n = 0, len(words)
    while i < n:
        word = words[i]
        if _ASSIGN_RE.match(word):
            i += 1
            continue
        if word == "mise" and i + 1 < n and words[i + 1] in ("exec", "x") and "--" in words[i:]:
            i = words.index("--", i) + 1
            continue
        takes = _WRAPPERS.get(word)
        if takes is None:
            break
        i += 1
        while i < n and words[i].startswith("-") and words[i] != "-":
            option = words[i]
            i += 1
            if option == "--":
                break
            name, eq, value = option.partition("=")
            if option.startswith("--"):
                if name in takes and not eq:
                    value = words[i] if i < n else ""
                    i += 1
                if word == "env" and name == "--split-string":
                    return _command_words(_split(value) + words[i:])
                continue
            if word == "command" and set(option[1:]) & {"v", "V"}:
                return None  # a lookup, which runs nothing
            for at, letter in enumerate(option[1:], start=1):
                if f"-{letter}" in takes:
                    value = option[at + 1:]
                    if not value:
                        value = words[i] if i < n else ""
                        i += 1
                    if word == "env" and letter == "S":
                        return _command_words(_split(value) + words[i:])
                    break
        if word in ("timeout", "gtimeout"):
            i += 1  # the duration
    return words[i:]


def _split(text: str) -> list[str]:
    """`env -S STRING`'s words, by its own quoting rules."""
    import shlex

    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _without_substitutions(command: str, replacement: str = "SUBSTITUTION") -> str:
    """The command with every `$(...)` and backtick span (balanced, quote-aware) replaced by a
    replacement word, so a redirect inside one is never read as the outer command's
    (`codex exec $(cat </dev/null )`); literal text, a here-string's `)` included, stays."""
    out: list[str] = []
    i, n = 0, len(command)
    single = double = False
    while i < n:
        ch = command[i]
        if single:
            single = ch != "'"
        elif ch == "\\":
            out.append(command[i:i + 2])
            i += 2
            continue
        elif ch == "'" and not double:
            single = True
        elif ch == '"':
            double = not double
        elif ch == "`" or (ch == "$" and command[i + 1:i + 2] == "("):
            end = _substitution_end(command, i)
            out.append(replacement)
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _substitution_end(command: str, start: int) -> int:
    """The index just past the substitution opening at `start` (its end of text if it never
    closes)."""
    n = len(command)
    if command[start] == "`":
        i = start + 1
        while i < n and command[i] != "`":
            i += 2 if command[i] == "\\" else 1
        return min(n, i + 1)
    depth, i = 0, start + 1
    single = double = False
    while i < n:
        ch = command[i]
        if single:
            single = ch != "'"
        elif ch == "\\":
            i += 2
            continue
        elif ch == "'" and not double:
            single = True
        elif ch == '"':
            double = not double
        elif not double and ch == "(":
            depth += 1
        elif not double and ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _runs_codex_exec(words: list[str]) -> bool:
    """`codex exec` or `codex e`, after codex's own options and their values."""
    if not words or words[0].rsplit("/", 1)[-1] != "codex":
        return False
    i = 1
    while i < len(words) and words[i].startswith("-"):
        option = words[i]
        i += 2 if option in _CODEX_VALUE_OPTIONS else 1
    return i < len(words) and words[i] in ("exec", "e")


# Words before a command word in a segment of a conditional or a loop.
_CONTROL_WORDS = frozenset({"then", "do", "else", "elif", "if", "while", "until", "!"})
_OPENERS = frozenset({"if", "while", "until", "for"})


def _compounds(segments) -> tuple[set[int], set[int]]:
    """The segments inside a conditional or loop, and those of them whose stdin is given to it as a
    whole, by a redirect on its `fi` or `done` or by a pipe into it."""
    inside: set[int] = set()
    fed: set[int] = set()
    open_at: list[tuple[int, bool]] = []
    for index, seg in enumerate(segments):
        for word in (word.text for word in seg.words):
            if word in _OPENERS:
                piped = index > 0 and segments[index - 1].sep_after in ("|", "|&")
                open_at.append((index, piped))
            elif word not in _CONTROL_WORDS:
                break
        head = seg.words[0].text if seg.words else ""
        if head in ("fi", "done") and open_at:
            start, piped = open_at.pop()
            inside.update(range(start, index + 1))
            if piped or any(_sets_stdin(r) for r in seg.redirects):
                fed.update(range(start, index + 1))
    return inside, fed


def _sets_stdin(redirect) -> bool:
    """A redirect that gives fd 0 something other than the caller's stdin: `<`, a heredoc, a
    here-string, `<&`, or any form naming fd 0 (`0>&-`)."""
    return (redirect.op in _STDIN_OPS and redirect.fd in (None, "0")) or redirect.fd == "0"


# Keep quoted and escaped punctuation opaque when separating shell groups. Substitutions
# have already been blanked by _without_substitutions. Braces are reserved words only
# when separated from ordinary word characters; parentheses are shell operators.
_GROUP_TOKEN_RE = re.compile(
    r'''"(?:\\.|[^"\\])*"|'[^']*'|\\[\s\S]|[()]|'''
    r"(?<![^\s;|&()])[{}](?![^\s;|&()<>])"
)


def _stdin_segments(command: str):
    """The ordinary lexer still owns words, quotes, redirects and heredoc bodies. Give
    group boundaries their own segments so a closing redirect belongs to that group."""
    from . import commands

    def separate(match):
        token = match.group()
        if token in ("(", "{"):
            return f" {token} ; "
        if token in (")", "}"):
            return f" ; {token} "
        return token

    text = _without_substitutions(command)
    protected: list[tuple[int, int]] = []
    if "<<" in text:
        class Heredocs(commands._Lexer):
            def flush_word(self) -> None:
                if self.w_active and self.pending is not None \
                        and self.pending[1] in ("<<", "<<-"):
                    protected.append((self.w_start, self.i))
                super().flush_word()

            def _read_heredocs(self) -> None:
                start = self.i
                super()._read_heredocs()
                protected.append((start, self.i))

        # Reuse the lexer's quoting, queued delimiters and <<- tab handling.
        # Neither a delimiter word nor its body and closing line is shell syntax.
        lexer = Heredocs(text, False)
        lexer.scan()
    chunks: list[str] = []
    start = 0
    for left, right in sorted(protected):
        chunks.extend((_GROUP_TOKEN_RE.sub(separate, text[start:left]), text[left:right]))
        start = right
    chunks.append(_GROUP_TOKEN_RE.sub(separate, text[start:]))
    text = "".join(chunks)
    return commands.lex(text).segments


def stdin_supplied(command: str) -> bool:
    """Every recognized codex invocation has its own supplied stdin. Redirects and pipes
    on enclosing groups apply to their contents, never to unrelated list segments."""
    from . import commands

    segments = _stdin_segments(command)
    inside, fed = _compounds(segments)
    groups: list[tuple[int, str, bool]] = []
    scopes: dict[int, tuple[int, ...]] = {}
    for index, seg in enumerate(segments):
        words = list(seg.words)
        while words and words[0].text in _CONTROL_WORDS:
            words = words[1:]
        head = words[0].raw if words else ""
        if head in ("(", "{"):
            piped = index > 0 and segments[index - 1].sep_after in ("|", "|&")
            groups.append((index, head, piped))
        scopes[index] = tuple(start for start, _head, _piped in groups)
        if head in (")", "}") and groups and groups[-1][1] == (
                "(" if head == ")" else "{"):
            start, _head, piped = groups.pop()
            if piped or any(_sets_stdin(r) for r in seg.redirects):
                fed.update(range(start, index + 1))
    shell_stdin: set[tuple[int, ...]] = set()
    found = False
    previous_sep = None
    for index, seg in enumerate(segments):
        words = [word.text for word in seg.words]
        scope = scopes[index]
        if words == ["exec"] and index not in inside \
                and any(_sets_stdin(r) for r in seg.redirects) \
                and previous_sep in (None, ";", "\n") and seg.sep_after not in ("|", "|&", "&"):
            shell_stdin.add(scope)
        while words and words[0] in _CONTROL_WORDS:
            words = words[1:]
        words = _command_words(words) or []
        # The field wrapper executes its argv unchanged, but pre-bash deliberately
        # keeps its narrower warning grammar. Reuse the existing alarm recognizer.
        if commands._is_perl_alarm(words):
            at = next(i for i, word in enumerate(words) if word.rsplit("/", 1)[-1] == "perl")
            shift = commands._ALARM_SHIFT_THEN_EXEC_RE.fullmatch(words[at + 2]) is not None
            words = _command_words(words[at + 3 + int(shift):]) or []
        if _runs_codex_exec(words):
            found = True
            inherited = any(scope[:end] in shell_stdin for end in range(len(scope) + 1))
            if not (inherited or index in fed or any(_sets_stdin(r) for r in seg.redirects)
                    or previous_sep in ("|", "|&")):
                return False
        previous_sep = seg.sep_after
    return found


def _literal_pattern(word) -> bool:
    """A shell word whose interpreted text is literal, including single quotes and escapes."""
    single = double = False
    i = 0
    while i < len(word.raw):
        ch = word.raw[i]
        if single:
            single = ch != "'"
        elif ch == "\\":
            i += 1
        elif ch == "'" and not double:
            single = True
        elif ch == '"':
            double = not double
        elif ch in "$`" or (not double and ch in "*?[~"):
            return False
        i += 1
    from . import commands

    return "brace" not in commands.lex(word.raw).reasons


def _pgrep_pattern(words):
    """The literal pattern of pgrep's full-command search, with option operands skipped."""
    if not words or words[0].text.rsplit("/", 1)[-1] != "pgrep":
        return None
    full = exact = ignore_case = False
    index = 1
    # Options taking a separate operand on macOS or Linux. -f, -l and -x take none.
    short_values = frozenset("dFGgOPstUuJ")
    long_values = frozenset({"--delimiter", "--pidfile", "--logpidfile", "--pgroup",
                             "--group", "--parent", "--older", "--session", "--terminal",
                             "--uid", "--euid", "--ns", "--nslist", "--cgroup", "--env"})
    while index < len(words):
        option = words[index].text
        if not _literal_pattern(words[index]):
            return None
        if option == "--":
            index += 1
            break
        if not option.startswith("-") or option == "-":
            break
        index += 1
        if option.startswith("--"):
            name, equals, _value = option.partition("=")
            full = full or name == "--full"
            exact = exact or name == "--exact"
            ignore_case = ignore_case or name == "--ignore-case"
            if name in long_values and not equals:
                index += 1
        else:
            for at, letter in enumerate(option[1:], start=1):
                if letter in short_values:
                    if at == len(option) - 1:
                        index += 1
                    break
                full = full or letter == "f"
                exact = exact or letter == "x"
                ignore_case = ignore_case or letter == "i"
    if full and index == len(words) - 1 and _literal_pattern(words[index]):
        return words[index].text, exact, ignore_case
    return None


def self_matching_pgrep(command: str) -> str | None:
    """A literal pgrep -f regex in a while/until condition matching this whole command text."""
    found = _self_matching_pgrep_loop(command)
    return found[0] if found is not None else None


def _self_matching_pgrep_loop(command: str) -> tuple[str, str, bool] | None:
    """The matching pattern, its loop kind, and whether the condition negates pgrep (`!`). Python
    re approximates ERE; an invalid expression supplies no evidence of a match."""
    from . import commands

    # A stack keeps a nested loop's body from being mistaken for its outer condition.
    loops: list[str | None] = []  # loop kind in its condition, None after do
    # Keep substitutions nonliteral without reserving any literal pattern text.
    stripped = _without_substitutions(command, replacement="${__postmortem_substitution}")
    for seg in commands.lex(stripped).segments:
        words = list(seg.words)
        negated = False
        while words and not words[0].quoted:
            head = words[0].text
            if head in ("while", "until"):
                loops.append(head)
                negated = False  # a preceding ! negates the whole loop, not its condition
            elif head == "for":
                loops.append(None)
            elif head == "do":
                if loops:
                    loops[-1] = None
            elif head == "done":
                if loops:
                    loops.pop()
            elif head == "!":
                negated = not negated
            else:
                break
            words.pop(0)
        if not loops or not loops[-1]:
            continue
        parsed = _pgrep_pattern(words)
        if parsed is not None:
            pattern, exact, ignore_case = parsed
            try:
                match = re.fullmatch if exact else re.search
                if match(pattern, command, re.IGNORECASE if ignore_case else 0):
                    return pattern, loops[-1], negated
            except re.error:
                pass
    return None


def _self_proof(pattern: str) -> str | None:
    """The pattern with its first letter or digit in brackets: it still matches the program, and
    no longer its own text, which now holds the brackets. None when it has neither."""
    for index, char in enumerate(pattern):
        if char.isascii() and char.isalnum():
            return f"{pattern[:index]}[{char}]{pattern[index + 1:]}"
    return None


def _loop_warning(pattern: str, loop: str = "while", negated: bool = False) -> str:
    example = _self_proof(pattern)
    fix = (f"for example pgrep -f '{example[:62]}'" if example is not None
           else "for example by putting one letter of it in brackets")
    # pgrep always succeeds here, so the condition is always true, or always false when negated
    never_ends = (loop == "while") != negated
    consequence = (" and the loop never ends" if never_ends
                   else " at once and the loop ends before what it waits for")
    finds = "does not find" if negated else "finds"
    return (
        f"This loop waits {loop} pgrep -f {finds} {pattern[:60]}, but the pattern is in this "
        f"command's own text, so pgrep finds this shell{consequence}. "
        f"Match it so it cannot find itself, {fix}, or wait on a pid."
    )


def unredirected_codex(command: str) -> bool:
    """Whether a segment of this command runs `codex exec` (or `codex e`) as its command and
    reads the caller's stdin: no stdin redirect on that segment (one inside a substitution
    does not count), none on a commandless `exec` before it, and not fed by a pipe.
    A command with a `{ ...; }` group or a subshell is not judged: its stdin may come from the
    group."""
    from . import commands  # only for a command that names codex

    segments = commands.lex(_without_substitutions(command)).segments
    if any(seg.words and (seg.words[0].text in ("{", "}")
                          or any(word.raw.startswith("(") for word in seg.words))
           for seg in segments):
        return False
    inside, fed = _compounds(segments)
    previous_sep = None
    shell_stdin = False  # `exec </dev/null` changed the shell's own stdin
    for index, seg in enumerate(segments):
        words = [word.text for word in seg.words]
        # only an `exec` that surely runs in this shell: the start of a list, not piped, not
        # backgrounded, not after `&&` or `||`
        if words == ["exec"] and index not in inside \
                and any(_sets_stdin(r) for r in seg.redirects) \
                and previous_sep in (None, ";", "\n") and seg.sep_after not in ("|", "|&", "&"):
            shell_stdin = True
        while words and words[0] in _CONTROL_WORDS:
            words = words[1:]
        command_words = _command_words(words)
        if command_words is not None and _runs_codex_exec(command_words):
            redirected = index in fed or any(_sets_stdin(r) for r in seg.redirects)
            if not (redirected or shell_stdin) and previous_sep not in ("|", "|&"):
                return True
        previous_sep = seg.sep_after
    return False


def run() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "null")
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
            return 0
        if payload.get("tool_name") != "Bash":
            return 0  # a subagent's own call too: the warning is about the caller's own call
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        command = tool_input.get("command")
        if not isinstance(command, str):
            return 0
        names = (command.replace("\\\n", "").replace('"', "").replace("'", "")
                 .replace("\\", ""))
        if "codex" not in names and "pgrep" not in names:
            return 0  # ordinary calls never load the command parser
        warnings = []
        if "pgrep" in names:
            found = _self_matching_pgrep_loop(command)
            if found is not None:
                warnings.append(_loop_warning(*found))
        if "codex" in names and tool_input.get("run_in_background") is True \
                and unredirected_codex(command):
            warnings.append(WARNING)
        if not warnings:
            return 0
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "additionalContext": "\n".join(warnings),
        }}))
        return 0
    except Exception:
        return 0
