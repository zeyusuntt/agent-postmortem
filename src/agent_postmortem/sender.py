"""The likely sender of an outside signal (docs/DESIGN.md 4.14.4, 0.6.3).

A background command that ends with exit 143 or 137 and that nothing in its own session stopped
was killed from outside. `status --failed` looks, on demand and never in a hook, for a `pkill` or
`killall` that some session on this machine ran in the two minutes before the end and that matches
the dead command's text (`kill PID` cannot be matched by text and is never named). Only transcripts
are read, with a byte search for `kill` before any JSON parsing, and nothing is written.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import commands, markers, reader, workers

WINDOW_BEFORE_SECONDS = 120.0
WINDOW_AFTER_SECONDS = 5.0
MAX_TRANSCRIPTS = 200
MAX_BYTES = 64 * 1024 * 1024

_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SIGNAL_RE = re.compile(r"-(\d+|[A-Z][A-Z0-9]{1,8})")
# value options, by the program that takes them: a letter in a cluster takes the rest of the word,
# or the next word. pkill -n and -o are plain flags (newest, oldest); killall -s is the signal on
# Linux, -c a process name on macOS. On macOS killall -s and -d send no signal at all (man page:
# "-s Same as -v, but do not send any signal", "-d ... do not send any signal"), so such a killall
# is no kill there; macOS pkill takes several patterns, procps pkill only the first.
_PKILL_VALUES = frozenset("uUgGPstFcT")
_KILLALL_VALUES = frozenset("utc")
_KILLALL_LINUX_VALUES = frozenset("utcs")
_KILLALL_DARWIN_NO_SIGNAL = frozenset("sd")
_PKILL_LONG_VALUES = frozenset({
    "--signal", "--uid", "--euid", "--gid", "--pgroup", "--parent", "--session", "--terminal",
    "--pidfile", "--ns", "--nslist", "--runstates", "--cgroup"})
_KILLALL_LONG_VALUES = frozenset({"--user", "--signal", "--ns"})
# each wrapper's own options: letters taking a value, and long options taking one
_WRAPPER_VALUES = {
    "timeout": (frozenset("ks"), frozenset({"--kill-after", "--signal"})),
    "nice": (frozenset("n"), frozenset({"--adjustment"})),
    "sudo": (frozenset("ughpCDRrtUT"), frozenset({
        "--user", "--group", "--host", "--prompt", "--close-from", "--chdir", "--chroot", "--role",
        "--type", "--other-user", "--command-timeout"})),
    "env": (frozenset("uCS"), frozenset({"--unset", "--chdir", "--split-string"})),
    "caffeinate": (frozenset("tw"), frozenset()),
    "time": (frozenset("fo"), frozenset({"--format", "--output"})),
    "nohup": (frozenset(), frozenset()),
    "command": (frozenset(), frozenset()),
}


def _skip_options(words: list[str], index: int, base: str) -> int:
    """The index after a wrapper's own options (and their values); `index` is just past the
    wrapper's name. A `--` ends them."""
    letters, longs = _WRAPPER_VALUES[base]
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1
        if not word.startswith("-") or word == "-":
            break
        index += 1
        if word.startswith("--"):
            if word.partition("=")[0] in longs and "=" not in word:
                index += 1
        else:
            for position, letter in enumerate(word[1:], 1):
                if letter in letters:
                    if position == len(word) - 1:
                        index += 1  # the value is the next word
                    break
        if base == "nice" and re.fullmatch(r"-\d+", word):
            continue  # the old `nice -10`: one word
    return index


def _past_wrappers(words: list[str]) -> int:
    """The index of the program in a segment's words, past assignments and wrappers with their
    own options and operands: `timeout [-k D] [-s SIG] DURATION`, `nice [-n N]`, `sudo [-u USER]`,
    `env [-i] [-u NAME] [NAME=VALUE ...]`, `caffeinate [-t N] [-w PID]`, `nohup`, `time [-p]`,
    `command`. len(words) when there is none."""
    index = 0
    while index < len(words):
        word = words[index]
        base = Path(word).name
        if _ASSIGN_RE.match(word):
            index += 1
        elif base in _WRAPPER_VALUES:
            index = _skip_options(words, index + 1, base)
            if base == "timeout":
                index += 1  # the duration
        else:
            break
    return index


@dataclass(frozen=True)
class Kill:
    """One signal-sending segment of a Bash command that a transcript recorded."""
    ts: float
    path: Path
    program: str  # pkill or killall
    full: bool  # pkill -f: the pattern is matched against the whole command line
    patterns: tuple[str, ...]
    text: str
    tool_id: str | None = None  # the Bash call's tool_use id, to find its result
    ignore_case: bool = False  # pkill -i; killall -I (Linux)
    exact: bool = False  # pkill -x: the pattern is the whole name (with -f, the whole command line)


def program_names(command: str) -> list[str]:
    """The program of each segment of the dead command, past wrappers and assignments."""
    names = []
    for segment in commands.lex(command).segments:
        words = [word.text for word in segment.words]
        index = _past_wrappers(words)
        if index < len(words):
            names.append(Path(words[index]).name)
    return names


