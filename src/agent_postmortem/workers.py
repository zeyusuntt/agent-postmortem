"""Background workers a session launched, and what their job files say (docs/DESIGN.md 4.14.5:
Claude Code records the state, the plugin tells you).

Claude Code keeps a background session's state in `~/.claude/jobs/<short id>/state.json` and
tells nobody: a worker sat 8.5 hours on a permission prompt while the session that launched it
heard nothing. No file links a job to the session that launched it, so the link is read from the
launch itself: a Bash call that runs `claude --bg` and whose result names the new job's short id,
and whose job was created during that call.

This module reads a job file and says what it means. Standard library only and cheap: the
per-call gate (hook_gate.py) imports it on every tool call. The shell lexer is imported only for
a command that names `claude` and `--bg`.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

WORKERS_KEPT = 128
PARSES_PER_CALL = 8
_JOB_FILE_BYTES = 1 << 20
_NAME_MAX = 40
_LABEL_MAX = 40
# The call's own time window, with this much slack, must hold the job's createdAt. On the launch's
# own PostToolUse the transcript may not hold the call yet, so "the last 5 minutes" stands in.
LAUNCH_SLACK_SECONDS = 5.0
PAYLOAD_WINDOW_SECONDS = 300.0
# At the first look at a worker: trouble older than this, and a delivery older than the second,
# are recorded and not told (the first call after an upgrade must not recite last week).
FIRST_LOOK_TROUBLE_SECONDS = 86400.0
FIRST_LOOK_DELIVERED_SECONDS = 600.0

_SHORT = r"[0-9a-f]{8}"
_SHORT_RE = re.compile(_SHORT)
_BACKGROUNDED_RE = re.compile(rf"^\s*backgrounded\s+·\s+({_SHORT})\b(?:\s+·\s+(.*\S))?\s*$", re.M)
_LAUNCH_NOTE_RE = re.compile(r"\s+\(idle\b.*$")  # `name (idle — send a prompt to start)`
_HINT_RE = re.compile(rf"^\s*claude (?:attach|logs|stop) ({_SHORT})\b", re.M)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# What Claude Code itself writes into `needs` for a prompt: `approve <tool>[: description]`, with
# a tool's display or plain name (`Write`, `Entering worktree`, `mcp__x__y`, `a tool`, `server -
# tool (MCP)`), `approve plan`, `approve N new project MCP ...`, `approve message from ...`. A job
# whose `state` reads `blocked` can also hold the worker's own words from its last turn, even
# starting with "approve" (seen live: `approve Write for worker <id>: run ...`, written by a manager
# about its worker), so there only these forms count, a display name being at most two words; a
# job still `working` with `tempo` blocked is on a live prompt, where any `approve ` is Claude
# Code's. A misreading says "waiting for an answer", whose next step still helps.
_SYSTEM_APPROVAL_RE = re.compile(
    r"approve (?:plan$|\d+ new project MCP|message from |(?:a tool|mcp__[\w-]+"
    r"|[A-Z][\w-]*(?: [\w-]+)?|[^:]*\(MCP\))(?::|$))")
_MCP_FORM_RE = re.compile(r"approve \d+ new project MCP")
_MCP_LABEL_RE = re.compile(r"approve \d+ new project MCP servers?\b")
_LABEL_CHARS_RE = re.compile(r"[A-Za-z0-9 _.()\-]+")
# Words before the command word that only change when or whether it runs.
_RESERVED = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{"})
# `claude <subcommand>` never starts a background session, whatever else its line holds.
_SUBCOMMANDS = frozenset({"agents", "attach", "config", "doctor", "install", "logs", "mcp",
                          "plugin", "rm", "stop", "update"})

PERMISSION = "permission"
QUESTION = "question"
WAITING_PROMPT = "waiting-prompt"
ERROR = "error"
UNKNOWN = "unknown"
FAILED = "failed"
STALLED = "stalled"
LOW_MEMORY = "low_memory"
TOOL_WAIT = "tool_wait"
DELIVERED_WAITING = "delivered-waiting"
DELIVERED = "delivered"
WORKING = "working"
STOPPED = "stopped"  # by this session, or after it delivered: said nothing of
STOPPED_OUTSIDE = "stopped-outside"  # before it finished, and by no command of this session
CRASHED = "crashed"
RESTART_LOOP = "restart-loop"
GONE = "gone"

TROUBLE = frozenset({PERMISSION, QUESTION, WAITING_PROMPT, ERROR, UNKNOWN, FAILED, STALLED,
                     LOW_MEMORY, TOOL_WAIT, STOPPED_OUTSIDE, CRASHED, RESTART_LOOP, GONE})
INFORMATION = frozenset({DELIVERED_WAITING, DELIVERED})
# A gate row whose job can still end without a word of its own: the job file that disappears is a
# worker gone. `crashed`, then `resuming` and `running` (read as `working` while `tempo` is active)
# are a process that died and the restart Claude Code makes of it (2.1.328, measured).
LIVE_IDENTITIES = ("working/", "blocked/", "crashed/", "running/", "resuming/")
GONE_IDENTITY = "gone//"
# Classes after which a stop or a removal is the end of a worker that already said how it ended.
_ENDED_CLASSES = frozenset({DELIVERED, DELIVERED_WAITING, FAILED, STOPPED, STOPPED_OUTSIDE, GONE})


# --- the link ----------------------------------------------------------------------------------


def command_launches(command: object) -> bool:
    return count_launches(command) > 0


def count_launches(command: object) -> int:
    """Whether a segment of this command runs `claude` with `--bg` or `--background` among its own
    options, before any `--` and not as a quoted value: a grep naming the flag, an echo, or a prompt
    mentioning it is no launch."""
    if not isinstance(command, str):
        return 0
    plain = command.replace("\\\n", "").replace('"', "").replace("'", "").replace("\\", "")
    if "claude" not in plain or not ("--bg" in plain or "--background" in plain):
        return 0
    from . import commands, pre_bash

    try:
        segments = commands.lex(pre_bash._without_substitutions(command)).segments
        return sum(1 for segment in segments if _segment_launches(segment, pre_bash))
    except Exception:  # never a reason to fail a turn: this call is simply not read as a launch
        return 0


def _segment_launches(segment, pre_bash) -> bool:
    words = [word.text for word in segment.words]
    while words and (words[0] in _RESERVED or not words[0].strip("(")):
        words = words[1:]
    if words:
        words[0] = words[0].lstrip("(")
    found = pre_bash._command_words(words)
    if not found or found[0].rsplit("/", 1)[-1] != "claude":
        return False
    options = found[1:found.index("--", 1)] if "--" in found[1:] else found[1:]
    if not options or options[0] in _SUBCOMMANDS:
        return False
    flags = {flag for flag in ("--bg", "--background") if flag in options}
    if not flags:
        return False
    as_words = [word for word in segment.words if word.text in flags]
    return not as_words or any(not word.quoted for word in as_words)


_STOPPING = frozenset({"stop", "rm"})
_TARGET_MAX = 64


def stop_targets(command: object) -> set[str]:
    """The workers a command stops or removes itself: each word after `claude stop` or `claude rm`
    in a segment whose command word is `claude`, a short id or a name. An echo, a grep or a quoted
    mention names none."""
    if not isinstance(command, str) or "claude" not in command \
            or ("stop" not in command and "rm" not in command):
        return set()
    from . import commands, pre_bash

    targets: set[str] = set()
    try:
        segments = commands.lex(pre_bash._without_substitutions(command)).segments
    except Exception:  # never a reason to fail a turn: this call simply stops nothing
        return targets
    for segment in segments:
        words = [word.text for word in segment.words]
        while words and (words[0] in _RESERVED or not words[0].strip("(")):
            words = words[1:]
        if words:
            words[0] = words[0].lstrip("(")
        try:
            found = pre_bash._command_words(words)
        except Exception:
            continue
        if len(found) < 3 or found[0].rsplit("/", 1)[-1] != "claude" or found[1] not in _STOPPING:
            continue
        targets.update(word.strip("()") for word in found[2:]
                       if word and not word.startswith("-") and len(word) <= _TARGET_MAX)
    targets.discard("")
    return targets


def settle(worker: dict, prior: object, targets: dict[str, float | None],
           launched_at: object = None, launch_end: object = None) -> dict:
    """A stopped worker is told only when it stopped before it finished and no command of this
    session stopped it (the field test: a person's `claude stop` left the manager waiting on it).
    `prior` is the identity last told or recorded; `targets` what this session's own `claude stop`
    and `claude rm` named, with when. Only a stop proven later than this worker's launch counts,
    since a name can be reused: one with no time, or in the launching call itself, proves
    nothing."""
    if worker["class"] not in (STOPPED, GONE):
        return worker
    parts = prior.split("/") if isinstance(prior, str) else []
    ended = len(parts) > 1 and parts[1] in _ENDED_CLASSES
    after = launch_end if isinstance(launch_end, (int, float)) else launched_at

    def after_launch(when: object) -> bool:
        return isinstance(when, (int, float)) and isinstance(after, (int, float)) and when > after

    own = any(value in targets and after_launch(targets[value])
              for value in (worker["short"], worker.get("name"), worker.get("job_name")) if value)
    if ended or own:
        return {**worker, "class": STOPPED}
    return {**worker, "class": STOPPED_OUTSIDE if worker["class"] == STOPPED else GONE}


# What Claude Code writes into a background session's own transcript, as a meta user entry, when
# it restarts the session after its process died (2.1.328, a SIGKILLed worker), about 14 s after.
RESTART_NOTE = b"this session was automatically restarted after its process exited unexpectedly"
RESTART_STATES = frozenset({"resuming", "running"})
RESTART_IDENTITIES = ("resuming/", "running/")
_RESTART_TAIL_BYTES = 1 << 18
LOOP_WINDOW_SECONDS = 900
LOOP_RESTARTS = 3
_SESSION_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{7,63}")


def restarted_since(projects_root, data: dict, since: float,
                    pending: bool = False) -> float | None:
    """When a job that reads `resuming` or `running` was restarted after its process died, by the
    note in the end of its own transcript, if that is after `since`; else None. Read only for
    those two words, which a fresh launch and a resumed worker never showed, so the 10 s of
    `crashed` a check can miss still come to light, and for a working job whose last look read
    one of them (`pending`): the note can land after that look, and the job be working again by
    the next."""
    if data.get("state") not in RESTART_STATES \
            and not (pending and effective_state(data) == "working"):
        return None
    times = _restart_times(projects_root, data)
    when = times[-1] if times else None
    return when if when is not None and when >= since else None


def restart_times(projects_root, data: dict, since: float, now: float) -> list[float]:
    """Native restart notes in this worker's last 15 minutes, after its launch less slack.
    Like restarted_since, read only the last 256 KB of its own regular transcript file."""
    lower = max(since, now - LOOP_WINDOW_SECONDS)
    return sorted(when for when in _restart_times(projects_root, data) if lower <= when <= now)


def _transcript_tail(projects_root, data: dict, *, metadata: dict | None = None) -> bytes:
    """Only the last 256 KB of this worker's own regular transcript file."""
    session_id = data.get("sessionId")
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        return b""
    try:
        found = sorted(Path(projects_root).glob(f"*/{session_id}.jsonl"))[:1]
        if not found:
            return b""
        info = os.stat(found[0])
        if not stat.S_ISREG(info.st_mode):
            return b""  # a FIFO with no writer would hold the open for ever
        got = read_regular_range(found[0], max(0, info.st_size - _RESTART_TAIL_BYTES),
                                 _RESTART_TAIL_BYTES)
        if got is None:
            return b""
        if metadata is not None:
            metadata["mtime"] = info.st_mtime
        return got[0]
    except OSError:
        return b""


def _restart_times(projects_root, data: dict) -> list[float]:
    times = []
    for raw in _transcript_tail(projects_root, data).split(b"\n"):
        if RESTART_NOTE not in raw:
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user" or not entry.get("isMeta"):
            continue  # the words quoted by someone, not the note
        when = _instant(entry.get("timestamp"))
        if when is not None:
            times.append(when)
    return times


# Claude Code's own words when it stops a background command for low memory (2.1.318)
REAPED_WORDS = b"was stopped because the system is running low on memory"
_PARTIAL_NOTICE_SECONDS = 120


def reaped_notice_since(projects_root, data: dict, launch: float,
                        handled: list[str] | tuple = (), *, now: float) -> bool:
    """For the gate: an unrecorded notice since launch less slack, including a final line
    still being written for up to 120 s. Only native notice word lines are JSON-decoded."""
    metadata: dict = {}
    tail = _transcript_tail(projects_root, data, metadata=metadata)
    lines = tail.split(b"\n")
    if lines[-1] and now - metadata["mtime"] <= _PARTIAL_NOTICE_SECONDS:
        return True  # its notice words may not have been written yet
    for raw in lines[:-1]:
        if REAPED_WORDS not in raw:
            continue
        tasks = re.findall(rb"<task-id>\s*([a-z0-9]{1,32})\s*</task-id>", raw)
        if tasks and all(task.decode("ascii") in handled for task in tasks):
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        when = _instant(entry.get("timestamp")) if isinstance(entry, dict) else None
        if when is not None and when >= launch - LAUNCH_SLACK_SECONDS:
            return True
    return False


def gone_view(short: str, name: str | None) -> dict:
    """A worker whose job file was removed while the last look found it live. Its job's own name
    is gone with the file: a job renamed after its launch and removed by the new name reads as
    removed by someone else (a stated limit, 4.14.5)."""
    clean = name_of({}, short, name)
    return {"short": short, "name": clean, "class": GONE, "label": None, "age": 0.0,
            "identity": GONE_IDENTITY}


def launched_ids(text: object) -> dict[str, str | None]:
    """Each worker a launch's result names at a line start (`backgrounded · X · name`, else one
    of the hints after it, since a `| tail -1` leaves only the last: 33 of 85 real launches), with
    its name when printed."""
    if not isinstance(text, str):
        return {}
    found: dict[str, str | None] = {}
    for match in _BACKGROUNDED_RE.finditer(text):
        name = match.group(2)
        found[match.group(1)] = _LAUNCH_NOTE_RE.sub("", name) if name else name
    for match in _HINT_RE.finditer(text):
        found.setdefault(match.group(1), None)
    return found


def payload_launches(payload: dict) -> dict[str, str | None]:
    """The workers a PostToolUse payload's own Bash call launched: the one read that does not
    wait for the transcript."""
    if payload.get("tool_name") != "Bash":
        return {}
    tool_input = payload.get("tool_input")
    response = payload.get("tool_response")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    stdout = response.get("stdout") if isinstance(response, dict) else response
    if not command_launches(command):
        return {}
    return launched_ids(stdout)


def job_file(jobs_root: Path | str, short: str) -> str:
    return os.path.join(jobs_root, short, "state.json")


def job_signature(path: str) -> list[int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return [info.st_mtime_ns, info.st_size]


def job_gone(path: str) -> bool:
    """Only a job file that is really not there: a stat that fails for any other reason says
    nothing about the worker."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


# How deep a job file, a settings file or an answer from `claude agents` may nest. None comes close,
# and every supported Python parses this far, so too deep means this number on all of them. The
# interpreter's own limit differs: about 1,000 on 3.11, under 10,000 on 3.12 and 3.13, and on 3.14
# and later whatever the stack holds: under 20,000 on one build, past 100,000 on another.
MAX_JSON_DEPTH = 256
# An unfinished string runs to the end of the text, so a file cut off mid-write is one pass over it:
# failing there would start again at each escaped quote inside, 17 s for 80 KB.
_JSON_STRING_OR_BRACKET = re.compile(r'"[^"\\]*+(?:\\.?[^"\\]*+)*+(?:"|\Z)|[\[\]{}]', re.DOTALL)


def loads_bounded(raw: bytes | str) -> object:
    """json.loads, raising ValueError for JSON nested past MAX_JSON_DEPTH."""
    text = raw if isinstance(raw, str) else raw.decode(json.detect_encoding(raw), "surrogatepass")
    depth = 0
    for found in _JSON_STRING_OR_BRACKET.finditer(text):
        token = found.group()
        if token in ("[", "{"):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError(f"nested past {MAX_JSON_DEPTH} levels")
        elif token in ("]", "}"):
            depth -= 1
    return json.loads(text)


def _open_regular(path: str | os.PathLike) -> tuple[int, os.stat_result] | None:
    """A read-only descriptor and its fstat for a regular file, or None: missing, unreadable, or
    not a regular file. The open does not block and the check is on the open descriptor, so a pipe
    swapped in after any earlier look at the path never holds a read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return fd, st


def read_regular_range(path: str | os.PathLike, offset: int, length: int | None
                       ) -> tuple[bytes, os.stat_result] | None:
    """Up to `length` bytes from `offset` of a regular file (to its end when `length` is None),
    with the descriptor's stat, or None when the file cannot be opened or is not a regular file
    (docs/DESIGN.md 4.14.5). A read error after the open is an OSError for the caller."""
    opened = _open_regular(path)
    if opened is None:
        return None
    fd, st = opened
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        parts: list[bytes] = []
        left = length
        while left is None or left > 0:
            part = os.read(fd, 1 << 20 if left is None else min(left, 1 << 20))
            if not part:
                break
            parts.append(part)
            if left is not None:
                left -= len(part)
        return b"".join(parts), st
    finally:
        os.close(fd)


def read_regular_bytes(path: str | os.PathLike, limit: int) -> bytes | None:
    """The bytes of a regular file of at most `limit` bytes, or None: missing, unreadable, not a
    regular file, or larger."""
    opened = _open_regular(path)
    if opened is None:
        return None
    fd, st = opened
    try:
        if st.st_size > limit:
            return None
        raw = os.read(fd, limit + 1)
        return raw if len(raw) <= limit else None
    except OSError:
        return None
    finally:
        os.close(fd)


def iter_regular_lines(path: str | os.PathLike):
    """The lines (bytes, newline kept) of a regular file; nothing for any other kind of file. An
    OSError on the open or a read reaches the caller."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        rest = b""
        while True:
            part = os.read(fd, 1 << 20)
            if not part:
                break
            rest += part
            *lines, rest = rest.split(b"\n")
            for line in lines:
                yield line + b"\n"
        if rest:
            yield rest
    finally:
        os.close(fd)


def read_job(path: str) -> dict | None:
    """A job file as a dict, or None: missing, over 1 MB, unreadable, not a regular file (a pipe
    with no writer never answers), nested too deep, or not a JSON object."""
    raw = read_regular_bytes(path, _JOB_FILE_BYTES)
    if raw is None:
        return None
    try:
        data = loads_bounded(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _instant(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    from datetime import datetime  # not on the per-call path with nothing new

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def created_during(data: dict, start: object, end: object) -> bool:
    """Provenance: the job was created inside the launching call's own time window. A real launch
    line printing an older id links nothing; a job with no readable time links nothing."""
    created = _instant(data.get("createdAt"))
    if created is None or not isinstance(start, (int, float)) \
            or not isinstance(end, (int, float)):
        return False
    return start - LAUNCH_SLACK_SECONDS <= created <= end + LAUNCH_SLACK_SECONDS


# --- what a job file says ----------------------------------------------------------------------


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def effective_state(data: dict) -> object:
    """The job's state as it is now. `state` is set when a turn ends, so it can be stale, and
    `tempo` is live: a worker on a permission prompt reads `state: working, tempo: blocked`
    (2.1.318, seen live; the field worker read `state: blocked` from its earlier question all
    night), and one given a new prompt after delivering reads `state: done, tempo: active`. Only
    a job that ended keeps its word."""
    word = data.get("state")
    if word in ("stopped", "failed"):
        return word
    tempo = data.get("tempo")
    if tempo == "blocked":
        return "blocked"
    if tempo == "active":
        return "working"
    return word


# Claude Code kills such a task at its own idle timeout (1800 s by default, 2.1.319) and wakes the
# worker, so this mark must come well before that to help. Of 1,577 MCP calls on one machine in 14
# days, 7 ran past 10 minutes, 3 of those in background sessions.
MCP_TASK_WAIT_SECONDS = 600.0


def idle_on_mcp_task(data: dict) -> bool:
    """A worker whose turn ended on an MCP call moved to the background, as Claude Code does with
    one still running after 120 s (2.1.319, a real worker): `working / idle`, `inFlight.kinds`
    holding `mcp_task`. Only that task's end wakes it, unless its own cron does."""
    if data.get("state") != "working" or data.get("tempo") != "idle":
        return False
    flight = data.get("inFlight")
    kinds = flight.get("kinds") if isinstance(flight, dict) else None
    return isinstance(kinds, list) and "mcp_task" in kinds and "session_cron" not in kinds


def classify(data: dict) -> tuple[str | None, str | None]:
    """(class, label) of a job file, the worker's own words never in either. Precedence for a
    blocked job: a permission prompt, then `awaiting input`, `send a prompt to start`, an API
    error, a delivered result, the worker's free text, unknown. None when the state word is not
    one this reads."""
    word = effective_state(data)
    needs = _text(data.get("needs")).strip()
    output = data.get("output")
    result = output.get("result") if isinstance(output, dict) else None
    if word == "blocked":
        # `state` says whether `needs` can hold the worker's words from its last turn (above)
        turn_ended = data.get("state") == "blocked" or data.get("tempo") != "blocked"
        if needs.startswith("approve ") and (not turn_ended or _SYSTEM_APPROVAL_RE.match(needs)):
            return PERMISSION, _permission_label(needs)
        if needs.startswith("awaiting input"):
            return QUESTION, None
        if needs.startswith("send a prompt to start"):
            return WAITING_PROMPT, None
        if "API Error" in _text(data.get("detail")):
            return ERROR, None
        if result and turn_ended:
            return DELIVERED_WAITING, None
        return (QUESTION, None) if needs else (UNKNOWN, None)
    if word == "done":
        return DELIVERED, None
    if word == "failed":
        return FAILED, None
    if word == "working":
        return WORKING, None
    if word == "stopped":
        return STOPPED, None
    if word == "crashed":
        return CRASHED, None
    return None, None


def _permission_label(needs: str) -> str:
    """The text before the first `:`, which holds the tool; its description is withheld. Anything
    but plain words reads `approve`."""
    if needs.startswith("approve message from "):
        return "approve message from another session"  # what follows is the sender's claim
    if _MCP_FORM_RE.match(needs):
        mcp = _MCP_LABEL_RE.match(needs)  # the server names after it can be anything
        return mcp.group(0) if mcp is not None else "approve"
    label = _CONTROL_RE.sub("", needs.partition(":")[0]).strip()
    if len(label) > _LABEL_MAX or not _LABEL_CHARS_RE.fullmatch(label):
        return "approve"
    return label


def identity(data: dict, cls: str | None = None) -> str:
    """What must change for a worker to be told about again: state word, class, and the digest of
    `needs`, so a second prompt of the same tool or a new question counts and a touch of the file
    does not."""
    cls = classify(data)[0] if cls is None else cls
    word = effective_state(data)
    if data.get("state") in RESTART_STATES and word == "working":
        word = data["state"]  # read as working while active, and still a restart to check
    needs = _text(data.get("needs")) if word == "blocked" else ""  # else it is a stale leftover
    if needs:
        import hashlib  # only for a job file that changed

        digest = hashlib.sha256(needs.encode("utf-8", "replace")).hexdigest()[:8]
    else:
        digest = ""
    return f"{_text(word)}/{cls}/{digest}"


def name_of(data: dict, short: str, printed: str | None = None) -> str:
    # the launch result's own name first: the job's can be renamed later, from what it was told
    value = printed if isinstance(printed, str) and printed else data.get("name")
    if not isinstance(value, str):
        return "worker"
    clean = " ".join(_CONTROL_RE.sub(" ", _ANSI_RE.sub("", value)).split())
    if "/" in clean or "\\" in clean:
        return "worker"  # what looks like a path stays out of a hook line
    return clean[:_NAME_MAX] or "worker"



def view(short: str, path: str, data: dict, now: float, printed: str | None = None) -> dict | None:
    """One worker as the channels need it, or None when its state word is not one this reads."""
    cls, label = classify(data)
    if cls is None:
        return None
    try:
        age = max(0.0, now - os.stat(path).st_mtime)
    except OSError:
        age = 0.0
    job_name = data.get("name") if isinstance(data.get("name"), str) else None
    session_id = data.get("sessionId") if isinstance(data.get("sessionId"), str) else None
    worker = {"short": short, "name": name_of(data, short, printed), "class": cls, "label": label,
              "age": age, "identity": identity(data, cls), "job_name": job_name,
              "session_id": session_id}
    if cls == CRASHED:
        worker["restart_at"] = now - age  # its restart note follows within seconds
    return worker


def is_silent_first_look(worker: dict) -> bool:
    cls = worker["class"]
    if cls in TROUBLE:
        return worker["age"] > FIRST_LOOK_TROUBLE_SECONDS
    if cls in INFORMATION:
        return worker["age"] > FIRST_LOOK_DELIVERED_SECONDS
    return True


def due(told: dict, observed: list[dict], finishes: dict | None = None,
        loops: dict | None = None, commands: dict | None = None
        ) -> tuple[list[dict], dict[str, str]]:
    """Which observed workers must be told (trouble first, oldest change first) and which to
    record without a line. `told` is the live store's per-worker last identity (4.14.6 rule 3):
    a line is due when the observed identity differs from it and means something. `finishes` holds
    how many times each was told delivering since its last trouble: a worker that wakes on its
    own cron finishes every hour, so its second finish says so and later ones are recorded.
    `loops` holds counts actually delivered, and `commands` the low-memory task ids already
    handled; both are rechecked under the same lock before rendering.
    """
    lines: list[dict] = []
    quiet: dict[str, str] = {}
    finishes = finishes or {}
    loops = loops if isinstance(loops, dict) else {}
    commands = commands if isinstance(commands, dict) else {}
    for worker in observed:
        short = worker["short"]
        handled = commands.get(short)
        if worker.get("command_task") and isinstance(handled, list) \
                and worker["command_task"] in handled:
            continue  # rechecked under the delivery lock, across channels and later states
        known = told.get(short)
        if known == worker["identity"]:
            continue
        told_finishing = finishes.get(short, 0)
        if known is None and is_silent_first_look(worker):
            quiet[short] = worker["identity"]
        elif worker["class"] == RESTART_LOOP and isinstance(loops.get(short), int) \
                and worker["loop_count"] < 2 * loops[short]:
            quiet[short] = worker["identity"]
        elif worker["class"] == DELIVERED and told_finishing >= 2:
            quiet[short] = worker["identity"]
        elif worker["class"] in TROUBLE or worker["class"] in INFORMATION:
            lines.append({**worker, "finishes": told_finishing}
                         if worker["class"] == DELIVERED else worker)
        else:
            quiet[short] = worker["identity"]
    lines.sort(key=lambda w: (w["class"] not in TROUBLE, -w["age"]))
    return lines, quiet


# --- the words ---------------------------------------------------------------------------------


def age_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 120:
        return f"{int(seconds)}s"
    if seconds < 7200:
        return f"{int(seconds // 60)}m"
    if seconds < 172800:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def reason_words(cls: str, label: str | None = None) -> str:
    """What a class means, without the worker's own words."""
    if cls == PERMISSION:
        return f"waiting for a permission approval ({label})" if label \
            else "waiting for a permission approval"
    if cls == TOOL_WAIT:
        return f"no result from one {label or 'tool'} call"
    return {
        QUESTION: "waiting for an answer",
        WAITING_PROMPT: "waits for its first prompt",
        ERROR: "stopped on an API error",
        UNKNOWN: "the reason is not recorded",
        DELIVERED_WAITING: "delivered, waiting on a decision",
    }.get(cls, cls)


def line(worker: dict) -> str:
    """docs/DESIGN.md 4.14.5: one worker's change, with the action that helps. Fixed words, the
    short id and name its own launch result printed, and a permission's tool."""
    cls = worker["class"]
    who = f"WORKER {worker['name']} ({worker['short']})"
    short = worker["short"]
    age = age_text(worker["age"])
    if cls == PERMISSION:
        return (f"{who} blocked {age}: {reason_words(cls, worker.get('label'))}. A person must "
                f"approve it: claude attach {short}")
    if cls == QUESTION:
        return f"{who} blocked {age}: {reason_words(cls)}. Reply with SendMessage, or: " \
               f"claude attach {short}"
    if cls == WAITING_PROMPT:
        return f"{who} {reason_words(cls)}: claude attach {short}"
    if cls == ERROR:
        return f"{who} blocked {age}: {reason_words(cls)}: claude logs {short}"
    if cls == UNKNOWN:
        return f"{who} blocked {age}; {reason_words(cls)}: claude attach {short}"
    if cls == FAILED:
        return f"{who} failed {age} ago: claude logs {short}"
    if cls == LOW_MEMORY:
        return (f"{who} lost a background command {age} ago: Claude Code stopped it because the "
                "system ran low on memory. The worker wakes with that notice; check that it "
                f"reruns or reports the work: claude logs {short}")
    if cls == STALLED:
        if worker.get("stdin"):
            return (f"{who} stalled: idle {age} on a background command that waits on stdin, and "
                    f"nothing will wake it: claude attach {short}")
        # only the command's own files are seen, and it may end yet
        return (f"{who} idle {age}: its background command's output has not changed. It may be "
                f"hung or writing elsewhere, and only its end would wake the worker. Check before "
                f"stopping it: claude attach {short}")
    if cls == TOOL_WAIT:
        return (f"{who} has had {reason_words(cls, worker.get('label'))} for {age}. It may be "
                f"stuck on something outside Claude Code, such as a dialog or a prompt a tool "
                f"opened, or just slow: claude attach {short}")
    if cls == STOPPED_OUTSIDE:
        return (f"{who} was stopped {age} ago before it finished, not by a claude stop this "
                f"session ran: claude logs {short}")
    if cls == RESTART_LOOP:
        span = age_text(worker["loop_span"])
        return (f"{who} restarted {worker['loop_count']} times in {span}: something keeps ending "
                f"its process, and each restart may run its last step again. Find what kills it "
                f"before it repeats more work: claude logs {short}")
    if cls == CRASHED:
        return (f"{who} exited unexpectedly {age} ago. Claude Code restarts such a worker by "
                f"itself, and it may run its last step again: claude logs {short}")
    if cls == GONE:
        return (f"{who} is gone: its job was removed before it finished, not by a claude rm this "
                f"session ran. Nothing more will come from it; relaunch it if the work is still "
                f"needed")
    if cls == DELIVERED_WAITING:
        return f"{who} delivered {age} ago and waits for your reply: claude logs {short}"
    if worker.get("finishes"):
        return (f"{who} finished again {age} ago. It may wake on its own schedule, so its later "
                f"finishes are not told: claude logs {short}")
    return f"{who} finished {age} ago: claude logs {short}"


def save_told(record: dict, known, quiet: dict[str, str], shown: list[dict]) -> None:
    """Into the session's record in the live store, inside the claim's lock: the identities just
    recorded or told, and how many times each worker was told delivering since its last trouble.
    Only the workers still `known` stay."""
    table = record.get("workers") if isinstance(record.get("workers"), dict) else {}
    counts = record.get("worker_finishes") if isinstance(record.get("worker_finishes"), dict) \
        else {}
    table = {**table, **quiet, **{w["short"]: w["identity"] for w in shown}}
    restarts = record.get("worker_restarts") if isinstance(record.get("worker_restarts"), dict) \
        else {}
    loops = record.get("worker_loops") if isinstance(record.get("worker_loops"), dict) else {}
    commands = record.get("worker_commands") if isinstance(record.get("worker_commands"), dict) \
        else {}

    def remember(short: str, task: str) -> None:
        handled = commands.get(short)
        handled = list(handled) if isinstance(handled, list) else []
        if task not in handled:
            handled.append(task)
        commands[short] = handled

    for short, value in quiet.items():
        if value.startswith(f"working/{LOW_MEMORY}/"):
            remember(short, value.rsplit("/", 1)[-1])
    for worker in shown:
        if worker.get("command_task"):
            remember(worker["short"], worker["command_task"])
        if worker["class"] == RESTART_LOOP:
            loops[worker["short"]] = worker["loop_count"]
        if worker["class"] in (CRASHED, RESTART_LOOP):
            at = worker.get("restart_at")
            restarts[worker["short"]] = at if isinstance(at, (int, float)) else None
        if worker["class"] == DELIVERED:
            count = counts.get(worker["short"])
            counts[worker["short"]] = (count if isinstance(count, int) else 0) + 1
        elif worker["class"] in TROUBLE:
            counts.pop(worker["short"], None)
    record["workers"] = {short: value for short, value in table.items() if short in known}
    record["worker_finishes"] = {short: value for short, value in counts.items()
                                 if short in known}
    record["worker_restarts"] = {short: value for short, value in restarts.items()
                                 if short in known}
    record["worker_loops"] = {short: value for short, value in loops.items() if short in known}
    record["worker_commands"] = {short: value for short, value in commands.items()
                                 if short in known}
