"""The issue view (docs/DESIGN.md 4.15): findings grouped across runs by detector and signature,
each with first seen, affected runs, the change over the last 7 days and one example. These tests
drive the pure functions in agent_postmortem.issues; tests/test_scan_issues.py drives `scan`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_postmortem import issues
from agent_postmortem.disclosure import DisclosureContext
from agent_postmortem.models import Finding, TitleParts
from agent_postmortem.redact import Redactor

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
RUN_PATH = Path("/tmp/synthetic-run")


def _finding(detector="send_undelivered", severity="major", *, metrics=None, evidence=None,
             agent_id=None, title="2 of 3 messages were not delivered", title_parts=None):
    return Finding(
        detector=detector, severity=severity, title=title, run_id="s_synthetic01",
        agent_id=agent_id, evidence=evidence if evidence is not None else [], metrics=metrics or {},
        rule_id=None, title_parts=title_parts,
    )


def _event(name: str, line: int, ts: datetime | None):
    return SimpleNamespace(path=RUN_PATH / name, line_no=line, ts=ts)


def _attempt(agent_id: str, label: str, events=(), last_ts=None, cwd=None):
    facts = SimpleNamespace(cwds=[cwd]) if cwd else None
    return SimpleNamespace(agent_id=agent_id, label=label, events=list(events), last_ts=last_ts,
                           first_ts=None, facts=facts)


def _run(*, main_events=(), attempts=(), started_at=None, run_id="s_synthetic01", main_last=None,
         agents=None):
    main = SimpleNamespace(agent_id="main", label="", events=list(main_events), last_ts=main_last,
                           first_ts=None, facts=None)
    if agents is None:
        agents = [SimpleNamespace(label=a.label, attempts=[a]) for a in attempts]
    return SimpleNamespace(run_id=run_id, path=RUN_PATH, main=main, attempts=list(attempts),
                           agents=agents, started_at=started_at)


# --- 4.15.1 signature ------------------------------------------------------------------------


@pytest.mark.parametrize("detector, metrics, signature", [
    ("attempt_failed", {"cause": "usage_limit_5h"}, "usage_limit_5h"),
    ("attempt_failed", {"cause": "task_notification_failed"}, "task_notification_failed"),
    ("mislabeled_kill", {"cause": "runtime"}, "runtime"),
    ("claim_contradiction", {"clauses": ["tests_failed", "ok_false"]}, "tests_failed"),
    ("claim_contradiction", {"clauses": ["ok_false"]}, "ok_false"),
    ("codex_write_denied", {"marker": ["sandbox_write_denied", "shell_guard_block"]},
     "sandbox_write_denied"),
    ("permission_denied", {"count": 3, "auto_mode": 1, "user": 2, "permission_rule": 0,
                           "safety_check": 0}, "user"),
    # a tie goes to the detector's own kind order: auto_mode before user
    ("permission_denied", {"count": 2, "auto_mode": 1, "user": 1, "permission_rule": 0,
                           "safety_check": 0}, "auto_mode"),
    ("send_undelivered", {"count": 2}, None),
    ("bash_timeout", {"count": 1}, None),
])
def test_the_signature_comes_from_the_detector_vocabulary(detector, metrics, signature):
    assert issues.signature_of(_finding(detector, metrics=metrics)) == signature


@pytest.mark.parametrize("detector, metrics", [
    ("attempt_failed", {"cause": "a cause a later build adds"}),
    ("attempt_failed", {}),
    ("mislabeled_kill", {"cause": "/tmp/synthetic/not-a-cause"}),
    ("claim_contradiction", {"clauses": []}),
    ("claim_contradiction", {"clauses": "tests_failed"}),
    ("codex_write_denied", {"marker": ["not_a_marker"]}),
    ("permission_denied", {"count": 0}),
])
def test_a_value_outside_the_vocabulary_is_other_and_never_printed(detector, metrics):
    assert issues.signature_of(_finding(detector, metrics=metrics)) == "other"


def test_an_issue_name_carries_its_signature_when_it_has_one():
    assert issues.issue_name("claim_contradiction", "tests_failed") == (
        "claim_contradiction (tests_failed)"
    )
    assert issues.issue_name("send_undelivered", None) == "send_undelivered"


# --- 4.15.2 when a finding happened -----------------------------------------------------------


def test_a_finding_is_dated_by_every_event_its_evidence_lines_name():
    when, later = NOW - timedelta(days=1), NOW - timedelta(hours=2)
    run = _run(main_events=[_event("s.jsonl", 4, NOW - timedelta(days=20)), _event("s.jsonl", 5, when),
                            _event("s.jsonl", 7, later)],
               started_at=NOW - timedelta(days=20))
    finding = _finding(evidence=["s.jsonl:7: later", "s.jsonl:5: SendMessage result: queued",
                                 "s.jsonl:99: no such line"])
    assert issues.finding_times(run, finding) == [when, later]


def test_a_subagent_events_date_its_finding():
    when = NOW - timedelta(hours=3)
    attempt = _attempt("a1", "synthetic-worker", events=[_event("subagents/agent-a1.jsonl", 9, when)])
    run = _run(attempts=[attempt], started_at=NOW - timedelta(days=9))
    finding = _finding("bash_timeout", "minor", agent_id="a1",
                       evidence=["subagents/agent-a1.jsonl:9: Bash timed out"])
    assert issues.finding_times(run, finding) == [when]


def test_an_event_without_a_timestamp_dates_nothing():
    run = _run(main_events=[_event("s.jsonl", 5, None)], started_at=NOW - timedelta(days=9))
    assert issues.finding_times(run, _finding(evidence=["s.jsonl:5: x"])) == [NOW - timedelta(days=9)]


def test_without_a_matching_event_the_attempt_last_time_dates_it():
    last = NOW - timedelta(days=2)
    attempt = _attempt("a1", "synthetic-worker", last_ts=last)
    run = _run(attempts=[attempt], started_at=NOW - timedelta(days=9))
    finding = _finding("claim_contradiction", agent_id="a1", evidence=["journal.jsonl:12"])
    assert issues.finding_times(run, finding) == [last]


def test_a_main_thread_finding_falls_back_to_the_main_thread_last_time():
    last = NOW - timedelta(hours=1)
    run = _run(main_events=[_event("s.jsonl", 5, None)], started_at=NOW - timedelta(days=20),
               main_last=last)
    finding = _finding("bash_timeout", "minor", agent_id="main", evidence=["s.jsonl:5: x"])
    assert issues.finding_times(run, finding) == [last]


def test_a_date_with_an_offset_is_kept_in_utc():
    pacific = timezone(timedelta(hours=-7))
    when = datetime(2026, 9, 30, 5, 0, tzinfo=pacific)
    run = _run(main_events=[_event("s.jsonl", 5, when)], started_at=None)
    (fact,) = issues.run_issue_facts(run, [_finding(evidence=["s.jsonl:5: x"])])
    assert fact["dates"] == ["2026-09-30T12:00:00+00:00"]
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=None)
    (entry,) = issues.json_entries(view["issues"], _share())
    assert entry["first_seen"] == "2026-09-30T12:00:00+00:00"


def test_last_the_run_start_dates_it_and_with_nothing_it_is_undated():
    start = NOW - timedelta(days=9)
    assert issues.finding_times(_run(started_at=start), _finding(evidence=[])) == [start]
    assert issues.finding_times(_run(started_at=None), _finding(evidence=["x.jsonl:3: y"])) == []


# --- 4.15.7 per-run facts ---------------------------------------------------------------------


def test_run_facts_keep_one_entry_per_key_with_its_dates_and_latest_example():
    early, late = NOW - timedelta(days=3), NOW - timedelta(days=1)
    run = _run(main_events=[_event("s.jsonl", 3, early), _event("s.jsonl", 8, late)],
               started_at=NOW - timedelta(days=4))
    findings = [
        _finding(evidence=["s.jsonl:3: first"], title="early title", severity="minor"),
        _finding(evidence=["s.jsonl:8: second"], title="late title", severity="major"),
        _finding(evidence=["s.jsonl:8: again"], title="same instant", severity="minor"),
        _finding("wasted_time", "info", evidence=["s.jsonl:3: x"]),
    ]
    facts = issues.run_issue_facts(run, findings)
    assert facts == [{
        "detector": "send_undelivered", "signature": None, "severity": "major", "findings": 3,
        "dates": [early.isoformat(), late.isoformat()],
        "example": {"at": late.isoformat(), "title": "late title", "template": None, "path": None,
                    "path_base": None, "labels": []},
    }]


def test_an_info_finding_never_forms_an_issue():
    run = _run(started_at=NOW)
    assert issues.run_issue_facts(run, [_finding("wasted_time", "info")]) == []
    assert issues.run_issue_facts(run, [_finding("mislabeled_kill", "info",
                                                 metrics={"cause": "parent_stop"})]) == []


def test_the_example_keeps_its_title_parts_and_the_labels_its_title_names():
    attempt = _attempt("a1", "synthetic-label", last_ts=NOW, cwd="/tmp/work")
    other = _attempt("a2", "unnamed-other", last_ts=NOW)
    run = _run(attempts=[attempt, other], started_at=NOW)
    parts = TitleParts(template="synthetic-label: report {path} is missing",
                       path="out/report.md")
    finding = _finding("claim_contradiction", agent_id="a1", metrics={"clauses": ["ok_false"]},
                       title=parts.raw(), title_parts=parts)
    (fact,) = issues.run_issue_facts(run, [finding])
    assert fact["example"] == {"at": NOW.isoformat(), "title": parts.raw(),
                               "template": "synthetic-label: report {path} is missing",
                               "path": "out/report.md", "path_base": "/tmp/work",
                               "labels": ["synthetic-label"]}


def test_a_retry_renamed_after_its_first_attempt_keeps_the_label_its_title_names():
    """silent_retry titles the logical agent's label, which a renamed retry no longer carries."""
    first = _attempt("a1", "private-original", last_ts=NOW - timedelta(hours=2))
    retry = _attempt("a2", "renamed-retry", last_ts=NOW - timedelta(hours=1))
    run = _run(attempts=[first, retry], started_at=NOW - timedelta(hours=3),
               agents=[SimpleNamespace(label="private-original", attempts=[first, retry])])
    finding = _finding("silent_retry", agent_id="a2", title="private-original restarted 1 time, "
                       "4m wasted")
    (fact,) = issues.run_issue_facts(run, [finding])
    assert fact["example"]["labels"] == ["private-original"]
    view = issues.build([("wf_00000000-a01", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    shared = "\n".join(issues.scan_lines(view, _share(), NOW))
    assert "private-original" not in shared
    assert "agent-1 restarted 1 time" in shared


# --- 4.15.3 grouping across runs --------------------------------------------------------------


def _fact(detector="send_undelivered", signature=None, severity="major", dates=(), title="t",
          label=None, findings=None):
    iso = [d.isoformat() for d in dates]
    return {"detector": detector, "signature": signature, "severity": severity,
            "findings": findings if findings is not None else max(len(iso), 1), "dates": iso,
            "example": {"at": iso[-1] if iso else None, "title": title, "template": None,
                        "path": None, "path_base": None,
                        "labels": [label] if label else []}}


def test_an_issue_counts_runs_windows_and_first_and_last_seen():
    per_run = [
        ("s_run000001", [_fact(dates=[NOW - timedelta(days=20)])]),
        ("s_run000002", [_fact(dates=[NOW - timedelta(days=10), NOW - timedelta(days=9)])]),
        ("s_run000003", [_fact(dates=[NOW - timedelta(days=8), NOW - timedelta(days=1)])]),
        ("s_run000004", [_fact(dates=[NOW - timedelta(hours=2)], title="latest")]),
    ]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))
    (issue,) = view["issues"]
    assert issue["runs"] == 4
    assert issue["findings"] == 6
    assert issue["first"] == NOW - timedelta(days=20)
    assert issue["last"] == NOW - timedelta(hours=2)
    assert issue["runs_7d"] == 2  # run 3 (one finding inside) and run 4
    assert issue["runs_prev"] == 2  # runs 2 and 3
    assert issue["new"] is False
    assert issue["example"]["run_id"] == "s_run000004"
    assert issue["example"]["title"] == "latest"


def test_an_issue_first_seen_this_week_is_new_when_the_logs_reach_back_further():
    per_run = [("s_run000001", [_fact(dates=[NOW - timedelta(days=2)])])]
    assert issues.build(per_run, NOW, logs_from=NOW - timedelta(days=8))["issues"][0]["new"] is True
    short = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=6))
    assert short["history_before_window"] is False
    assert short["issues"][0]["new"] is False
    assert issues.build(per_run, NOW, logs_from=None)["issues"][0]["new"] is False