def _kills_of(command: str, ts: float, path: Path, tool_id: str | None = None) -> list[Kill]:
    found = []
    for segment in commands.lex(command).segments:
        words = segment.words
        start = _past_wrappers([word.text for word in words])
        if start >= len(words):
            continue
        program = Path(words[start].text).name
        if program not in ("pkill", "killall"):
            continue  # `kill PID` cannot be matched by text, so it is never named
        darwin = sys.platform == "darwin"
        values = _PKILL_VALUES if program == "pkill" else (
            _KILLALL_VALUES if darwin else _KILLALL_LINUX_VALUES)
        long_values = _PKILL_LONG_VALUES if program == "pkill" else _KILLALL_LONG_VALUES
        full = ignore_case = exact = no_signal = False
        positional: list[str] = []
        skip = False
        ended = False
        for word in words[start + 1:]:
            text = word.text
            if skip:
                skip = False
            elif ended or word.quoted or not text.startswith("-") or text == "-":
                positional.append(text)
            elif text == "--":
                ended = True
            elif text.startswith("--"):
                if text == "--full":
                    full = True
                elif text == "--ignore-case":
                    ignore_case = True
                elif text == "--exact":
                    exact = True
                elif text in long_values:
                    skip = True
            elif _SIGNAL_RE.fullmatch(text):
                continue
            else:
                for position, letter in enumerate(text[1:], 1):
                    if letter in values:
                        skip = position == len(text) - 1  # else the value is the rest of the word
                        break
                    if program == "killall" and darwin and letter in _KILLALL_DARWIN_NO_SIGNAL:
                        no_signal = True
                    elif letter == "f" and program == "pkill":
                        full = True
                    elif letter in "iI":
                        if darwin:  # only pkill -i ignores case; -I asks, killall has no -i
                            if letter == "i" and program == "pkill":
                                ignore_case = True
                            else:
                                no_signal = True
                        elif program == "killall" and letter == "i":
                            no_signal = True  # procps/psmisc killall -i asks for confirmation
                        else:
                            ignore_case = True
                    elif letter == "x" and program == "pkill":
                        exact = True
        if not positional or no_signal:
            continue
        patterns = tuple(positional[:1]) if program == "pkill" and not darwin \
            else tuple(positional)
        found.append(Kill(ts, path, program, full and program == "pkill", patterns,
                          " ".join(word.raw for word in words), tool_id, ignore_case, exact))
    return found


class Found(NamedTuple):
    kills: list[Kill]
    skipped: int  # transcripts (and folders) that could hold a sender and were not read
    root_unlisted: bool = False  # the projects folder itself could not be listed


def _transcripts(projects_root: Path, own: Path, since: float,
                 root_failed: list[bool] | None = None) -> tuple[list[Path], int]:
    """Regular transcripts directly under a project folder of the root, changed at or after
    `since`, plus the session's own, newest first. At most MAX_TRANSCRIPTS are read (the own one
    counts within them) and none over MAX_BYTES; the second value counts those left unread for
    either reason, and each folder that could not be listed (a root that could not be listed
    appends True to `root_failed`). No symlink is followed, so nothing
    outside the root is opened."""
    found = []
    unlisted = 0
    try:
        folders = [entry for entry in os.scandir(projects_root)
                   if entry.is_dir(follow_symlinks=False)]
    except OSError:
        folders = []
        if root_failed is not None:
            root_failed.append(True)
    for folder in folders:
        try:
            files = list(os.scandir(folder.path))
        except OSError:
            unlisted += 1  # what it holds is unknown
            continue
        for entry in files:
            if not entry.name.endswith(".jsonl") or Path(entry.path) == own:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if info.st_mtime >= since:
                found.append((info.st_mtime, info.st_size, Path(entry.path)))
    try:
        info = own.lstat()
        if stat.S_ISREG(info.st_mode):
            found.append((info.st_mtime, info.st_size, own))
    except OSError:
        pass
    found.sort(key=lambda item: -item[0])
    kept = found[:MAX_TRANSCRIPTS]
    paths = [path for _mtime, size, path in kept if size <= MAX_BYTES]
    return paths, len(found) - len(paths) + unlisted


def collect(projects_root: Path, own: Path, low: float, high: float) -> Found:
    """Every pkill and killall segment timestamped within [low, high] (epoch seconds), and how
    many transcripts were too large, too many or unreadable (and folders that could not be
    listed), and whether the projects folder itself could not be listed."""
    kills: list[Kill] = []
    root_failed: list[bool] = []
    paths, skipped = _transcripts(projects_root, own, low, root_failed)
    for path in paths:
        try:
            for line in workers.iter_regular_lines(path):
                if b"kill" not in line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                moment = reader._parse_ts(entry.get("timestamp")) \
                    if isinstance(entry, dict) else None
                if moment is None:
                    continue
                ts = moment.timestamp()
                if ts > high:
                    break  # a transcript is in time order: the rest is past the window
                if ts < low:
                    continue
                for tool_id, command in _bash_commands(entry):
                    kills.extend(_kills_of(command, ts, path, tool_id))
        except (OSError, UnicodeError):
            skipped += 1
    return Found(kills, skipped, bool(root_failed))


