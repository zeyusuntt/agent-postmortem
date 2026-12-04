"""The worker states the plugin saw, kept after the job is gone (docs/DESIGN.md 4.14.8).

The live store keeps a worker's last state only, and a job file is removed with its job, so a
worker blocked for 6 hours and then removed left nothing to read afterwards (field test
2026-11-18). Every state change the per-call hook or the idle watcher records for a worker this
session launched is appended here, as one JSON line: when it was seen, since when the job file
said it, the launching session's id, the worker's short id and session id, the state word, the
class, and a permission's label (the tool's name, which the hook line prints too). Never the
worker's own words: no `needs`, `detail`, result, name or message.

One private file, `<state dir>/worker-events/events.jsonl`: the folder 0700, the file 0600,
opened relative to the verified folder. Appends go in under the live store's lock (the callers
hold it), so the writers never interleave; past MAX_BYTES, or once its first line is older than
MAX_AGE_SECONDS, it is rewritten with the lines of the last 30 days, the newest kept, in half the
size. Nothing here ever raises into a hook. Standard library only.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import state

MAX_BYTES = 5 << 20
MAX_AGE_SECONDS = 30 * 86400
_FOLDER = "worker-events"
_NAME = "events.jsonl"
_FIELDS = ("t", "since", "launcher", "short", "session", "state", "class", "label")
_HEAD_BYTES = 1024


def events_path() -> Path:
    return state.state_dir() / _FOLDER / _NAME


def row_of(worker: dict, launcher: str, now: float) -> dict:
    """One line for a worker the channels just recorded (workers.view's dict, or a gone one)."""
    age = worker.get("age")
    since = now - age if isinstance(age, (int, float)) and worker.get("class") != "gone" else now
    return {"t": round(now, 3), "since": round(since, 3), "launcher": launcher,
            "short": worker.get("short"), "session": worker.get("session_id"),
            "state": worker.get("identity", "").split("/", 1)[0] or None,
            "class": worker.get("class"), "label": worker.get("label")}


def log_recorded(record: dict, observed: list[dict], recorded: set[str], launcher: str,
                 told_before: dict[str, str], now: float | None = None) -> None:
    """What a channel just recorded in the live store, as rows: each observed worker of
    `recorded` whose identity differs from the one the store held. A worker gone has no job file
    left to name its session, so the log's own last row for it does."""
    now = time.time() if now is None else now
    rows = [row_of(worker, launcher, now) for worker in observed
            if worker.get("short") in recorded and told_before.get(worker["short"])
            != worker.get("identity")]
    if any(row["session"] is None for row in rows):
        known = {row["short"]: row.get("session") for row in read(launcher=launcher)}
        for row in rows:
            if row["session"] is None:
                row["session"] = known.get(row["short"])
    append(rows, now=now)


def append(rows: list[dict], *, now: float | None = None, path: Path | None = None) -> None:
    """Append rows; a folder or file that is not private, or any error, writes nothing."""
    if not rows:
        return
    path = Path(path) if path is not None else events_path()
    now = time.time() if now is None else now
    data = "".join(json.dumps({key: row.get(key) for key in _FIELDS}, separators=(",", ":"))
                   + "\n" for row in rows).encode("utf-8")
    size = state.append_private_bytes(path, data)
    if size is not None and (size > MAX_BYTES or _head_too_old(path, now)):
        _trim(path, now)


def _head_too_old(path: Path, now: float) -> bool:
    head = state.read_private_head(path, _HEAD_BYTES)
    if not head:
        return False
    try:
        first = json.loads(head.split(b"\n", 1)[0])
    except ValueError:
        return True  # a line it cannot read: the rewrite drops it
    when = first.get("t") if isinstance(first, dict) else None
    return not isinstance(when, (int, float)) or when < now - MAX_AGE_SECONDS


def _trim(path: Path, now: float) -> None:
    raw = state.read_private_bytes(path)
    if raw is None:
        return
    kept = [line for line in raw.split(b"\n") if line and _fresh(line, now)]
    size = sum(len(line) + 1 for line in kept)
    while kept and size > MAX_BYTES // 2:
        size -= len(kept.pop(0)) + 1
    try:
        state.write_private_bytes(path, b"".join(line + b"\n" for line in kept))
    except state.StateError:
        return


def _fresh(line: bytes, now: float) -> bool:
    try:
        row = json.loads(line)
    except ValueError:
        return False
    when = row.get("t") if isinstance(row, dict) else None
    return isinstance(when, (int, float)) and when >= now - MAX_AGE_SECONDS


def read(*, session: str | None = None, launcher: str | None = None,
         since: float | None = None, path: Path | None = None) -> list[dict]:
    """The rows, oldest first, of one worker session or of one launching session's workers."""
    raw = state.read_private_bytes(Path(path) if path is not None else events_path())
    if not raw:
        return []
    rows = []
    for line in raw.split(b"\n"):
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not isinstance(row.get("t"), (int, float)) \
                or not isinstance(row.get("short"), str):
            continue
        if session is not None and row.get("session") != session:
            continue
        if launcher is not None and row.get("launcher") != launcher:
            continue
        if since is not None and row["t"] < since:
            continue
        rows.append(row)
    rows.sort(key=lambda row: row["t"])
    return rows


# --- what the rows say ------------------------------------------------------------------------

_BLOCKED = {"permission", "question", "waiting-prompt", "error", "unknown"}
LIVE_TROUBLE = _BLOCKED | {"stalled", "tool_wait"}  # what `status` lists while it lasts
_ENDINGS = {"stopped-outside": "stopped before it finished", "gone": "gone before it finished",
            "crashed": "exited unexpectedly", "failed": "failed"}


def intervals(rows: list[dict]) -> list[dict]:
    """One worker's rows as the states it was in: {class, label, since, until}; `until` is the
    next state's start, None for the one it is in now. A repeat of the same class joins it."""
    out: list[dict] = []
    for row in rows:
        start = row.get("since") if isinstance(row.get("since"), (int, float)) else row["t"]
        if out and out[-1]["class"] == row.get("class") and out[-1]["label"] == row.get("label"):
            continue
        if out:
            out[-1]["until"] = max(out[-1]["since"], start)
        out.append({"class": row.get("class"), "label": row.get("label"), "since": start,
                    "until": None})
    return out


def _span(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 120:
        return f"{int(seconds)}s"
    if seconds < 7200:
        return f"{round(seconds / 60)}m"
    if seconds < 172800:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


def _clock(when: float) -> str:
    return time.strftime("%H:%MZ", time.gmtime(when))


def words(spans: list[dict], limit: int = 3, labels: bool = True) -> str | None:
    """The trouble in a worker's states, newest last, at most `limit` of them, in fixed words:
    `blocked 6h, 06:41-12:41Z, waiting for a permission approval (approve Bash); stopped before it
    finished at 12:45Z`, a permission's label only with `labels`. None when there was none."""
    from . import workers  # reason words, only for a worker that had trouble

    parts = []
    for span in spans:
        cls = span["class"]
        if cls in _BLOCKED or cls in ("stalled", "tool_wait"):
            what = "blocked" if cls in _BLOCKED else "stalled" if cls == "stalled" else "waiting"
            end = span["until"]
            when = f"{_span(end - span['since'])}, {_clock(span['since'])}-{_clock(end)}" \
                if end is not None else f"since {_clock(span['since'])}"
            reason = "its background command's output did not change" if cls == "stalled" \
                else workers.reason_words(cls, span.get("label") if labels else None)
            parts.append(f"{what} {when}, {reason}")
        elif cls in _ENDINGS:
            parts.append(f"{_ENDINGS[cls]} at {_clock(span['since'])}")
    return "; ".join(parts[-limit:]) if parts else None
