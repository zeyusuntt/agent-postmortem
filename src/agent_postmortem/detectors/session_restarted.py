"""session_restarted: Claude Code restarted a session after its process died (field test
2026-11-18: a SIGKILLed worker the daemon restarted read CLEAN, and its one story, a re-run
command's timeout, was taken for the kill).

Fires on each anchored, not-in-payload `session_restarted` hit in a session's own main transcript
(docs/DESIGN.md 4.13.2: a user entry whose text starts with the note Claude Code writes). The call
the session was in when its process died has no result: the newest tool call before each note
with no result anywhere in the transcript is counted as cut off, and only Claude Code's own tool
names are printed. Minor: the restart itself proves no work wrong, but a step in flight may have
run twice.
"""

from __future__ import annotations

from .. import severity
from ..models import Finding, Run
from .base import (
    Detector,
    anchored_marker_hits,
    event_for_marker_hit,
    evidence_line,
    make_finding_id,
)

ID = "session_restarted"
_OWN_TOOLS = frozenset({"Bash", "PowerShell", "Read", "Write", "Edit", "MultiEdit",
                        "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch"})


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


class SessionRestarted:
    id = ID
    severity_default = "minor"
    kinds = frozenset({"session"})

    def run(self, run: Run) -> list[Finding]:
        if run.kind != "session" or run.main is None:
            return []
        notes = [event for hit in anchored_marker_hits(run.main, ID)
                 if (event := event_for_marker_hit(run.main, hit)) is not None]
        if not notes:
            return []
        cut: list[str | None] = []
        taken: set[str] = set()
        for note in notes:
            before = [call for call in run.main.tool_calls
                      if call.line_no < note.line_no and call.result_line is None
                      and call.tool_use_id not in taken]
            if before:
                taken.add(before[-1].tool_use_id)
                cut.append(before[-1].tool_name)
        title = (f"session was restarted {_plural(len(notes), 'time')} after its process exited "
                 "unexpectedly")
        if cut:
            names = {name for name in cut}
            tool = next(iter(names)) if len(names) == 1 and next(iter(names)) in _OWN_TOOLS \
                else None
            calls = _plural(len(cut), f"{tool} call" if tool else "tool call")
            verb, pronoun = ("has", "it") if len(cut) == 1 else ("have", "them")
            title += (f"; {calls} it was in {verb} no result, and the session may have run "
                      f"{pronoun} again")
        evidence = [evidence_line(run, note) for note in notes]
        return [Finding(
            detector=ID, severity=severity.resolve(run, ID), title=title, run_id=run.run_id,
            agent_id=None, evidence=evidence,
            metrics={"count": len(notes), "calls_cut_off": len(cut)}, rule_id=None,
            finding_id=make_finding_id(run.run_id, ID, None, evidence[0]),
        )]


DETECTOR: Detector = SessionRestarted()
