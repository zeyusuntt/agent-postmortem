"""A session's own final conversational entry reports a usage limit."""
from __future__ import annotations

from .. import severity
from ..models import Finding, Run
from .attempt_failed import _RESET_TIME_FRAGMENTS, _clean_reset_time
from .base import (
    Detector,
    anchored_marker_hits,
    event_for_marker_hit,
    evidence_line,
    final_event,
    make_finding_id,
)

ID = "session_limit"
_LABELS = {
    "usage_limit_session": "session",
    "usage_limit_weekly": "weekly",
    "usage_limit_5h": "5-hour",
}


class SessionLimit:
    id = ID
    severity_default = "major"
    kinds = frozenset({"session"})

    def run(self, run: Run) -> list[Finding]:
        if run.kind != "session" or run.main is None:
            return []
        event = final_event(run.main.events)
        if event is None or event.raw_type != "assistant":
            return []
        for marker, label in _LABELS.items():
            hit = next((hit for hit in anchored_marker_hits(run.main, marker)
                        if hit.event_line == event.line_no), None)
            if hit is None:
                continue
            # Marker flattening uses the first text block of the entry. A later block
            # on that line may be a tool call or thinking, so locate its text event.
            source = event_for_marker_hit(run.main, hit)
            if source is None:
                continue
            fragment = _RESET_TIME_FRAGMENTS[marker]
            reset = _clean_reset_time(source.text.lstrip(" \t\r\n")[len(fragment):])
            reset_clause = f", resets {reset}" if reset else ""
            title = (
                f"session stopped on its {label} usage limit{reset_clause}, and did nothing after"
            )
            evidence = [evidence_line(run, source)]
            return [Finding(
                detector=ID, severity=severity.resolve(run, ID), title=title,
                run_id=run.run_id, agent_id=None, evidence=evidence,
                metrics={"count": 1}, rule_id="R-USAGE-LIMIT",
                finding_id=make_finding_id(run.run_id, ID, None, evidence[0]),
            )]
        return []


DETECTOR: Detector = SessionLimit()
