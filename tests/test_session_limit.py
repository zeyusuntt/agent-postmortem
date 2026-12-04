"""Synthetic terminal session usage-limit regressions."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agent_postmortem import reader, report, severity
from agent_postmortem.detectors import all_detectors, run_detectors, run_tooling_detectors
from agent_postmortem.detectors.base import final_event
from agent_postmortem.redact import Redactor

ROOT = Path(__file__).parent / "fixtures" / "runs"
SID = "00000000-0000-4000-8000-000000000000"


def _path(case):
    return ROOT / case / "-tmp-synthetic-project" / f"{SID}.jsonl"


def _findings(run):
    return [f for f in run_detectors(run) if f.detector == "session_limit"]


def _copy_with_tail(tmp_path, tail=(), text=None):
    path = tmp_path / "-tmp-synthetic-project" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True)
    shutil.copyfile(_path("session_limit_terminal"), path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if text is not None:
        rows[-1]["message"]["content"] = text
    for entry in tail:
        rows.append({"timestamp": "2026-09-26T09:01:00Z", "sessionId": SID, **entry})
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return reader.load_session(path)


@pytest.mark.parametrize("case,label,marker", [
    ("session_limit_terminal", "session", "usage_limit_session"),
    ("session_limit_weekly", "weekly", "usage_limit_weekly"),
    ("session_limit_5h", "5-hour", "usage_limit_5h"),
])
def test_terminal_session_limit(case, label, marker):
    run = reader.load_session(_path(case))
    (finding,) = _findings(run)
    assert finding.title == f"session stopped on its {label} usage limit, resets 12:10am, and did nothing after"
    assert finding.agent_id is None
    assert finding.severity == "major"
    assert finding.metrics == {"count": 1}
    assert finding.rule_id == "R-USAGE-LIMIT"
    assert finding.evidence[0].startswith(f"{SID}.jsonl:2:")
    (hit,) = [hit for hit in run.main.marker_hits if hit.marker == marker]
    assert hit.anchored and not hit.in_payload
    assert report.verdict_of(run, _findings(run)) == "DEGRADED"


@pytest.mark.parametrize("tail", [
    [{"type": "attachment", "attachment": {"type": "hook_success"}}],
    [{"type": "system", "content": "Synthetic metadata"}],
    [{"type": "file-history-snapshot", "snapshot": {}}],
    [{"type": "attachment"}, {"type": "system"}, {"type": "progress"}],
])
def test_trailing_non_conversation_entries_do_not_hide_limit(tmp_path, tail):
    run = _copy_with_tail(tmp_path, tail)
    assert len(_findings(run)) == 1
    assert final_event(run.main.events).line_no == 2


@pytest.mark.parametrize("entry", [
    {"type": "user", "message": {"content": "Synthetic prompt: continue."}},
    {"type": "assistant", "message": {"content": "Synthetic response: continued."}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "sample", "name": "Read", "input": {"file_path": "/tmp/sample.txt"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "sample", "content": "Synthetic result"}]}},
    {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "Synthetic thought"}]}},
    {"type": "user", "message": {"content": []}},
    {"type": "assistant", "message": {"content": []}},
])
def test_any_later_user_or_assistant_entry_prevents_limit(tmp_path, entry):
    run = _copy_with_tail(tmp_path, [entry])
    assert not _findings(run)
    assert final_event(run.main.events).line_no == 3
    assert not any(hit.anchored for hit in run.main.marker_hits if hit.marker.startswith("usage_limit_"))


@pytest.mark.parametrize("text", [
    "Synthetic quote: You've hit your session limit · resets 12:10am",
    "You've hit your 5-hour limit · resets",  # exact prefix requires trailing space
    "Synthetic unknown API limit message",
])
def test_marker_decoys_do_not_fire(tmp_path, text):
    assert not _findings(_copy_with_tail(tmp_path, text=text))


@pytest.mark.parametrize("remainder,expected", [("", ""), ("<>;", ""), ("12:10am (America/Los_Angeles)<>", ", resets 12:10am (America/Los_Angeles)"), ("x" * 80, ", resets " + "x" * 40)])
def test_reset_time_cleaning(tmp_path, remainder, expected):
    run = _copy_with_tail(tmp_path, text="  You've hit your 5-hour limit · resets " + remainder)
    (finding,) = _findings(run)
    assert finding.title == f"session stopped on its 5-hour usage limit{expected}, and did nothing after"


def test_scope_is_main_session_only():
    assert not _findings(reader.load_session(_path("session_limit_later_work")))
    run = reader.load_run(ROOT / "attempt_failed_5h")
    detector = next(d for d in all_detectors() if d.id == "session_limit")
    assert detector.kinds == frozenset({"session"})
    assert not detector.run(run)
    session = reader.load_session(_path("session_limit_terminal"))
    session.attempts = [session.main]
    session.main = None
    assert not detector.run(session)


def test_report_json_disclosure_and_major_no_input():
    run = reader.load_session(_path("session_limit_terminal"))
    findings = _findings(run)
    assert severity.INPUT_NAMES["session_limit"] == ()
    assert severity.resolve(run, "session_limit") == "major"
    payload = report.to_json(run, findings)
    assert payload["verdict"] == "DEGRADED"
    assert {"rule_id": "R-USAGE-LIMIT", "count": 1} in payload["rules"]
    assert payload["findings"][0]["detector"] == "session_limit"
    assert payload["findings"][0]["agent_id"] is None
    assert "session stopped on its session usage limit" in payload["findings"][0]["title"]
    assert payload["findings"][0]["evidence"][0].endswith(":2 [usage_limit_session]")
    text = report.render_run_text(run, findings, Redactor(), show_age=False)
    assert "DEGRADED" in text.splitlines()[0]
    assert "Session stopped on its session usage limit" in text
    assert not any(f.detector == "session_limit" for f in run_tooling_detectors(run))