def test_a_date_after_now_counts_as_recent():
    """`now` is read when the scan starts; a live session can append while the scan reads it."""
    per_run = [("s_run000001", [_fact(dates=[NOW + timedelta(seconds=40)])])]
    (issue,) = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))["issues"]
    assert (issue["runs_7d"], issue["new"]) == (1, True)


def test_an_undated_finding_counts_in_runs_but_never_in_a_date_or_window():
    per_run = [
        ("s_run000001", [_fact(dates=[])]),
        ("s_run000002", [_fact(dates=[NOW - timedelta(days=3)])]),
    ]
    (issue,) = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))["issues"]
    assert (issue["runs"], issue["runs_7d"], issue["first"]) == (2, 1, NOW - timedelta(days=3))
    assert issue["example"]["run_id"] == "s_run000002"


def test_issues_sort_new_first_then_severity_then_recent_runs_then_all_runs():
    old = NOW - timedelta(days=20)
    per_run = [
        ("s_run000001", [_fact("bash_timeout", None, "minor", [old, NOW - timedelta(days=1)]),
                         _fact("silent_retry", None, "major", [old]),
                         _fact("attempt_failed", "api_error", "major", [old, NOW - timedelta(days=1)])]),
        ("s_run000002", [_fact("bash_timeout", None, "minor", [NOW - timedelta(days=1)]),
                         _fact("attempt_failed", "api_error", "major", [NOW - timedelta(days=2)])]),
        ("s_run000003", [_fact("session_restarted", None, "minor", [NOW - timedelta(days=1)]),
                         _fact("workflow_failed", None, "major", [old]),
                         _fact("silent_retry", None, "major", [old])]),
    ]
    view = issues.build(per_run, NOW, logs_from=old - timedelta(days=1))
    assert [(i["detector"], i["signature"]) for i in view["issues"]] == [
        ("session_restarted", None),  # new
        ("attempt_failed", "api_error"),  # major, 2 runs in 7 days
        ("silent_retry", None),  # major, 0 in 7 days, 2 runs
        ("workflow_failed", None),  # major, 0 in 7 days, 1 run
        ("bash_timeout", None),  # minor
    ]


