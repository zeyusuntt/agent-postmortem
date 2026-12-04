"""send_undelivered: messages a session sent to other sessions that never reached them (field
entry 2026-11-19: workers on another machine sent their reports to an offline session with the
manager's old name; Claude Code accepted each with `success` true and queued it, and the manager
got none of them).

Reads only a session's main transcript, from each SendMessage call's own result (the reader's
`send_outcome`): a send queued for an offline session, and a failed send that no later delivered
send followed, are not delivered. Major when the last message the session sent is one of them
(its last report never arrived), minor otherwise. No target name or message words are printed.
"""

from __future__ import annotations

from .. import severity
from ..models import Finding, Run
from .base import Detector, make_finding_id, relative_path

ID = "send_undelivered"
_ACCEPTED = frozenset({"delivered"})
_WHY = {"offline": "queued for a session that was offline", "failed": "not sent"}


def _title(offline: int, failed: int, sent: int, last_lost: bool) -> str:
    if sent == 1:
        why = ("it was queued for a session that was offline" if offline
               else "it failed and was not sent again")
        return f"the one message this session sent to another session was not delivered: {why}"
    lost = offline + failed
    head = (f"all {sent} messages this session sent to other sessions were not delivered"
            if lost == sent else
            f"{lost} of {sent} messages this session sent to other sessions "
            f"{'was' if lost == 1 else 'were'} not delivered")
    parts = []
    if offline:
        parts.append(f"{offline} queued for a session that was offline")
    if failed:
        parts.append(f"{failed} failed and {'was' if failed == 1 else 'were'} not sent again")
    title = f"{head}: {', '.join(parts)}"
    if last_lost and lost < sent:
        title += "; its last message is one of them"
    return title


class SendUndelivered:
    id = ID
    severity_default = "major"
    kinds = frozenset({"session"})

    def run(self, run: Run) -> list[Finding]:
        if run.kind != "session" or run.main is None:
            return []
        sends = [call for call in run.main.tool_calls
                 if call.send_outcome is not None and not call.ambiguous
                 and call.result_line is not None]
        if not sends:
            return []
        lost = [call for i, call in enumerate(sends)
                if call.send_outcome == "offline"
                or call.send_outcome == "failed"
                and not any(later.send_outcome in _ACCEPTED for later in sends[i + 1:])]
        if not lost:
            return []
        offline = sum(1 for call in lost if call.send_outcome == "offline")
        failed = len(lost) - offline
        last_lost = lost[-1] is sends[-1]
        if run.main.transcript_path is None:
            return []
        where = relative_path(run, run.main.transcript_path)
        evidence = [f"{where}:{call.result_line}: SendMessage result: {_WHY[call.send_outcome]}"
                    for call in lost]
        return [Finding(
            detector=ID,
            severity=severity.resolve(run, ID, position="final" if last_lost else "non_final"),
            title=_title(offline, failed, len(sends), last_lost), run_id=run.run_id,
            agent_id=None, evidence=evidence,
            metrics={"count": len(lost), "sent": len(sends), "queued_offline": offline,
                     "failed": failed},
            rule_id=None, finding_id=make_finding_id(run.run_id, ID, None, evidence[0]),
        )]


DETECTOR: Detector = SendUndelivered()
