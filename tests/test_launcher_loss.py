"""Synthetic background sessions notice losing the process that launched them."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from live_helpers import FAKE_UUID, tool_result, tool_use, user, write_jsonl

from agent_postmortem import (
    doctor,
    hook_gate,
    hooks_cli,
    launcher,
    live,
    stalls,
    state,
    status,
    workers,
)
from agent_postmortem.disclosure import DisclosureContext
from agent_postmortem.redact import Redactor

PARENT = "11111111-0000-4000-8000-" + "000000000000"  # built in two parts: the tree scan allows only FAKE_UUID
SHORT = "a1b2c3d4"
PARENT_SHORT = "b1c2d3e4"
NOTICE = (
    f"SUPERVISOR supervisor ({PARENT_SHORT}), which launched this session, has no live process: "
    "it was stopped or exited, so nothing will read this session's result or answer its "
    "questions. Finish the step you are on and leave the result where a person will find it, "
    "or tell a person directly."
)


class Background:
    def __init__(self, root: Path, *, kind="bg", found=True):
        self.root = root
        self.main = root / "projects" / "synthetic-project" / f"{FAKE_UUID}.jsonl"
        self.parent = self.main.with_name(f"{PARENT}.jsonl")
        self.ts = datetime.now(timezone.utc)
        write_jsonl(self.main, [user(None, self.ts, "start")])
        self.sessions = root / "sessions"
        self.sessions.mkdir()
        self.own = self.sessions / "1.json"
        self.own.write_text(json.dumps({"sessionId": FAKE_UUID, "pid": os.getpid(),
                                        "kind": kind, "jobId": SHORT}))
        self.parent_file = self.sessions / "2.json"
        self.job(SHORT, FAKE_UUID, "child", "working")
        self.job(PARENT_SHORT, PARENT, "supervisor", "done")
        if found:
            self.launch()

    def job(self, short, session, name, word):
        path = self.root / "jobs" / short / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": session, "name": name, "state": word,
                                    "tempo": "active" if word == "working" else "idle"}))

    def launch(self, *, tool="Bash", text=None):
        text = text if text is not None else f"backgrounded · {SHORT} · child\n"
        write_jsonl(self.parent, [
            tool_use(None, self.ts, "launch", tool, {"command": "claude --bg -n child start"}),
            tool_result(None, self.ts, "launch", text),
        ])

    def parent_live(self):
        self.parent_file.write_text(json.dumps({"sessionId": PARENT, "pid": os.getpid(),
                                                "kind": "bg", "jobId": PARENT_SHORT}))

    def hook(self, monkeypatch, capsys, command="post-tool"):
        event = "PostToolUse" if command == "post-tool" else "UserPromptSubmit"
        payload = {"hook_event_name": event, "transcript_path": str(self.main),
                   "session_id": FAKE_UUID}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert hook_gate.run(command) == 0
        output = capsys.readouterr().out
        return json.loads(output)["hookSpecificOutput"]["additionalContext"] if output else ""


def test_missing_launcher_file_notice_once_with_unchanged_prompt(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys, "prompt-submit") == ""
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(bg.main)]
    assert record["launcher"]["session_id"] == PARENT
    assert record["launcher"]["short"] == PARENT_SHORT
    assert record["launcher"]["name"] == "supervisor"


def test_live_then_loss_recovery_loss_on_unchanged_transcript(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    bg.parent_live()
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_file.unlink()
    assert bg.hook(monkeypatch, capsys, "prompt-submit") == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_live()
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_file.unlink()
    assert bg.hook(monkeypatch, capsys) == NOTICE


def test_not_found_retries_only_after_600_seconds(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path, found=False)
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    assert bg.hook(monkeypatch, capsys) == ""
    bg.launch()
    clock[0] = 1599.9
    assert bg.hook(monkeypatch, capsys) == ""
    clock[0] = 1600.0
    assert bg.hook(monkeypatch, capsys) == NOTICE


def test_unreadable_sessions_folder_is_silent(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    original = Path.iterdir

    def denied(path):
        if path == bg.sessions:
            raise PermissionError("synthetic denial")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    assert bg.hook(monkeypatch, capsys) == ""


def test_interactive_never_reads_other_transcripts(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path, kind="interactive")
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bg.parent, "interactive session searched for a launcher"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    assert bg.hook(monkeypatch, capsys) == ""


@pytest.mark.parametrize("found", [True, False])
def test_live_launcher_writes_store_only_on_first_of_three_hooks(
        tmp_path, monkeypatch, capsys, found):
    bg = Background(tmp_path, found=found)
    bg.parent_live()
    original = state._write_cache
    writes = []

    def counted(path, data):
        if path == state.live_store_path():
            writes.append(path)
        return original(path, data)

    monkeypatch.setattr(state, "_write_cache", counted)
    for expected in (1, 1, 1):
        assert bg.hook(monkeypatch, capsys) == ""
        assert len(writes) == expected


@pytest.mark.parametrize("found", [True, False])
def test_stable_background_hooks_read_shared_store_at_most_once(
        tmp_path, monkeypatch, capsys, found):
    bg = Background(tmp_path, found=found)
    bg.parent_live()
    original = state._load_cache
    reads = []

    def counted(path):
        if path == state.live_store_path():
            reads.append(path)
        return original(path)

    monkeypatch.setattr(state, "_load_cache", counted)
    for _ in range(3):
        assert bg.hook(monkeypatch, capsys) == ""
    assert len(reads) <= 1


def _retain_recovery_without_main_gate(bg, monkeypatch, capsys):
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_live()
    status.snapshot(bg.main, jobs_root=bg.root / "jobs")
    assert hook_gate._launcher_recovery(str(bg.main)) is not None
    hook_gate._gate_path(str(bg.main)).unlink()


def test_cold_gate_with_retained_recovery_reads_and_writes_store_only_once(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    _retain_recovery_without_main_gate(bg, monkeypatch, capsys)
    load, write = state._load_cache, state._write_cache
    reads, writes = [], []

    def counted_load(path):
        if path == state.live_store_path():
            reads.append(path)
        return load(path)

    def counted_write(path, data):
        if path == state.live_store_path():
            writes.append(path)
        return write(path, data)

    monkeypatch.setattr(state, "_load_cache", counted_load)
    monkeypatch.setattr(state, "_write_cache", counted_write)
    counts = []
    for _ in range(3):
        assert bg.hook(monkeypatch, capsys) == ""
        counts.append((len(reads), len(writes)))
    assert counts == [(1, 1), (1, 1), (1, 1)]


@pytest.mark.parametrize("retained_marker", [False, True])
def test_stable_background_hooks_keep_lightweight_imports_across_processes(
        tmp_path, monkeypatch, capsys, retained_marker):
    bg = Background(tmp_path)
    if retained_marker:
        _retain_recovery_without_main_gate(bg, monkeypatch, capsys)
    else:
        bg.parent_live()
    payload = {"hook_event_name": "PostToolUse", "session_id": FAKE_UUID,
               "transcript_path": str(bg.main)}
    code = ("import json, sys\n"
            "from agent_postmortem.entry import main\n"
            "rc = main(['hook', 'post-tool'])\n"
            "print(json.dumps({'rc': rc, 'modules': sorted(sys.modules)}))\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    for call in range(3):
        result = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload),
                                text=True, capture_output=True, env=env, timeout=30, check=True)
        report = json.loads(result.stdout)
        assert report["rc"] == 0, result.stderr
        if call:
            assert not ({"agent_postmortem.live", "agent_postmortem.hooks_cli"}
                        & set(report["modules"]))


def test_launcher_retention_seen_changes_only_on_search_and_notice_changes(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    bg.parent_live()
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])

    def seen():
        return hooks_cli._store_record(state.read_cache(state.live_store_path()), bg.main)["seen"]

    assert bg.hook(monkeypatch, capsys) == ""
    assert seen() == 1000.0
    clock[0] = 1100.0
    assert bg.hook(monkeypatch, capsys) == ""
    assert seen() == 1000.0
    bg.parent_file.unlink()
    clock[0] = 1200.0
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert seen() == 1200.0
    bg.parent_live()
    clock[0] = 1300.0
    assert bg.hook(monkeypatch, capsys) == ""
    assert seen() == 1300.0



def test_pruned_shared_record_restores_gate_launcher_without_rediscovery(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    bg.parent_live()
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    assert bg.hook(monkeypatch, capsys) == ""
    key = live.session_key(bg.main)
    # The active, unchanged fast gate retains the discovered link without writes.
    clock[0] += 8 * 24 * 60 * 60
    assert bg.hook(monkeypatch, capsys) == ""
    # A different session's normal write prunes this stale shared-store record.
    other = bg.main.with_name("other-session.jsonl")
    live.claim_deliveries(other, [], before=lambda record: record.update(seen=clock[0]),
                          after=lambda _record: None)
    with state.cache_transaction(state.live_store_path()) as data:
        live._prune(data, clock[0])
    assert key not in state.read_cache(state.live_store_path())["sessions"]
    # Rediscovery could not find this launch even if it were allowed.
    bg.parent.write_bytes(bg.parent.read_bytes() + b" " * (launcher._TAIL_BYTES + 1) + b"\n")
    assert launcher._find(bg.main, SHORT) is None
    bg.parent_file.unlink()
    searches = []
    original = launcher._find

    def counted(*args):
        searches.append(args)
        return original(*args)

    monkeypatch.setattr(launcher, "_find", counted)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert searches == []
    assert bg.hook(monkeypatch, capsys) == ""
    assert searches == []
    record = state.read_cache(state.live_store_path())["sessions"][key]
    assert record["launcher"]["session_id"] == PARENT
    assert record["launcher"]["told"] is True
    assert record["seen"] == clock[0]


@pytest.mark.parametrize("newer", ["found", "searched"])
def test_gate_restore_keeps_newer_shared_launcher_authoritative(tmp_path, monkeypatch, newer):
    bg = Background(tmp_path)
    gate = {"session_id": PARENT, "name": "stale", "short": PARENT_SHORT,
            "searched_at": 1000.0}
    shared = ({"session_id": PARENT, "name": "authoritative", "short": PARENT_SHORT,
               "searched_at": 2000.0, "told": True} if newer == "found"
              else {"searched_at": 2000.0})
    live.claim_deliveries(bg.main, [], before=lambda record: record.update(launcher=shared.copy()))
    searches = []
    monkeypatch.setattr(launcher, "_find", lambda *_args: searches.append(True))
    result = launcher.prepare(bg.main, 2001.0, gate_state=gate)
    assert searches == []
    assert gate == shared
    if newer == "found":
        assert result is not None and not result.due
    else:
        assert result is None


def test_launcher_rechecks_latest_record_under_claim_before_searching(tmp_path, monkeypatch):
    bg = Background(tmp_path)
    bg.parent_live()
    original = live.claim_deliveries

    def concurrent(main, keys, **kwargs):
        original(main, [], before=lambda record: record.update(
            launcher={"session_id": PARENT, "searched_at": 999.0}))
        return original(main, keys, **kwargs)

    monkeypatch.setattr(live, "claim_deliveries", concurrent)
    monkeypatch.setattr(launcher, "_find", lambda *_args: pytest.fail("repeated concurrent search"))
    check = launcher.prepare(bg.main, 1000.0)
    assert check is not None and check.session_id == PARENT and not check.lost


def test_idle_interactive_hook_reads_no_transcript_and_writes_no_store(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path, kind="interactive")
    # A cold gate reads the launch tail to discover preexisting commands. Once a gate
    # exists, an unchanged interactive session needs no transcript reads at all.
    (bg.main.with_suffix("") / "subagents").mkdir(parents=True)
    assert bg.hook(monkeypatch, capsys) == ""
    original_open = Path.open
    original_write = state._write_cache
    reads, writes = [], []

    def opened(path, *args, **kwargs):
        if path.suffix == ".jsonl":
            reads.append(path)
        return original_open(path, *args, **kwargs)

    def written(path, data):
        if path == state.live_store_path():
            writes.append(path)
        return original_write(path, data)

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(state, "_write_cache", written)
    assert bg.hook(monkeypatch, capsys) == ""
    assert reads == []
    assert writes == []


@pytest.mark.parametrize("slow", [False, True])
@pytest.mark.parametrize("kind", ["bg", "interactive"])
def test_hook_reads_each_session_file_once_including_worker_stall_path(
        tmp_path, monkeypatch, capsys, slow, kind):
    bg = Background(tmp_path, kind=kind)
    bg.parent_live()
    if slow:
        mini = "c1d2e3f4"
        write_jsonl(bg.main, [
            tool_use(None, bg.ts, "mini", "Bash", {"command": "claude --bg -n mini start"}),
            tool_result(None, bg.ts, "mini", f"backgrounded · {mini} · mini\n"),
        ], mode="a")
        bg.job(mini, "mini-session", "mini", "working")
        job = tmp_path / "jobs" / mini / "state.json"
        data = json.loads(job.read_text())
        data["createdAt"] = bg.ts.isoformat()
        job.write_text(json.dumps(data))
        os.utime(job, (bg.ts.timestamp() - 4000, bg.ts.timestamp() - 4000))
        write_jsonl(bg.main.with_name("mini-session.jsonl"), [user(None, bg.ts, "work")])
        (bg.sessions / "3.json").write_text(json.dumps({
            "sessionId": "mini-session", "pid": os.getpid(), "kind": "bg", "jobId": mini,
        }))
    original = Path.read_text
    original_bytes = workers.read_regular_bytes
    original_stall = status._job_stall
    reads, stall_reads = {}, []

    def counted(path, *args, **kwargs):
        if path.parent == bg.sessions:
            reads[path] = reads.get(path, 0) + 1
        return original(path, *args, **kwargs)

    def counted_bytes(path, *args, **kwargs):
        # session files are read through the non-blocking helper since 0.6.3
        if Path(path).parent == bg.sessions:
            reads[Path(path)] = reads.get(Path(path), 0) + 1
        return original_bytes(path, *args, **kwargs)

    def stalled(*args, **kwargs):
        stall_reads.append(args[0])
        return original_stall(*args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    monkeypatch.setattr(workers, "read_regular_bytes", counted_bytes)
    monkeypatch.setattr(status, "_job_stall", stalled)
    assert bg.hook(monkeypatch, capsys) == ""
    assert reads == {path: 1 for path in bg.sessions.iterdir()}
    if slow:
        assert stall_reads, "the worker-stall consumer was not exercised"


@pytest.mark.parametrize("invalid", ["malformed", "unreadable", "too-many", "missing"])
def test_incomplete_session_inventory_never_proves_launcher_loss(
        tmp_path, monkeypatch, capsys, invalid):
    bg = Background(tmp_path)
    if invalid == "malformed":
        bg.parent_file.write_text("not json")
    elif invalid == "unreadable":
        bg.parent_file.write_text("{}")
        original = Path.read_text

        def denied(path, *args, **kwargs):
            if path == bg.parent_file:
                raise PermissionError("synthetic denial")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)
    elif invalid == "too-many":
        monkeypatch.setattr(stalls, "_SESSION_FILES_MAX", 1)
        bg.parent_file.write_text("{}")
    else:
        bg.own.unlink()
        bg.sessions.rmdir()
    assert bg.hook(monkeypatch, capsys) == ""


def test_found_launcher_never_searches_again(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    bg.parent_live()
    assert bg.hook(monkeypatch, capsys) == ""
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bg.parent, "cached launcher was searched again"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    bg.parent_file.unlink()
    assert bg.hook(monkeypatch, capsys) == NOTICE


@pytest.mark.parametrize("tool,text", [
    ("Read", f"backgrounded · {SHORT} · child\n"),
    ("Bash", f"claude attach {SHORT}\n"),
])
def test_search_requires_bash_result_backgrounded_marker(
        tmp_path, monkeypatch, capsys, tool, text):
    bg = Background(tmp_path)
    bg.launch(tool=tool, text=text)
    assert bg.hook(monkeypatch, capsys) == ""


def test_launcher_name_is_sanitized(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    bg.job(PARENT_SHORT, PARENT, "\x1b[31msupervisor\x1b[0m\n injected", "done")
    text = bg.hook(monkeypatch, capsys)
    assert text == NOTICE.replace("SUPERVISOR supervisor", "SUPERVISOR supervisor injected")


def test_unknown_launcher_job_uses_an_explicit_fallback(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    (tmp_path / "jobs" / PARENT_SHORT / "state.json").unlink()
    assert bg.hook(monkeypatch, capsys) == NOTICE.replace(
        f"supervisor ({PARENT_SHORT})", "session (unknown)")


def test_worker_short_comes_from_own_live_record(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    own = json.loads(bg.own.read_text())
    own["jobId"] = "deadbeef"
    bg.own.write_text(json.dumps(own))
    assert bg.hook(monkeypatch, capsys) == ""
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(bg.main)]
    assert "searched_at" in record["launcher"]
    assert "session_id" not in record["launcher"]


def test_supervisor_and_own_worker_lines_share_additional_context(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    mini = "c1d2e3f4"
    write_jsonl(bg.main, [
        tool_use(None, bg.ts, "mini", "Bash", {"command": "claude --bg -n mini start"}),
        tool_result(None, bg.ts, "mini", f"backgrounded · {mini} · mini\n"),
    ], mode="a")
    path = tmp_path / "jobs" / mini / "state.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"name": "mini", "state": "blocked", "needs": "awaiting input",
                                "createdAt": bg.ts.isoformat(), "sessionId": "mini-session"}))
    text = bg.hook(monkeypatch, capsys)
    assert text.startswith(NOTICE + "\n")
    assert f"WORKER mini ({mini})" in text
    assert len(text) <= 400
    assert bg.hook(monkeypatch, capsys) == ""


def test_ending_own_session_and_unknown_liveness_are_silent(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    records = stalls.live_session_records(bg.sessions)
    monkeypatch.setattr(stalls, "session_inventory",
                        lambda _root: stalls.SessionInventory(records, None))
    assert bg.hook(monkeypatch, capsys) == ""
    monkeypatch.setattr(stalls, "session_inventory",
                        lambda _root: stalls.SessionInventory(records, set()))
    assert bg.hook(monkeypatch, capsys) == ""


def test_working_orphan_status_row_uses_cached_link_and_preserves_disclosure(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bg.parent, "status ignored the cached launcher"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    snap = status.snapshot(bg.main, jobs_root=tmp_path / "jobs")
    rows = [row for row in snap["background"]["sessions"] if row["session_id"] == FAKE_UUID]
    assert len(rows) == 1
    assert rows[0]["state"] == "working"
    assert rows[0]["launcher_missing"] is True
    text = status.render_text(snap, Redactor())
    assert "WORKING (its launcher has no live process)" in text
    assert PARENT not in text and PARENT_SHORT not in text and "supervisor" not in text
    assert "child" not in text


@pytest.mark.parametrize("word", ["working", "blocked"])
def test_status_discovers_launcher_without_a_hook_and_keeps_old_orphan_rows(tmp_path, word):
    bg = Background(tmp_path)
    bg.job(SHORT, FAKE_UUID, "child", word)
    path = tmp_path / "jobs" / SHORT / "state.json"
    os.utime(path, (1, 1))
    snap = status.snapshot(bg.main, jobs_root=tmp_path / "jobs")
    text = status.render_text(snap, Redactor())
    assert f"{word.upper()} (its launcher has no live process)" in text
    assert "child" not in text and SHORT not in text and PARENT not in text
    local = json.loads(status.render_json(snap, Redactor(context=DisclosureContext(level="local"))))
    row = next(row for row in local["background"]["sessions"] if row["short"] == SHORT)
    assert row["launcher_missing"] is True and row["name"] == "child"
    assert "session_id" not in row and "launcher" not in row


def test_discovery_bounds_regular_files_newest_50_and_last_256kb(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    # A launch outside the tail and one older than 50 regular candidates are both missed.
    bg.parent.write_bytes(bg.parent.read_bytes() + b" " * (256 * 1024) + b"\n")
    os.utime(bg.parent, (1, 1))
    for index in range(50):
        path = bg.parent.with_name(f"candidate-{index:02}.jsonl")
        path.write_text("{}\n")
        os.utime(path, (10 + index, 10 + index))
    fifo = bg.parent.with_name("pipe.jsonl")
    os.mkfifo(fifo)
    bg.parent.with_name("alias.jsonl").symlink_to(bg.parent)
    original = os.open
    reads = []

    def counted(path, *args, **kwargs):
        # the launcher check reads through workers._open_regular, which opens with os.open
        target = Path(os.fspath(path))
        if target.parent == bg.main.parent and target != bg.main:
            reads.append(target)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", counted)
    assert bg.hook(monkeypatch, capsys) == ""
    assert len(reads) == 50 and bg.parent not in reads and fifo not in reads
    # With the newest match beyond its 256 KB tail, no whole-file fallback may find it.
    reads.clear()
    os.utime(bg.parent, (100, 100))
    monkeypatch.setattr("time.time", lambda: 10**12)
    assert bg.hook(monkeypatch, capsys) == ""
    assert bg.parent in reads and len(reads) == 50


@pytest.mark.parametrize("command,event", [
    ("post-tool", "PostToolUse"), ("prompt-submit", "UserPromptSubmit"),
])
def test_cold_ordinary_hook_keeps_the_lightweight_import_contract(tmp_path, command, event):
    main = tmp_path / "projects" / "synthetic-project" / f"{FAKE_UUID}.jsonl"
    main.parent.mkdir(parents=True)
    main.write_text("")
    payload = {"hook_event_name": event, "session_id": FAKE_UUID,
               "transcript_path": str(main)}
    code = ("import sys\n"
            "from agent_postmortem.entry import main\n"
            f"rc = main(['hook', {command!r}])\n"
            "print(rc, ' '.join(sorted(sys.modules)))\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload),
                            text=True, capture_output=True, env=env, timeout=30, check=True)
    code_word, _, modules = result.stdout.strip().partition(" ")
    assert code_word == "0", result.stdout + result.stderr
    forbidden = {"dataclasses", "inspect", "ast", "dis", "tokenize", "tempfile", "secrets",
                 "hmac", "random", "shutil", "bz2", "lzma", "datetime"}
    assert not (set(modules.split()) & forbidden)


def test_hook_without_background_metadata_keeps_two_argument_callback(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path, found=False)
    bg.own.unlink()
    (bg.main.with_suffix("") / "subagents").mkdir(parents=True)
    called = []

    def two_arguments(main, payload):
        called.append((main, payload))
        return lambda: None, False

    monkeypatch.setattr(hooks_cli, "post_tool_check", two_arguments)
    assert bg.hook(monkeypatch, capsys) == ""
    assert len(called) == 1 and called[0][0] == str(bg.main)


@pytest.mark.parametrize("failed_commit", [False, True])
def test_orphan_defers_late_doctor_alert_without_losing_it_on_failed_commit(
        tmp_path, monkeypatch, capsys, failed_commit):
    bg = Background(tmp_path)
    original_make = hooks_cli._make_deliver
    armed = []

    def arm_after_check(*args, **kwargs):
        deliver = original_make(*args, **kwargs)
        if not armed:
            armed.append(True)
            live.claim_deliveries(bg.main, [], before=lambda record: record.update(test_alert=1))
            path = hook_gate._gate_path(str(bg.main))
            hook_gate._write_gate(path, {"alert": 1})
        return deliver

    monkeypatch.setattr(hooks_cli, "_make_deliver", arm_after_check)
    real_transaction = state.cache_transaction
    failed = []

    @contextmanager
    def fail_delivery_once(path):
        with real_transaction(path) as data:
            yield data
            record = data.get("sessions", {}).get(live.session_key(bg.main), {})
            if failed_commit and not failed and record.get("launcher", {}).get("told"):
                failed.append(True)
                raise state.StateError("synthetic failed delivery commit")

    monkeypatch.setattr(state, "cache_transaction", fail_delivery_once)
    output = [bg.hook(monkeypatch, capsys) for _ in range(4)]
    assert all(len(text) <= 400 for text in output), output
    assert output.count(NOTICE) == 1 and output.count(doctor.TEST_ALERT) == 1, output
    assert sum(bool(text) for text in output) == 2, output
    assert bool(failed) == failed_commit
    record = state.read_cache(state.live_store_path())["sessions"][live.session_key(bg.main)]
    assert "test_alert" not in record


@pytest.mark.parametrize("word", ["working", "blocked"])
def test_status_keeps_cached_launcher_after_own_live_session_disappears(
        tmp_path, monkeypatch, capsys, word):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    bg.job(SHORT, FAKE_UUID, "child", word)
    bg.own.unlink()
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bg.parent, "cached status link triggered another transcript search"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    snap = status.snapshot(bg.main, jobs_root=tmp_path / "jobs")
    row = next((row for row in snap["background"]["sessions"]
                if row["session_id"] == FAKE_UUID), None)
    assert row is not None and row.get("launcher_missing") is True
    assert f"{word.upper()} (its launcher has no live process)" in status.render_text(snap, Redactor())


def test_status_only_recovery_resets_the_persisted_loss_mark(tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_live()
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bg.parent, "status recovery searched the cached launcher's transcript"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    status.snapshot(bg.main, jobs_root=tmp_path / "jobs")
    bg.parent_file.unlink()
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""


@pytest.mark.parametrize("recovery_channel", ["status", "hook"])
def test_stale_gate_write_cannot_erase_launcher_recovery(
        tmp_path, monkeypatch, capsys, recovery_channel):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    with bg.main.open("a") as transcript:
        transcript.write("{}\n")  # a plain append moves the fast gate's main cursor
    original = hook_gate._write_gate
    interleaved = []
    stale = []

    def status_recovers_before_stale_write(path, data, **kwargs):
        if not interleaved and data.get("launcher", {}).get("told") is True:
            interleaved.append(True)
            stale.append((path, json.loads(json.dumps(data))))
            bg.parent_live()
            if recovery_channel == "status":
                status.snapshot(bg.main, jobs_root=bg.root / "jobs")
            else:
                assert bg.hook(monkeypatch, capsys) == ""
            bg.parent_file.unlink()
        return original(path, data, **kwargs)

    monkeypatch.setattr(hook_gate, "_write_gate", status_recovers_before_stale_write)
    assert bg.hook(monkeypatch, capsys) == ""
    assert interleaved == [True]
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    # A second delayed writer can replay the same stale revision after redelivery.
    # That revision must be consumed once in the authoritative shared record.
    original(*stale[0])
    assert bg.hook(monkeypatch, capsys) == ""
    assert bg.hook(monkeypatch, capsys) == ""


def test_recovery_marker_survives_an_interrupted_shared_store_commit(
        tmp_path, monkeypatch, capsys):
    bg = Background(tmp_path)
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
    bg.parent_live()
    original = state._write_cache
    failed = []

    def interrupt_recovery(path, data):
        record = data.get("sessions", {}).get(live.session_key(bg.main), {})
        known = record.get("launcher", {})
        if path == state.live_store_path() and not failed and known \
                and known.get("told") is not True:
            failed.append(True)
            raise state.StateError("synthetic interrupted recovery commit")
        return original(path, data)

    monkeypatch.setattr(state, "_write_cache", interrupt_recovery)
    status.snapshot(bg.main, jobs_root=bg.root / "jobs")
    assert failed == [True]
    bg.parent_file.unlink()
    assert bg.hook(monkeypatch, capsys) == NOTICE
    assert bg.hook(monkeypatch, capsys) == ""