def test_the_worst_severity_names_the_issue():
    per_run = [("s_run000001", [_fact(severity="minor", dates=[NOW])]),
               ("s_run000002", [_fact(severity="major", dates=[NOW])])]
    assert issues.build(per_run, NOW, logs_from=None)["issues"][0]["severity"] == "major"


# --- 4.15.4 and 4.15.5 text -------------------------------------------------------------------


def _share() -> Redactor:
    return Redactor(enabled=True)


def test_the_scan_group_lists_new_issues_with_an_example():
    per_run = [("s_run000001", [_fact("session_restarted", None, "minor",
                                      [NOW - timedelta(hours=30)], title="session was restarted 1 time")]),
               ("s_run000002", [_fact("silent_retry", None, "major", [NOW - timedelta(days=20)])])]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=21))
    assert issues.scan_lines(view, _share(), NOW) == [
        "NEW ISSUES (1 of 2 issues first seen in the last 7 days; all: agent-postmortem scan --issues)",
        "  session_restarted  minor  first 2026-09-29, 1 run in the last 7 days, none before",
        "    e.g. s_run000001  1d ago  session was restarted 1 time",
    ]


def test_the_scan_group_shows_three_and_says_so():
    per_run = [(f"s_run00000{n}", [_fact(f"detector_{n}", None, "minor", [NOW - timedelta(days=1)])])
               for n in range(1, 6)]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))
    lines = issues.scan_lines(view, _share(), NOW)
    assert lines[0] == ("NEW ISSUES (5 of 5 issues first seen in the last 7 days; showing 3; "
                        "all: agent-postmortem scan --issues)")
    assert len(lines) == 1 + 3 * 2