def _bash_commands(entry: dict) -> list[tuple[str | None, str]]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return []
    found = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use" \
                and block.get("name") == "Bash":
            value = block.get("input")
            command = value.get("command") if isinstance(value, dict) else None
            if isinstance(command, str):
                tool_id = block.get("id")
                found.append((tool_id if isinstance(tool_id, str) else None, command))
    return found


def _matches(kill: Kill, text: str, names: list[str]) -> bool:
    flags = re.I if kill.ignore_case else 0
    for pattern in kill.patterns:
        if kill.program == "killall":
            if any(pattern.lower() == name.lower() for name in names) if kill.ignore_case \
                    else pattern in names:
                return True
            continue
        targets = [text] if kill.full else names
        find = re.fullmatch if kill.exact else re.search
        try:
            if any(find(pattern, target, flags) for target in targets):
                return True
        except re.error:
            fold = str.lower if kill.ignore_case else str
            same = (lambda a, b: a == b) if kill.exact else (lambda a, b: a in b)
            if any(same(fold(pattern), fold(target)) for target in targets):
                return True
    return False


# A PreToolUse hook that blocks the call: Claude Code 2.1.318 stores "PreToolUse:Bash hook error:
# <the hook's message>" (and "Error: ..." in toolUseResult); "hook blocking error" is kept too.
_HOOK_BLOCK_RE = re.compile(r"(?:Error: )?PreToolUse:\w+ hook (?:blocking )?error")


def _says_it_did_not_run(text: str) -> bool:
    """A Bash tool result that says the runtime refused the call (the user, the auto-mode
    classifier, a permission rule or the safety check: `markers.denial_kind`) or a hook blocked
    it, so the command never ran. A non-zero exit of a command that ran is not this."""
    text = text.lstrip()
    return markers.denial_kind(text) is not None or bool(
        re.match(markers.SHELL_GUARD_BLOCK_REGEX, text) or _HOOK_BLOCK_RE.match(text))


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _outcome(kill: Kill) -> tuple[bool, float | None]:
    """(whether the call ran, the time of its tool result): (True, None) when the kill's own
    transcript holds no result for it. The lines holding its tool_use id are found by a byte
    search."""
    if kill.tool_id is None:
        return True, None
    needle = kill.tool_id.encode()
    try:
        for line in workers.iter_regular_lines(kill.path):
            if needle not in line or b"tool_result" not in line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict):
                continue
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if entry.get("type") != "user" or not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result" \
                        and block.get("tool_use_id") == kill.tool_id:
                    moment = reader._parse_ts(entry.get("timestamp"))
                    return (not (block.get("is_error") is True
                                 and _says_it_did_not_run(_result_text(block))),
                            moment.timestamp() if moment is not None else None)
    except (OSError, UnicodeError):
        pass
    return True, None


def ran(kill: Kill) -> bool:
    """False when the kill's own transcript holds its tool result and that result says the call
    was refused or blocked."""
    return _outcome(kill)[0]


def _before_launch(kill: Kill, launched_ts: float | None) -> bool:
    """True when the kill could not have ended a command not yet running: its tool_use is before
    the launch and so is its tool result (the time the call finished; a call can wait on a prompt
    and run after the launch), or it has no result and its tool_use rule alone applies."""
    if launched_ts is None or kill.ts >= launched_ts:
        return False
    finished = _outcome(kill)[1]
    return finished is None or finished < launched_ts


def likely_sender(kills: list[Kill], command: str, end_ts: float,
                  launch: tuple[Path, str] | None = None,
                  launched_ts: float | None = None) -> tuple[Kill, bool] | None:
    """The matching kill that ran, the latest at or before the end within the window; only when
    there is none, the earliest within the few seconds after it. The dead command's own launch
    (`launch`: its transcript and tool_use id) is no sender, and no kill that finished before the
    launch time (`launched_ts`, when known) is: it could not have ended a command not yet running.
    A kill finishes at its tool result's time when it has one, else at its tool_use's. Returns
    the kill and whether it was after the end."""
    names = program_names(command)
    near = [kill for kill in kills
            if end_ts - WINDOW_BEFORE_SECONDS <= kill.ts <= end_ts + WINDOW_AFTER_SECONDS
            and not (launch is not None and (kill.path, kill.tool_id) == launch)
            and _matches(kill, command, names)
            and not _before_launch(kill, launched_ts)]
    for kill in sorted((k for k in near if k.ts <= end_ts), key=lambda k: -k.ts):
        if ran(kill):
            return kill, False
    for kill in sorted((k for k in near if k.ts > end_ts), key=lambda k: k.ts):
        if ran(kill):
            return kill, True
    return None
