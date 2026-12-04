"""Synthetic undelivered SendMessage regressions (field entry 2026-11-19: workers on another
machine sent their reports to an offline session; Claude Code accepted each with success true,
queued it, and the session they were meant for never got one)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_postmortem import reader, report
from agent_postmortem.detectors import run_detectors

ROOT = Path(__file__).parent / "fixtures" / "runs"
SID = "00000000-0000-4000-8000-000000000000"
OFFLINE = ("“Synthetic summary” → synthetic-tower (a Claude session on another machine, "
           "over Remote Control; not confirmed read — that session may hold it or refuse it, and "
           "this route reports nothing back; it is offline right now — delivery is queued until "
           "that machine reconnects)")
DELIVERED = "“Synthetic summary” → synthetic-other (a Claude session on another machine)"
FAILED = "No agent named 'synthetic-tower (3)' is reachable."


def _path(case):
    return ROOT / case / "-tmp-synthetic-project" / f"{SID}.jsonl"


def _findings(run):
    return [f for f in run_detectors(run) if f.detector == "send_undelivered"]


def _entry(n, typ, content):
    return {"type": typ, "timestamp": f"2026-09-26T09:{n:02d}:00.000Z", "sessionId": SID,
            "cwd": "/tmp/synthetic-project", "message": {"role": typ, "content": content}}


def _session(tmp_path, sends, *, tail=True, to="synthetic-tower", extra=None):
    """sends: (success, message) pairs, a raw result dict, or None for a call with no result."""
    rows = [_entry(0, "user", "Synthetic prompt: report when done.")]
    for i, outcome in enumerate(sends, start=1):
        call = f"toolu_synthetic_{i}"
        rows.append(_entry(i, "assistant", [{"type": "tool_use", "id": call, "name": "SendMessage",
                                             "input": {"to": to, "message": "Synthetic.", **(extra or {})}}]))
        if outcome is None:
            continue
        if isinstance(outcome, dict):
            block = {"type": "tool_result", "tool_use_id": call, **outcome}
        else:
            success, message = outcome
            block = {"type": "tool_result", "tool_use_id": call,
                     "content": json.dumps({"success": success, "message": message})}
        rows.append(_entry(i, "user", [block]))
    if tail:
        rows.append(_entry(59, "assistant", "Synthetic response: done."))
    path = tmp_path / "-tmp-synthetic-project" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return reader.load_session(path)


def test_offline_fixture_triggers():
    run = reader.load_session(_path("send_undelivered_offline"))
    (finding,) = _findings(run)
    assert finding.title == ("all 3 messages this session sent to other sessions were not "
                             "delivered: 2 queued for a session that was offline, 1 failed and "
                             "was not sent again")
    assert finding.severity == "major"
    assert finding.agent_id is None
    assert finding.metrics == {"count": 3, "sent": 3, "queued_offline": 2, "failed": 1}
    assert finding.evidence == [
        f"{SID}.jsonl:3: SendMessage result: not sent",
        f"{SID}.jsonl:5: SendMessage result: queued for a session that was offline",
        f"{SID}.jsonl:7: SendMessage result: queued for a session that was offline",
    ]
    assert report.verdict_of(run, _findings(run)) == "DEGRADED"


def test_failed_then_offline_is_not_recovered(tmp_path):
    (finding,) = _findings(_session(tmp_path, [(False, FAILED), (True, OFFLINE)]))
    assert finding.metrics["failed"] == 1
    assert finding.metrics["queued_offline"] == 1


def test_delivered_fixture_does_not_trigger():
    run = reader.load_session(_path("send_undelivered_delivered"))
    assert _findings(run) == []


def test_one_failed_send_with_no_retry(tmp_path):
    (finding,) = _findings(_session(tmp_path, [(False, FAILED)]))
    assert finding.title == ("the one message this session sent to another session was not "
                             "delivered: it failed and was not sent again")
    assert finding.severity == "major"
    assert finding.evidence == [f"{SID}.jsonl:3: SendMessage result: not sent"]


def test_offline_then_delivered_is_minor(tmp_path):
    (finding,) = _findings(_session(tmp_path, [(True, OFFLINE), (True, DELIVERED)]))
    assert finding.title == ("1 of 2 messages this session sent to other sessions was not "
                             "delivered: 1 queued for a session that was offline")
    assert finding.severity == "minor"


def test_failed_and_offline_both_counted(tmp_path):
    (finding,) = _findings(_session(tmp_path, [(True, OFFLINE), (False, FAILED)]))
    assert finding.title == ("all 2 messages this session sent to other sessions were not "
                             "delivered: 1 queued for a session that was offline, 1 failed and "
                             "was not sent again")
    assert finding.metrics == {"count": 2, "sent": 2, "queued_offline": 1, "failed": 1}


@pytest.mark.parametrize("sends", [
    [(False, FAILED), (True, DELIVERED)],
    [(True, DELIVERED)],
    # the agent's own summary may hold the words; only the runtime's closing clause counts
    [(True, "“it is offline right now — delivery is queued until that machine "
            "reconnects)” → synthetic-tower (a Claude session on another machine)")],
    [None],
    [(None, "not a send result")],
    [{"content": "not json"}],
])
def test_delivered_retried_or_unknown_does_not_trigger(tmp_path, sends):
    assert _findings(_session(tmp_path, sends)) == []


def test_is_error_result_is_a_failed_send(tmp_path):
    (finding,) = _findings(_session(tmp_path, [{"content": "Synthetic tool error", "is_error": True}]))
    assert finding.metrics["failed"] == 1


@pytest.mark.parametrize("subagent", [
    {"success": True, "message": "Message queued for delivery to synthetic-agent at its next tool round."},
    {"success": True, "resumedAgentId": "a000000000000000a", "message": "Synthetic."},
])
def test_a_send_to_a_subagent_is_not_counted(tmp_path, subagent):
    run = _session(tmp_path, [(True, OFFLINE), {"content": json.dumps(subagent)}])
    (finding,) = _findings(run)
    assert finding.title == ("the one message this session sent to another session was not "
                             "delivered: it was queued for a session that was offline")
    assert finding.severity == "major"


def test_names_and_summaries_stay_out(tmp_path):
    (finding,) = _findings(_session(tmp_path, [(True, OFFLINE), (False, FAILED)]))
    text = finding.title + " ".join(finding.evidence)
    assert "synthetic-tower" not in text and "Synthetic summary" not in text


def test_a_failed_send_to_a_subagent_id_is_not_counted(tmp_path):
    # a send to a stopped subagent by its id fails with Claude Code's "won't be resumed" result
    run = _session(tmp_path, [(False, "Synthetic agent was stopped by the user and won't be resumed.")],
                   to="a0000000000000001")
    assert _findings(run) == []


@pytest.mark.parametrize("extra", [{"recipient": "a0000000000000001"}, {"recipient_kind": "agent"}])
def test_a_child_named_in_to_with_its_id_or_kind_beside_is_not_counted(tmp_path, extra):
    run = _session(tmp_path, [(False, "Synthetic agent was stopped by the user and won't be resumed.")],
                   to="synthetic-child", extra=extra)
    assert _findings(run) == []