def test_with_nothing_new_the_scan_group_is_one_line():
    per_run = [("s_run000001", [_fact(dates=[NOW - timedelta(days=20), NOW - timedelta(days=1)])])]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))
    assert issues.scan_lines(view, _share(), NOW) == [
        "ISSUES  1, none first seen in the last 7 days: agent-postmortem scan --issues",
    ]


def test_with_too_little_history_the_scan_group_says_why_nothing_is_new():
    per_run = [("s_run000001", [_fact(dates=[NOW - timedelta(days=1)])])]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=3))
    assert issues.scan_lines(view, _share(), NOW) == [
        "ISSUES  1; none called new, since the logs start 2026-09-27, under 7 days ago: "
        "agent-postmortem scan --issues",
    ]


def test_with_no_issue_the_scan_group_is_absent():
    assert issues.scan_lines(issues.build([], NOW, logs_from=None), _share(), NOW) == []


def test_the_issues_list_prints_every_part_of_an_issue():
    per_run = [
        ("s_run000001", [_fact("session_restarted", None, "minor", [NOW - timedelta(hours=30)],
                               title="session was restarted 1 time")]),
        ("s_run000002", [_fact("silent_retry", None, "major",
                               [NOW - timedelta(days=20), NOW - timedelta(days=9)], findings=2,
                               title="worker restarted 1 time, 4m wasted")]),
    ]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=21))
    assert issues.render_text(view, 7, _share(), NOW, limit=10) == (
        "ISSUES (2 across 7 runs, logs from 2026-09-09; 1 new, first seen in the last 7 days)\n"
        "  NEW  session_restarted  minor  first 2026-09-29, last 2026-09-29, 1 run, 1 finding\n"
        "    last 7 days: 1 run; the 7 days before: 0\n"
        "    e.g. s_run000001  1d ago  session was restarted 1 time\n"
        "  silent_retry  major  first 2026-09-10, last 2026-09-21, 1 run, 2 findings\n"
        "    last 7 days: 0 runs; the 7 days before: 1\n"
        "    e.g. s_run000002  9d ago  worker restarted 1 time, 4m wasted\n"
        "  open an example: agent-postmortem run <run id>\n"
    )


