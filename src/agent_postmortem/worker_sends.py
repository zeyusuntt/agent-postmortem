"""Read launched workers' SendMessage outcomes without retaining their message text.

Called inside the shared delivery claim, so concurrent hooks and watchers always read from the
latest committed cursor. Only one worker transcript is opened in a check.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

from . import markers, returns, stalls, workers

READ_BYTES = 4 << 20
ADDRESSES_KEPT = 16
# a send whose result never came (an interrupted call) is kept this long and this many per worker
USES_KEPT = 64
USE_SECONDS = 86400.0
_REF = re.compile(r" \[[^\[\]\r\n]*\]$")
_NUMBER = re.compile(r" \(\d+\)$")


def manager(main_path: Path, *, inventory=None) -> dict | None:
    """The manager's own live process record, never a worker job's bridge id."""
    if inventory is not None:
        for data in inventory.manager_records:
            if data.get("sessionId") == main_path.stem:
                found = _manager(data)
                if found is not None:
                    return found
        return None
    try:
        files = sorted(stalls.default_sessions_root(main_path).glob("*.json"))[:200]
    except OSError:
        return None
    for path in files:
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("sessionId") != main_path.stem:
                continue
            pid = data.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 \
                    or path.stem != str(pid):
                continue
            try:
                os.kill(pid, 0)
            except PermissionError:
                pass
            found = _manager(data)
            if found is not None:
                return found
        except (OSError, ValueError, UnicodeError, RecursionError):
            continue
    return None


def _manager(data: dict) -> dict | None:
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    addresses = []
    for key, prefix in (("messagingSocketPath", "uds:"), ("bridgeSessionId", "bridge:")):
        value = data.get(key)
        if isinstance(value, str) and value:
            addresses.append(prefix + value)
    return {"name": _normal(name), "addresses": addresses}


def _normal(name: str) -> str:
    return _REF.sub("", name)


def _plain(target: str) -> bool:
    return target != "main" and not target.startswith(("uds:", "bridge:")) \
        and not re.fullmatch(r"[0-9a-f]{17}", target)


def _target(target: object, own: dict, history: list[str]) -> str | None:
    if not isinstance(target, str):
        return None
    if target in own["addresses"]:
        return "current"
    if target in history:
        return "old"
    clean = _normal(target)
    if clean == own["name"]:
        return "current"
    if _NUMBER.sub("", clean) == _NUMBER.sub("", own["name"]):
        return "similar"
    return None


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def _destination(target: str) -> dict:
    if target.startswith(("uds:", "bridge:")):
        return {"address": _fingerprint(target)}
    return {"name_token": _fingerprint(_normal(target)),
            "base_token": _fingerprint(_NUMBER.sub("", _normal(target))),
            "plain": _plain(_normal(target))}


def _current_target(use: dict, own: dict, history: list[str]) -> str | None:
    if "address" in use:
        if use["address"] in {_fingerprint(a) for a in own["addresses"]}:
            return "current"
        if use["address"] in {_fingerprint(a) for a in history}:
            return "old"
        return None
    if use.get("name_token") == _fingerprint(own["name"]):
        return "current"
    if use.get("base_token") == _fingerprint(_NUMBER.sub("", own["name"])):
        return "similar"
    return None


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _reason(text: str) -> str:
    if markers.send_queued_offline(text):
        # `success` true, yet a running session is never the offline one: not delivered
        return "it was queued for an offline session of that name"
    if re.search(r"No agent named .+ is reachable", text, re.I):
        return "no session of that name was reachable"
    if re.search(r"\d+ agents are named ", text, re.I):
        return "the name matched more than one session"
    if "Failed to send to uds:" in text and "ENOENT" in text:
        return "its address was gone"
    return "the delivery failed"


def _blocks(entry: dict) -> list:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else entry.get("content")
    return content if isinstance(content, list) else []


def line(notice: dict, now: float) -> str:
    age = workers.age_text(max(0.0, now - notice["ts"]))
    prefix = f'WORKER {notice["name"]} ({notice["short"]})'
    if notice["kind"] == "failed":
        return (f'{prefix} sent this session a message {age} ago that was not delivered '
                f'({notice["reason"]}), and none after it: claude attach {notice["short"]}')
    target = "to an old address of this session" if notice["kind"] == "old" \
        else "to another session named like this one"
    return (f'{prefix} sent a message {age} ago {target}, not to this session, '
            f'so this session never got it: claude logs {notice["short"]}')


def refresh(record: dict, main_path: Path, jobs: dict[str, dict], *, deadline: float,
            inventory=None) -> list[dict]:
    """Rebase and read one queued worker under the delivery lock. No message or raw target is
    stored. A notice holds the cursor at its result until told; uses spanning reads keep only
    a digest, target class and timestamp. An over-limit line waits for the next state change."""
    own = manager(main_path, **({"inventory": inventory} if inventory is not None else {}))
    if own is None:
        return []  # no named live manager: do not consume sends
    history = record.get("worker_send_addresses")
    history = [x for x in history if isinstance(x, str)] if isinstance(history, list) else []
    for address in own["addresses"]:
        if address in history:
            history.remove(address)
        history.append(address)
    history = history[-ADDRESSES_KEPT:]
    record["worker_send_addresses"] = history
    cursors = record.get("worker_sends")
    cursors = cursors if isinstance(cursors, dict) else {}
    cursors = {s: c for s, c in cursors.items() if isinstance(s, str) and isinstance(c, dict)}
    record["worker_sends"] = cursors
    pending = record.get("worker_send_pending")
    queue = [x for x in pending if isinstance(x, str)] if isinstance(pending, list) else []
    for short, job in jobs.items():
        if short not in queue:
            queue.append(short)
        # minimal job identity for a queued read after the job's signature stops changing
        cursor = cursors.setdefault(short, {})
        session = job.get("sessionId")
        if cursor.get("sessionId") != session:
            if cursor.get("sessionId") is not None:
                # A check may have waited for another claim. Do not replace that newer cursor
                # using a stale job snapshot: confirm a changed session id under this lock.
                current = workers.read_job(
                    workers.job_file(main_path.parent.parent.parent / "jobs", short))
                if current is None or current.get("sessionId") != session:
                    continue
            cursors[short] = {"sessionId": session}
        cursors[short]["launch"] = job.get("launch")
        cursors[short]["name"] = workers.name_of({}, short, job.get("name"))
    while len(cursors) > workers.WORKERS_KEPT:
        cursors.pop(next(iter(cursors)))
    queue = [s for s in queue if s in cursors]
    if queue and time.monotonic() < deadline:
        short = queue.pop(0)
        cursor = cursors.get(short, {})
        more = _read(main_path.parent.parent, short, cursor, own, history)
        if more:
            queue.append(short)
        else:
            # at the end, or no way on (the transcript gone, a line too long): nothing stays held
            _release(cursor)
    record["worker_send_pending"] = queue[-workers.WORKERS_KEPT:]
    return [notice for cursor in cursors.values() for notice in _notices(cursor)
            if not notice.get("held")]


def _release(cursor: dict, uses: dict | None = None) -> None:
    """The read reached its end: failures held for a retry further on are due. The latest success
    stays only while a send made before it still waits for its result, whose failure it answers
    when that result comes in a later read."""
    for notice in _notices(cursor):
        notice.pop("held", None)
    uses = cursor.get("uses") if uses is None else uses
    success = cursor.get("success")
    if not (_order(success) and isinstance(uses, dict) and any(
            isinstance(u, dict) and "end" not in u and _order(u.get("order"))
            and u["order"] < success for u in uses.values())):
        cursor.pop("success", None)


def _order(value: object) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(isinstance(v, int) for v in value)


def _committed(end: int, due) -> int:
    """Where the cursor stays: at the first notice not yet told, else at the end of the read. A
    held notice lies behind the read and is kept in the store, so it does not stop the read."""
    return min([end, *[n["offset"] for n in due if not n.get("held")]])


def _notices(cursor: dict) -> list[dict]:
    due = cursor.get("due")
    return [n for n in due if isinstance(n, dict) and isinstance(n.get("key"), str)
            and isinstance(n.get("ts"), (int, float)) and isinstance(n.get("offset"), int)
            and n.get("kind") in ("failed", "old", "similar")
            and isinstance(n.get("name"), str) and isinstance(n.get("short"), str)
            and isinstance(n.get("reason"), str)] if isinstance(due, list) else []


def _read(projects: Path, short: str, cursor: dict, own: dict, history: list[str]) -> bool:
    session = cursor.get("sessionId")
    if not isinstance(session, str) or not workers._SESSION_ID_RE.fullmatch(session):
        return False
    try:
        found = sorted(projects.glob(f"*/{session}.jsonl"))[:1]
        if not found:
            return False
        info = found[0].stat()
        if not stat.S_ISREG(info.st_mode):
            return False
        now = time.time()
        first = not isinstance(cursor.get("offset"), int) or cursor["offset"] < 0
        offset = 0 if first else cursor["offset"]
        if first:
            launch = cursor.get("launch")
            offset = 0 if isinstance(launch, (float, int)) and now - launch <= 300 else info.st_size
            cursor["first_cutoff"] = now - 86400
            cursor["baseline_end"] = info.st_size
        elif cursor.get("inode") != info.st_ino or info.st_size < offset:
            offset = 0
            cursor.pop("uses", None)
            cursor.pop("due", None)
            cursor.pop("end", None)
            cursor.pop("success", None)
        with found[0].open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read(READ_BYTES)
    except OSError:
        return False
    end = chunk.rfind(b"\n") + 1
    cursor.update(inode=info.st_ino, offset=offset)
    if not end:
        # An incomplete or over-limit line must never cause an unbounded readline or hot loop.
        return False
    uses = cursor.get("uses")
    uses = {k: u for k, u in uses.items() if isinstance(k, str) and isinstance(u, dict)
            and isinstance(u.get("ts"), (int, float)) and isinstance(u.get("order"), list)
            and len(u["order"]) == 2
            and all(isinstance(v, int) for v in u["order"])
            and u.get("target") in ("current", "old", "similar")
            and ("end" not in u or isinstance(u["end"], int))} \
        if isinstance(uses, dict) else {}
    due = {n["key"]: n for n in _notices(cursor)}
    # a success in an earlier part of this read, which goes on in 4 MB parts to the end
    carried = cursor.get("success")
    successes: list[list[int]] = [carried] if isinstance(carried, list) and len(carried) == 2 \
        and all(isinstance(v, int) for v in carried) else []
    processed: set[str] = set()
    position = offset
    for raw in chunk[:end].splitlines(keepends=True):
        start = position
        position += len(raw)
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError, UnicodeError):
            continue
        if not isinstance(entry, dict):
            continue
        blocks = _blocks(entry)
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            if entry.get("type") == "assistant" and block.get("type") == "tool_use" \
                    and block.get("name") == "SendMessage":
                tool_id = block.get("id")
                inputs = block.get("input")
                when = workers._instant(entry.get("timestamp"))
                if not isinstance(tool_id, str) or not isinstance(inputs, dict) \
                        or not isinstance(inputs.get("message"), str) or when is None \
                        or returns.marks_subagent(inputs) \
                        or (start < cursor.get("baseline_end", 0)
                            and when < cursor.get("first_cutoff", 0)):
                    continue
                target = _target(inputs.get("to"), own, history)
                if target is None:
                    continue
                digest = _fingerprint(tool_id)
                uses[digest] = {"target": target, "ts": when, "order": [start, index],
                                **_destination(inputs["to"])}
            elif entry.get("type") == "user" and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id")
                if not isinstance(tool_id, str):
                    continue
                digest = _fingerprint(tool_id)
                use = uses.get(digest)
                if not isinstance(use, dict):
                    continue
                text = _text(block.get("content"))
                try:
                    outcome = json.loads(text)
                except (ValueError, RecursionError):
                    outcome = None
                if returns.subagent_result(outcome):
                    uses.pop(digest, None)  # a subagent's resume or queue: no send to a session
                    continue
                success = outcome.get("success") if isinstance(outcome, dict) else None
                said = outcome.get("message") if isinstance(outcome, dict) else None
                offline = success is True and markers.send_queued_offline(said)
                failed = block.get("is_error") is True or success is False or offline
                key = f"send:{short}:{digest}"
                processed.add(key)
                use["end"] = position
                target = _current_target(use, own, history)
                if success is True and not failed and target == "current":
                    successes.append(use["order"])
                elif target is not None and (failed or success is True and (
                        target == "old" or target == "similar" and use.get("plain") is True)):
                    error = outcome.get("message") if isinstance(outcome, dict) else text
                    due[key] = {"key": key, "short": short,
                                "name": workers.name_of({}, short, cursor.get("name")),
                                "ts": use["ts"], "kind": "failed" if failed else target,
                                "order": use["order"],
                                "reason": _reason(error if isinstance(error, str) else ""),
                                "offset": start}
    due = {k: n for k, n in due.items() if not (
        (k in processed or n.get("held")) and n["kind"] == "failed"
        and any(order > n.get("order", [-1, -1]) for order in successes))}
    more = offset + end < info.st_size and len(chunk) == READ_BYTES
    cursor["end"] = offset + end
    cursor["due"] = list(due.values())
    if successes:
        cursor["success"] = max(successes)
    if more:
        # a retry can lie past this part: a failure found here waits for the read's end
        for key in processed & due.keys():
            if due[key]["kind"] == "failed":
                due[key]["held"] = True
    else:
        _release(cursor, uses)
    cursor["offset"] = _committed(cursor["end"], due.values())
    cursor["uses"] = _bounded_uses({k: u for k, u in uses.items()
                                    if "end" not in u or u["end"] > cursor["offset"]}, now)
    return more


def _bounded_uses(uses: dict, now: float) -> dict:
    """At most USES_KEPT sends waiting for their result, none older than USE_SECONDS, the newest
    kept: an interrupted call never gets one, and the store is read on every transaction."""
    fresh = {k: u for k, u in uses.items()
             if isinstance(u.get("ts"), (int, float)) and u["ts"] >= now - USE_SECONDS}
    newest = sorted(fresh, key=lambda k: fresh[k]["ts"], reverse=True)[:USES_KEPT]
    return {k: fresh[k] for k in newest}


def finish(record: dict, shown: set[str], reported: set[str]) -> bool:
    """Commit only displayed notices. Return whether work keeps the next check open."""
    cursors = record.get("worker_sends")
    cursors = cursors if isinstance(cursors, dict) else {}
    pending = record.get("worker_send_pending")
    pending = pending if isinstance(pending, list) else []
    for short, cursor in cursors.items():
        if not isinstance(cursor, dict):
            continue
        due = [n for n in _notices(cursor) if n["key"] not in shown | reported]
        cursor["due"] = due
        if "end" in cursor:
            cursor["offset"] = _committed(cursor["end"], due)
            uses = cursor.get("uses")
            cursor["uses"] = {k: u for k, u in uses.items() if isinstance(u, dict)
                              and ("end" not in u or isinstance(u["end"], int)
                                   and u["end"] > cursor["offset"])} \
                if isinstance(uses, dict) else {}
            if cursor["offset"] >= cursor.get("baseline_end", float("inf")):
                cursor.pop("baseline_end", None)
                cursor.pop("first_cutoff", None)
        if due and short not in pending:
            pending.append(short)
    record["worker_send_pending"] = pending
    return bool(pending)
