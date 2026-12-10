"""A durable log of the worker states the plugin sees (docs/DESIGN.md 4.14.8; field test
2026-11-18: "history cannot show blocked or stopped workers", since the live store keeps only a
worker's last state and its job file is gone once the job is removed).

Every state change the per-call hook or the idle watcher records for a worker is appended to one
private JSONL file, capped at about 5 MB and 30 days. It holds ids, the state word, the class and a
permission's label, never the worker's own words. `run` on a worker's session and `status` on the
session that launched it read it back: "blocked from T1 to T2". Synthetic data only.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from datetime import datetime, timezone

import pytest
from live_helpers import user, write_jsonl
from test_live_session import SLUG
from test_stop_watch import Life, _manager
from test_worker_notice import PERMISSION, SHORT, Manager, _hook

from agent_postmortem import events, live
from agent_postmortem.cli import main

pytestmark = pytest.mark.usefixtures("frozen_wall_clock")

WORKER_SID = f"{SHORT}-0000-4000-8000-000000000000"


def _rows() -> list[dict]:
    return events.read()


def _worker_transcript(m: Manager) -> object:
    path = m.main.parent.parent / SLUG / f"{WORKER_SID}.jsonl"
    write_jsonl(path, [user(None, datetime.fromtimestamp(time.time(), timezone.utc), "the task")])
    return path


def test_each_state_change_is_logged_with_ids_and_classes_only(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    assert _hook(monkeypatch, capsys, m) == ""
    m.job(state="blocked", needs=f"{PERMISSION}: zz-secret-needs", detail="zz-secret-detail",
          output={"result": "zz-secret-result"}, mtime_ago=900)
    assert "blocked" in _hook(monkeypatch, capsys, m)
    m.job(state="working", tempo="active", detail="zz-secret-detail", mtime_ago=10)
    _hook(monkeypatch, capsys, m)
    rows = [row for row in _rows() if row["short"] == SHORT]
    assert [row["class"] for row in rows] == ["working", "permission", "working"], rows
    blocked = rows[1]
    assert blocked["session"] == WORKER_SID and blocked["launcher"] == m.main.stem
    assert blocked["label"] == "approve Entering worktree"
    assert blocked["since"] == time.time() - 900
    raw = events.events_path().read_bytes()
    assert b"zz-secret" not in raw and b"night-run" not in raw


def test_the_log_is_private(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    path = events.events_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_the_idle_watcher_logs_what_it_tells(tmp_path, monkeypatch, capsys):
    m = _manager(tmp_path, monkeypatch, capsys)
    life = Life(m, {2: lambda: m.job(state="stopped", tempo="idle", mtime_ago=10)})
    assert life.run() == 2
    assert [row["class"] for row in _rows() if row["short"] == SHORT][-1] == "stopped-outside"


def test_a_removed_worker_is_logged_gone(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    shutil.rmtree(m.jobs / SHORT)
    _hook(monkeypatch, capsys, m)
    assert [row["class"] for row in _rows() if row["short"] == SHORT][-1] == "gone"


def test_the_log_keeps_30_days_and_about_5_mb(tmp_path, monkeypatch):
    monkeypatch.setattr(events, "MAX_BYTES", 4000)
    now = time.time()
    old = {"t": now - 31 * 86400, "since": now - 31 * 86400, "launcher": "l", "short": "00000001",
           "session": None, "state": "working", "class": "working", "label": None}
    events.append([old], now=now - 31 * 86400)
    for n in range(100):
        events.append([{**old, "t": now - 100 + n, "since": now - 100 + n, "short": f"{n:08x}"}],
                      now=now)
    raw = events.events_path().read_bytes()
    assert len(raw) <= 4000
    rows = _rows()
    assert rows and all(row["t"] > now - 30 * 86400 for row in rows)
    assert rows[-1]["short"] == f"{99:08x}"  # the newest kept


def test_a_log_that_cannot_be_written_breaks_no_hook(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    events.events_path().parent.mkdir(parents=True, exist_ok=True)
    os.chmod(events.events_path().parent, 0o755)  # not private: refused, the hook goes on
    m.job(state="blocked", needs=PERMISSION, mtime_ago=900)
    assert "blocked" in _hook(monkeypatch, capsys, m)


# --- read back -------------------------------------------------------------------------------


def test_run_on_the_worker_session_says_how_long_it_was_blocked(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    m.job(state="blocked", needs=PERMISSION, mtime_ago=6 * 3600)
    _hook(monkeypatch, capsys, m)
    m.job(state="stopped", tempo="idle", mtime_ago=60)
    _hook(monkeypatch, capsys, m)
    path = _worker_transcript(m)
    assert main(["run", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    history = next(line for line in lines if line.startswith("HISTORY  "))
    assert "blocked 6h" in history and "waiting for a permission approval" in history, history
    assert "stopped before it finished" in history, history
    assert lines.index(history) == 2, lines[:4]
    assert "approve" not in history  # a tool's label from --local, as status shows it
    assert main(["run", str(path), "--local"]) == 0
    assert "(approve Entering worktree)" in capsys.readouterr().out


def test_status_on_the_launcher_says_what_its_ended_workers_went_through(
        tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    m.job(state="blocked", needs="awaiting input", mtime_ago=2 * 3600)
    _hook(monkeypatch, capsys, m)
    shutil.rmtree(m.jobs / SHORT)
    _hook(monkeypatch, capsys, m)
    assert main(["status", str(m.main), "--local"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("  HISTORY"))
    assert SHORT in row and "blocked 2h" in row and "waiting for an answer" in row, row
    assert "gone before it finished" in row, row
    assert main(["status", str(m.main)]) == 0
    share = capsys.readouterr().out
    assert SHORT not in share and "HISTORY" in share
    assert live.session_public_id(m.main) in share or "STATUS" in share
    payload = json.loads(_status_json(capsys, m))
    (entry,) = payload["history"]
    assert [span["class"] for span in entry["intervals"]] == ["working", "question", "gone"], entry
    assert entry["short"] == SHORT


def _status_json(capsys, m: Manager) -> str:
    assert main(["status", str(m.main), "--json", "--local"]) == 0
    return capsys.readouterr().out


# --- review of batch 3 -----------------------------------------------------------------------


def test_a_fifo_in_place_of_the_log_does_not_block(tmp_path):
    path = events.events_path()
    path.parent.mkdir(parents=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    os.mkfifo(path, 0o600)
    started = time.monotonic()
    events.append([{"t": time.time(), "short": "00000001"}])
    assert time.monotonic() - started < 30  # a blocked open would never return; room for a slow runner


def test_a_store_commit_that_fails_logs_the_change_once(tmp_path, monkeypatch, capsys):
    import contextlib

    from agent_postmortem import state

    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    before = len(_rows())
    real = state.cache_transaction

    @contextlib.contextmanager
    def failing(path):
        with real(path) as data:
            yield data
        raise state.StateError("disk full")

    monkeypatch.setattr(state, "cache_transaction", failing)
    m.job(state="blocked", needs=PERMISSION, mtime_ago=900)
    assert "blocked" in _hook(monkeypatch, capsys, m)  # told, a repeat beats a lost line
    assert len(_rows()) - before == 1


def test_status_counts_a_block_that_began_before_the_day(tmp_path, monkeypatch, capsys):
    now = time.time()
    m = Manager(tmp_path)
    rows = [{"t": now - 2 * 86400, "since": now - 2 * 86400, "launcher": m.main.stem,
             "short": SHORT, "session": WORKER_SID, "state": "blocked", "class": "question",
             "label": None},
            {"t": now - 3600, "since": now - 3600, "launcher": m.main.stem, "short": SHORT,
             "session": WORKER_SID, "state": "done", "class": "delivered", "label": None}]
    events.append(rows, now=now)
    write_jsonl(m.main, [user(None, datetime.now(timezone.utc), "start")])
    assert main(["status", str(m.main), "--local"]) == 0
    out = capsys.readouterr().out
    assert any(line.startswith("  HISTORY") and "blocked 47h" in line for line in out.splitlines()), out


def test_status_shows_the_unclosed_trouble_of_a_removed_job_under_history(tmp_path, capsys):
    now = time.time()
    m = Manager(tmp_path)  # no job file: the job was removed before its ending was recorded
    events.append([{"t": now - 600, "since": now - 600, "launcher": m.main.stem, "short": SHORT,
                    "session": WORKER_SID, "state": "blocked", "class": "question",
                    "label": None}], now=now)
    write_jsonl(m.main, [user(None, datetime.now(timezone.utc), "start")])
    assert main(["status", str(m.main), "--local"]) == 0
    out = capsys.readouterr().out
    assert any(line.startswith("  HISTORY") and SHORT in line and "blocked" in line
               for line in out.splitlines()), out


def test_status_does_not_repeat_under_history_a_trouble_background_lists(tmp_path, capsys):
    now = time.time()
    m = Manager(tmp_path)
    m.launched()
    m.job(state="blocked", needs=PERMISSION, mtime_ago=900)
    _worker_transcript(m)
    events.append([{"t": now - 900, "since": now - 900, "launcher": m.main.stem, "short": SHORT,
                    "session": WORKER_SID, "state": "blocked", "class": "permission",
                    "label": None}], now=now)
    assert main(["status", str(m.main), "--local"]) == 0
    out = capsys.readouterr().out
    assert "BACKGROUND" in out and "BLOCKED" in out, out
    assert "HISTORY" not in out, out


def test_status_drops_a_terminal_event_older_than_the_day(tmp_path, monkeypatch, capsys):
    now = time.time()
    m = Manager(tmp_path)
    old = now - 7 * 86400
    events.append([{"t": old, "since": old, "launcher": m.main.stem, "short": SHORT,
                    "session": WORKER_SID, "state": "stopped", "class": "stopped-outside",
                    "label": None}], now=now)
    write_jsonl(m.main, [user(None, datetime.now(timezone.utc), "start")])
    assert main(["status", str(m.main), "--local"]) == 0
    out = capsys.readouterr().out
    assert "HISTORY" not in out, out


def test_a_stall_seen_first_still_names_its_session(tmp_path):
    from agent_postmortem import hooks_cli

    check = hooks_cli._WorkerCheck()
    seen = hooks_cli._stall_observation(SHORT, {"sessionId": WORKER_SID, "name": "night-run"},
                                        check, "stalled", None, 60.0, "working/stalled/", False)
    assert events.row_of(seen, "launcher", time.time())["session"] == WORKER_SID


# --- the permission label at --local: an account name inside it is redacted ---------------------


def _label_with_account(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path / "alicedoe"))
    m = Manager(tmp_path)
    m.launched()
    _hook(monkeypatch, capsys, m)
    m.job(state="blocked", needs="approve alicedoe - query (MCP)", mtime_ago=6 * 3600)
    _hook(monkeypatch, capsys, m)
    m.job(state="stopped", tempo="idle", mtime_ago=60)
    _hook(monkeypatch, capsys, m)
    return m


def test_run_history_label_is_redacted_at_local_and_raw_at_raw(tmp_path, monkeypatch, capsys):
    m = _label_with_account(tmp_path, monkeypatch, capsys)
    path = _worker_transcript(m)
    assert main(["run", str(path), "--raw"]) == 0
    assert "approve alicedoe - query (MCP)" in capsys.readouterr().out
    assert main(["run", str(path), "--local"]) == 0
    out = capsys.readouterr().out
    assert "approve " in out and "alicedoe" not in out, out


def test_status_history_label_is_redacted_at_local_and_raw_at_raw(tmp_path, monkeypatch, capsys):
    m = _label_with_account(tmp_path, monkeypatch, capsys)
    assert main(["status", str(m.main), "--json", "--raw"]) == 0
    assert "alicedoe - query" in capsys.readouterr().out
    assert main(["status", str(m.main), "--json", "--local"]) == 0
    out = capsys.readouterr().out
    assert '"label"' in out and "alicedoe" not in out, out