def test_the_issues_list_says_when_it_is_cut_short_or_empty():
    per_run = [(f"s_run00000{n}", [_fact(f"detector_{n}", None, "minor", [NOW - timedelta(days=9)])])
               for n in range(1, 4)]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=30))
    text = issues.render_text(view, 3, _share(), NOW, limit=2)
    assert text.splitlines()[0] == (
        "ISSUES (3 across 3 runs, logs from 2026-08-31; 0 new, first seen in the last 7 days; "
        "showing 2, use --limit N for more)"
    )
    assert text.count("  e.g. ") == 2
    assert issues.render_text(issues.build([], NOW, logs_from=None), 4, _share(), NOW, limit=10) == (
        "ISSUES (0 across 4 runs)\n  no finding of minor severity or worse\n"
    )


def test_the_issues_list_header_says_why_nothing_is_new_with_little_history():
    per_run = [("s_run000001", [_fact(dates=[NOW - timedelta(days=1)])])]
    view = issues.build(per_run, NOW, logs_from=NOW - timedelta(days=3))
    assert issues.render_text(view, 1, _share(), NOW, limit=10).splitlines()[0] == (
        "ISSUES (1 across 1 run, logs from 2026-09-27; none called new: the logs start under "
        "7 days ago)"
    )


# --- privacy -----------------------------------------------------------------------------------


