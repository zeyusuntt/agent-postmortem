"""`scan` and the issue view (docs/DESIGN.md 4.15.4 to 4.15.7), over synthetic sessions whose lost
sends (send_undelivered) fall at chosen times. The case that made findings carry their own date:
a session that started weeks ago and lost a send this week holds a new issue."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_postmortem import reader
from agent_postmortem.cli import main

SLUG = "-tmp-synthetic-project"
OFFLINE = ("“Synthetic summary” → synthetic-tower (a Claude session on another machine, "
           "over Remote Control; not confirmed read — that session may hold it or refuse it, and "
           "this route reports nothing back; it is offline right now — delivery is queued until "
           "that machine reconnects)")


def _sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _session(root: Path, n: int, started: datetime, sends: list[datetime]) -> Path:
    """A session that starts at `started` and, at each time in `sends`, sends one message that
    Claude Code queues for an offline session; its last entry follows the last send."""
    sid = _sid(n)

    def entry(ts, typ, content):
        return {"type": typ, "timestamp": _iso(ts), "sessionId": sid,
                "cwd": "/tmp/synthetic-project", "message": {"role": typ, "content": content}}

    rows = [entry(started, "user", "Synthetic prompt: report when done.")]
    for i, when in enumerate(sends, start=1):
        call = f"toolu_synthetic_{n}_{i}"
        rows.append(entry(when, "assistant", [{"type": "tool_use", "id": call, "name": "SendMessage",
                                               "input": {"to": "synthetic-tower",
                                                         "message": "Synthetic."}}]))
        rows.append(entry(when, "user", [{"type": "tool_result", "tool_use_id": call,
                                          "content": json.dumps({"success": True,
                                                                 "message": OFFLINE})}]))
    last = max([started, *sends]) + timedelta(minutes=1)
    rows.append(entry(last, "assistant", "Synthetic response: done."))
    path = root / SLUG / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    os.utime(path, (last.timestamp(), last.timestamp()))
    return path


def _run_id(path: Path) -> str:
    return reader.load_session(path).run_id


def _title(path: Path) -> str:
    from agent_postmortem.detectors import run_detectors

    (finding,) = [f for f in run_detectors(reader.load_session(path))
                  if f.detector == "send_undelivered"]
    return finding.title


def _scan(capsys, root, *extra) -> tuple[int, str]:
    code = main(["scan", "--root", str(root), *extra])
    return code, capsys.readouterr().out


NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _freeze_issue_clock(monkeypatch):
    """The issue windows and ages use the same now as their synthetic timestamps."""
    monkeypatch.setattr("agent_postmortem.report._now", lambda: NOW)


def test_a_new_issue_in_a_session_that_started_weeks_ago_opens_scan(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])  # history: the logs reach back 20 days
    lost = NOW - timedelta(hours=30)
    path = _session(root, 2, NOW - timedelta(days=20), [lost])
    code, out = _scan(capsys, root)
    lines = out.splitlines()
    assert lines[:3] == [
        "NEW ISSUES (1 of 1 issue first seen in the last 7 days; all: agent-postmortem scan --issues)",
        f"  send_undelivered  major  first {lost.date().isoformat()}, 1 run in the last 7 days, "
        "none before",
        f"    e.g. {_run_id(path)}  1d ago  {_title(path)}",
    ]
    assert lines[3].startswith("NEEDS ATTENTION (")
    assert code == 0


def test_an_issue_seen_before_this_week_leaves_one_line(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [NOW - timedelta(days=19)])
    _session(root, 2, NOW - timedelta(days=3), [NOW - timedelta(days=2)])
    _code, out = _scan(capsys, root)
    assert out.splitlines()[0] == (
        "ISSUES  1, none first seen in the last 7 days: agent-postmortem scan --issues"
    )


def test_too_little_history_calls_nothing_new(tmp_path, capsys):
    root = tmp_path / "projects"
    started = NOW - timedelta(days=3)
    _session(root, 1, started, [NOW - timedelta(days=2)])
    _code, out = _scan(capsys, root)
    assert out.splitlines()[0] == (
        f"ISSUES  1; none called new, since the logs start {started.date().isoformat()}, under 7 "
        "days ago: agent-postmortem scan --issues"
    )


def test_since_inside_the_last_seven_days_calls_nothing_new(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    _session(root, 2, NOW - timedelta(days=2), [NOW - timedelta(days=1)])
    since = (NOW - timedelta(days=3)).date().isoformat()
    _code, out = _scan(capsys, root, "--since", since)
    assert out.splitlines()[0].startswith("ISSUES  1; none called new, since the logs start ")


def test_with_no_issue_scan_opens_on_needs_attention(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    _code, out = _scan(capsys, root)
    assert out.splitlines()[0].startswith("NEEDS ATTENTION (")
    assert "ISSUES" not in out


def test_all_prints_no_issue_group(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    _session(root, 2, NOW - timedelta(days=20), [NOW - timedelta(hours=30)])
    _code, out = _scan(capsys, root, "--all")
    assert "ISSUES" not in out


def test_a_silenced_detector_forms_no_issue(tmp_path, capsys, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('[detectors]\noff = ["send_undelivered"]\n', encoding="utf-8")
    monkeypatch.setenv("AGENT_POSTMORTEM_CONFIG", str(config))
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    _session(root, 2, NOW - timedelta(days=20), [NOW - timedelta(hours=30)])
    _code, out = _scan(capsys, root)
    assert "ISSUES" not in out


def test_scan_issues_lists_every_issue(tmp_path, capsys):
    root = tmp_path / "projects"
    first = NOW - timedelta(days=19)
    _session(root, 1, NOW - timedelta(days=20), [first])
    _session(root, 2, NOW - timedelta(days=10), [NOW - timedelta(days=9)])
    latest = NOW - timedelta(hours=30)
    path = _session(root, 3, NOW - timedelta(days=3), [latest])
    code, out = _scan(capsys, root, "--issues")
    assert out == (
        f"ISSUES (1 across 3 runs, logs from {(NOW - timedelta(days=20)).date().isoformat()}; "
        "0 new, first seen in the last 7 days)\n"
        f"  send_undelivered  major  first {first.date().isoformat()}, last "
        f"{latest.date().isoformat()}, 3 runs, 3 findings\n"
        "    last 7 days: 1 run; the 7 days before: 1\n"
        f"    e.g. {_run_id(path)}  1d ago  {_title(path)}\n"
        "  open an example: agent-postmortem run <run id>\n"
    )
    assert code == 0


def test_one_finding_counts_in_every_window_its_evidence_falls_in(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [NOW - timedelta(days=9), NOW - timedelta(hours=30)])
    _code, out = _scan(capsys, root, "--issues")
    assert "    last 7 days: 1 run; the 7 days before: 1\n" in out


def test_issues_and_all_together_are_a_usage_error(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    with pytest.raises(SystemExit) as exc:
        main(["scan", "--root", str(root), "--issues", "--all"])
    assert exc.value.code == 1


def test_json_carries_issues_and_new_issues(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [])
    lost = NOW - timedelta(hours=30)
    path = _session(root, 2, NOW - timedelta(days=20), [lost])
    _code, out = _scan(capsys, root, "--issues", "--json")
    document = json.loads(out)
    assert set(document) == {"schema", "disclosure", "document", "logs_from",
                             "history_before_window", "issues"}
    assert (document["schema"], document["document"], document["history_before_window"]) == (
        3, "issues", True)
    (entry,) = document["issues"]
    assert entry["detector"] == "send_undelivered"
    assert entry["signature"] is None
    assert (entry["new"], entry["runs"], entry["runs_last_7_days"]) == (True, 1, 1)
    assert entry["example"]["run_id"] == _run_id(path)
    assert entry["example"]["title"] == _title(path)

    _code, out = _scan(capsys, root, "--json")
    assert json.loads(out)["new_issues"] == document["issues"]


def test_scan_json_has_no_new_issues_key_when_nothing_is_new(tmp_path, capsys):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [NOW - timedelta(days=19)])
    _code, out = _scan(capsys, root, "--json")
    assert "new_issues" not in json.loads(out)


@pytest.mark.parametrize("extra", [(), ("--issues",), ("--json",), ("--issues", "--json")])
def test_a_warm_scan_prints_what_a_cold_scan_prints(tmp_path, capsys, extra):
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [NOW - timedelta(days=19)])
    _session(root, 2, NOW - timedelta(days=20), [NOW - timedelta(hours=30)])
    _session(root, 3, NOW - timedelta(days=4), [NOW - timedelta(days=4)])
    _code, cold = _scan(capsys, root, *extra)
    _code, warm = _scan(capsys, root, *extra)
    _code, fresh = _scan(capsys, root, "--no-cache", *extra)
    assert cold == warm == fresh


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_the_issue_list_reads_no_live_session_tail(tmp_path, capsys, monkeypatch, extra):
    """`--issues` prints no LIVE NOW row, so it reads no session's unread tail (4.7)."""
    from agent_postmortem import status

    def refuse(*_args, **_kwargs):
        raise AssertionError("silent_commands read for --issues")

    monkeypatch.setattr(status, "silent_commands", refuse)
    root = tmp_path / "projects"
    _session(root, 1, NOW - timedelta(days=20), [NOW - timedelta(hours=30)])
    code, _out = _scan(capsys, root, "--issues", *extra)
    assert code == 0
