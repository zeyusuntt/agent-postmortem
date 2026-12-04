"""A count of one reads in the singular ("1 subagents" in run, wasted_time and the totals lines;
the manager's go of 2026-11-18). Synthetic data only."""

from __future__ import annotations

from pathlib import Path

from agent_postmortem import reader, report
from agent_postmortem.detectors import run_detectors

FIXTURES = Path(__file__).parent / "fixtures" / "runs"


def _session(case: str):
    return reader.load_session(next((FIXTURES / case).rglob("*.jsonl")))


def test_one_subagent_in_the_session_summary():
    line = report._session_summary_line(_session("session_unattributed_long"))
    assert "; 1 subagent, 1 interrupted" in line, line


def test_one_subagent_in_the_wasted_time_title():
    run = _session("session_unattributed_long")
    (finding,) = [f for f in run_detectors(run) if f.detector == "wasted_time"]
    assert "; 1 subagent used " in finding.title, finding.title


def test_one_of_each_in_the_triage_totals_line():
    line = report._scan_triage_totals_line(
        "LAST 7 DAYS", {"workflow": {"runs": 1, "runs_with_retries": 0, "wasted_seconds": 0},
                        "session": {"runs": 1, "interrupted": 1}})
    assert "1 workflow run, 0 with retries" in line and "1 session run, 1 subagent interrupted" in line, line
    many = report._scan_triage_totals_line(
        "LAST 7 DAYS", {"workflow": {"runs": 2, "runs_with_retries": 0, "wasted_seconds": 0},
                        "session": {"runs": 0, "interrupted": 3}})
    assert "2 workflow runs" in many and "0 session runs, 3 subagents interrupted" in many, many


def test_one_of_each_in_the_scan_all_row():
    from agent_postmortem.redact import Redactor

    line = report._scan_row_line({"run_id": "wf_x", "date": "2026-11-18", "project": "p",
                                  "kind": "workflow", "agents": 1, "attempts": 1,
                                  "verdict": "CLEAN", "top_detector": None}, Redactor())
    assert "  1 agent  1 attempt  " in line, line