def test_an_example_title_names_its_agent_by_pseudonym_below_raw():
    fact = _fact("attempt_failed", "api_error", "major", [NOW - timedelta(days=1)],
                 title="synthetic-secret-label attempt 1 failed: a server error occurred",
                 label="synthetic-secret-label")
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    shared = "\n".join(issues.scan_lines(view, _share(), NOW))
    assert "synthetic-secret-label" not in shared
    assert "agent-1 attempt 1 failed: a server error occurred" in shared
    raw = "\n".join(issues.scan_lines(view, Redactor(enabled=False), NOW))
    assert "synthetic-secret-label attempt 1 failed" in raw


def test_at_local_an_example_title_names_its_agent_as_run_does():
    """`run --local` prints an attempt's real label in a title; so does the example."""
    fact = _fact("attempt_failed", "api_error", "major", [NOW - timedelta(days=1)],
                 title="synthetic-secret-label attempt 1 failed: a server error occurred",
                 label="synthetic-secret-label")
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    for render in (lambda r: "\n".join(issues.scan_lines(view, r, NOW)),
                   lambda r: issues.render_text(view, 1, r, NOW, limit=10),
                   lambda r: issues.json_entries(view["issues"], r)[0]["example"]["title"]):
        local = Redactor(context=DisclosureContext(level="local", home=Path("/tmp/nohome")))
        assert "synthetic-secret-label attempt 1 failed" in render(local)
        assert "synthetic-secret-label" not in render(_share())


def test_an_example_title_path_is_registered_like_run_registers_it():
    """`run` registers a report path before any title, so even a /tmp path prints as path-N."""
    fact = _fact("claim_contradiction", "report_path_missing", "major", [NOW - timedelta(days=1)])
    fact["example"].update({"title": "report /tmp/private-report.md is missing",
                            "template": "report {path} is missing",
                            "path": "/tmp/private-report.md"})
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    for render in (lambda r: "\n".join(issues.scan_lines(view, r, NOW)),
                   lambda r: issues.render_text(view, 1, r, NOW, limit=10),
                   lambda r: issues.json_entries(view["issues"], r)[0]["example"]["title"]):
        shown = render(_share())
        assert "private-report" not in shown
        assert "report path-1 is missing" in shown


def test_an_example_title_renders_its_path_by_the_level_rule():
    """5.1: at share a path outside home and /tmp prints as path-N, and raw prints it whole."""
    fact = _fact("claim_contradiction", "report_path_missing", "major", [NOW - timedelta(days=1)])
    fact["example"].update({"title": "report /srv/private-area/out.md is missing",
                            "template": "report {path} is missing",
                            "path": "/srv/private-area/out.md"})
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    shared = "\n".join(issues.scan_lines(view, _share(), NOW))
    assert "private-area" not in shared
    assert "report path-1 is missing" in shared
    raw = "\n".join(issues.scan_lines(view, Redactor(enabled=False), NOW))
    assert "report /srv/private-area/out.md is missing" in raw


# --- 4.15.6 JSON -------------------------------------------------------------------------------


def test_a_json_entry_has_the_contract_keys():
    fact = _fact("attempt_failed", "api_error", "major", [NOW - timedelta(days=1)],
                 title="synthetic-secret-label attempt 1 failed", label="synthetic-secret-label")
    view = issues.build([("s_run000001", [fact])], NOW, logs_from=NOW - timedelta(days=30))
    (entry,) = issues.json_entries(view["issues"], _share())
    assert entry == {
        "detector": "attempt_failed", "signature": "api_error", "severity": "major", "new": True,
        "first_seen": (NOW - timedelta(days=1)).isoformat(),
        "last_seen": (NOW - timedelta(days=1)).isoformat(),
        "runs": 1, "findings": 1, "runs_last_7_days": 1, "runs_previous_7_days": 0,
        "example": {"run_id": "s_run000001", "at": (NOW - timedelta(days=1)).isoformat(),
                    "title": "agent-1 attempt 1 failed"},
    }
