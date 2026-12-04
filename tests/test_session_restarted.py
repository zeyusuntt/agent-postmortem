"""A session Claude Code restarted after its process died says so in `run` (field test
2026-11-18: a SIGKILLed worker that the daemon restarted read CLEAN, with one story, "1 Bash
command timed out and moved to the background", taken for the kill).

Measured on 2.1.328: the restarted session's transcript holds the call it was in with no result,
then a meta user entry "Continue from where you left off. Note: this session was automatically
restarted after its process exited unexpectedly; ...", then the same call again, which here ran
into its own 120 s timeout. The timeout story is that second call's; the restart is told beside
it. Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path

from agent_postmortem import reader, report, severity
from agent_postmortem.detectors import run_detectors
from agent_postmortem.redact import Redactor

ROOT = Path(__file__).parent / "fixtures" / "runs"
SID = "00000000-0000-4000-8000-000000000000"


def _run(case: str):
    return reader.load_session(ROOT / case / "-tmp-synthetic-project" / f"{SID}.jsonl")


def _found(run):
    return [f for f in run_detectors(run) if f.detector == "session_restarted"]


def test_a_restart_note_is_a_finding_with_the_call_it_cut_off():
    run = _run("session_restarted")
    (finding,) = _found(run)
    assert finding.severity == "minor" and finding.agent_id is None
    assert finding.title == (
        "session was restarted 1 time after its process exited unexpectedly; "
        "1 Bash call it was in has no result, and the session may have run it again")
    assert finding.evidence[0].startswith(f"{SID}.jsonl:3")
    assert finding.metrics == {"count": 1, "calls_cut_off": 1}
    assert severity.resolve(run, "session_restarted") == "minor"


def test_the_run_report_tells_the_restart_beside_the_timeout():
    run = _run("session_restarted")
    findings = run_detectors(run)
    text = report.render_run_text(run, findings, Redactor(), show_age=False)
    assert "CLEAN" in text.splitlines()[0]  # minor: the verdict is not changed
    assert "restarted 1 time after its process exited unexpectedly" in text
    assert "timed out and moved to the background" in text


def test_no_note_no_finding_and_a_quoted_note_is_no_note():
    assert not _found(_run("session_restarted_none"))
