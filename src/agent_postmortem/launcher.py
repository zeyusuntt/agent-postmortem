"""A background session's launcher, discovered once from bounded sibling transcript tails.

Only a live background session's own jobId starts a search. Discovery and recovery metadata
are saved under the live delivery lock; the hook records a notice only when it renders it.
"""

from __future__ import annotations

import stat
from pathlib import Path

from . import stalls, workers

_FILES = 50
_TAIL_BYTES = 256 << 10
_RETRY_SECONDS = 600.0
_UNSET = object()


class Check:
    __slots__ = ("session_id", "lost", "due")

    def __init__(self, session_id: str, lost: bool, due: bool):
        self.session_id = session_id
        self.lost = lost
        self.due = due


def _contents(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(block["text"] for block in value if isinstance(block, dict)
                         and block.get("type") == "text" and isinstance(block.get("text"), str))
    return ""


def _launched(path: Path, info, short: str) -> bool:
    try:  # non-blocking and checked on the open file: a swapped-in FIFO is refused
        read = workers.read_regular_range(path, max(0, info.st_size - _TAIL_BYTES), _TAIL_BYTES)
    except OSError:
        return False
    if read is None:
        return False
    raw = read[0]
    lines = raw.split(b"\n")
    if info.st_size > _TAIL_BYTES:
        lines = lines[1:]  # a partial first entry never proves a launch
    bash: set[str] = set()
    for line in lines:
        try:
            entry = workers.loads_bounded(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or entry.get("agentId") or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if entry.get("type") == "assistant" and block.get("type") == "tool_use":
                tool_input = block.get("input")
                if block.get("name") == "Bash" and isinstance(block.get("id"), str) \
                        and isinstance(tool_input, dict) \
                        and workers.command_launches(tool_input.get("command")):
                    bash.add(block["id"])
            elif entry.get("type") == "user" and block.get("type") == "tool_result" \
                    and isinstance(block.get("tool_use_id"), str) \
                    and block["tool_use_id"] in bash and not block.get("is_error"):
                text = _contents(block.get("content"))
                # Hints such as `claude logs X` name an id but do not establish this link.
                if any(match.group(1) == short and match.group(2)
                       for match in workers._BACKGROUNDED_RE.finditer(text)):
                    return True
    return False


def _find(main: Path, short: str) -> str | None:
    candidates = []
    try:
        for path in main.parent.iterdir():
            if path == main or path.suffix != ".jsonl":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                candidates.append((path, info))
    except OSError:
        return None
    newest = sorted(candidates, key=lambda row: (-row[1].st_mtime_ns, row[0].name))[:_FILES]
    for path, info in newest:
        if _launched(path, info, short):
            return path.stem
    return None


def _identity(main: Path, session_id: str, sessions: dict[str, dict]) -> dict:
    jobs = main.parent.parent.parent / "jobs"
    own = sessions.get(session_id, {}).get("jobId")
    if isinstance(own, str) and workers._SHORT_RE.fullmatch(own):
        paths = [jobs / own]
    else:
        try:
            paths = sorted(path for path in jobs.iterdir()
                           if workers._SHORT_RE.fullmatch(path.name))
        except OSError:
            paths = []
    for path in paths:
        job = workers.read_job(str(path / "state.json"))
        if job is not None and job.get("sessionId") == session_id:
            return {"session_id": session_id, "name": workers.name_of(job, path.name),
                    "short": path.name}
    return {"session_id": session_id, "name": "session", "short": "unknown"}


def _recover(record: dict, main: Path, now: float, *, publish: bool = False) -> None:
    """Under the delivery lock, consume each durable recovery fact at most once."""
    known = record.get("launcher")
    session_id = known.get("session_id") if isinstance(known, dict) else None
    if not isinstance(session_id, str):
        return
    from . import hook_gate

    marker = (hook_gate._publish_launcher_recovery(str(main), session_id) if publish
              else hook_gate._launcher_recovery(str(main)))
    if marker is not None and marker["session_id"] == session_id \
            and known.get("recovery_revision") != marker["revision"]:
        known.pop("told", None)
        known["recovery_revision"] = marker["revision"]
        record["seen"] = now


def prepare(main: Path | str, now: float, *, sessions=None, live_ids=_UNSET,
            inventory=None, gate_state: dict | None = None,
            recovery_changed: bool = False) -> Check | None:
    """Before the fast gate: no sibling transcript reads for an interactive session. A found
    link is permanent; a miss is retried no more than once per 600 seconds, even at an idle gate."""
    main = Path(main)
    root = stalls.default_sessions_root(main)
    if inventory is not None:
        sessions, live_ids = inventory.records, inventory.live_ids
    if sessions is None:
        inventory = stalls.session_inventory(root)
        sessions = inventory.records
        if live_ids is _UNSET:
            live_ids = inventory.live_ids
    own = sessions.get(main.stem, {})
    short = own.get("jobId")
    if own.get("kind") != "bg" or not isinstance(short, str) \
            or not workers._SHORT_RE.fullmatch(short):
        if gate_state is not None:
            gate_state.clear()
        return None

    def evaluate(record: dict, *, write: bool) -> tuple[Check | None, bool]:
        known = record.get("launcher")
        known = known if isinstance(known, dict) else {}
        session_id = known.get("session_id")
        if not isinstance(session_id, str):
            searched = known.get("searched_at")
            if isinstance(searched, (int, float)) and now - searched < _RETRY_SECONDS:
                return None, False
            if not write:
                return None, True
            known = {"searched_at": now}
            session_id = _find(main, short)
            if session_id is not None:
                known.update(_identity(main, session_id, sessions))
            record["launcher"] = known
            record["seen"] = now
        if session_id is None:
            return None, False
        ids = stalls.live_session_ids(root) if live_ids is _UNSET else live_ids
        lost = ids is not None and main.stem in ids and session_id not in ids
        recovered = ids is not None and session_id in ids and "told" in known
        if recovered and write:
            _recover(record, main, now, publish=True)
        return Check(session_id, lost, lost and known.get("told") is not True), recovered

    if gate_state is None:
        from . import live, state

        cache = state.read_cache(state.live_store_path())
        records = cache.get("sessions")
        record = records.get(live.session_key(main)) if isinstance(records, dict) else None
    else:
        # The per-session gate survives separate hook processes. Stable calls need
        # neither the shared store nor live's heavy session-key imports.
        record = {"launcher": gate_state}
    result, changed = evaluate(record if isinstance(record, dict) else {}, write=False)
    if changed or recovery_changed or (gate_state is not None and (
            gate_state.get("_pending") is True or (result is not None and result.due))):
        from . import live

        def update(current: dict) -> None:
            nonlocal result
            # An active fast gate can outlive the shared record's retention window.
            # Its found link is permanent, even after the bounded launch tail moves
            # on. Restore it only when the locked store has no launcher record.
            if not isinstance(current.get("launcher"), dict) and gate_state is not None \
                    and isinstance(gate_state.get("session_id"), str):
                current["launcher"] = {key: value for key, value in gate_state.items()
                                       if key != "_pending"}
                current["seen"] = now
            # Reread inside the shared lock: a newer recovery must never be
            # replaced by the older revision this hook saw before taking it.
            _recover(current, main, now)
            result, _changed = evaluate(current, write=True)
            if gate_state is not None:
                known = current.get("launcher")
                gate_state.clear()
                if isinstance(known, dict):
                    gate_state.update(known)

        # Re-evaluate the latest locked record: a concurrent hook may have searched or
        # delivered since the unlocked read. Stable calls never acquire this claim.
        live.claim_deliveries(main, [], before=update)
    if gate_state is not None:
        if result is not None and result.due:
            gate_state["_pending"] = True
        else:
            gate_state.pop("_pending", None)
    return result


def status_check(main: Path, now: float, *, cache: dict, sessions: dict,
                 live_ids: set[str] | None) -> Check | None:
    """A cached background link remains useful after its worker process exits. Only discovery
    needs the worker's own live background record; an unknown live inventory proves no loss."""
    from . import live

    records = cache.get("sessions")
    record = records.get(live.session_key(main)) if isinstance(records, dict) else None
    known = record.get("launcher") if isinstance(record, dict) else None
    session_id = known.get("session_id") if isinstance(known, dict) else None
    if isinstance(session_id, str):
        if live_ids is not None and session_id in live_ids and known.get("told") is True:
            def recovered(current: dict) -> None:
                launcher = current.get("launcher")
                if isinstance(launcher, dict) and launcher.get("session_id") == session_id:
                    if launcher.get("told") is True:
                        _recover(current, main, now, publish=True)

            live.claim_deliveries(main, [], before=recovered)
        return Check(session_id, live_ids is not None and session_id not in live_ids, False)
    return prepare(main, now, sessions=sessions, live_ids=live_ids)


def notice(record: dict, check: Check | None) -> str | None:
    """Inside the hook's existing delivery claim, immediately before rendering the line."""
    known = record.get("launcher")
    if check is None or not check.lost or not isinstance(known, dict) \
            or known.get("session_id") != check.session_id or known.get("told") is True:
        return None
    known["told"] = True
    name = workers.name_of({"name": known.get("name")}, "")
    short = known.get("short")
    short = short if isinstance(short, str) and workers._SHORT_RE.fullmatch(short) else "unknown"
    return (f"SUPERVISOR {name} ({short}), which launched this session, has no live process: "
            "it was stopped or exited, so nothing will read this session's result or answer its "
            "questions. Finish the step you are on and leave the result where a person will find "
            "it, or tell a person directly.")
