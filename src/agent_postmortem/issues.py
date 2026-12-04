"""The issue view (docs/DESIGN.md 4.15): the findings of many runs grouped by detector and a
closed-vocabulary signature, each group with its first and last seen, the runs it touched, the
change over the last 7 days and one example.

Counting only: a run counts once per window however many findings it holds, the way `trend` and
`rules propose` count (docs/DESIGN.md 9). No model, no sampling, no free-text grouping.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Iterable

from . import report
from .detectors.base import relative_path
from .models import TitleParts
from .severity import VOCAB

WINDOW = timedelta(days=7)
SCAN_SHOWN = 3  # issues the default scan view lists (4.15.4: about 25 lines in all)
_RANK = {"critical": 0, "major": 1, "minor": 2}
_SCAN_POINTER = "agent-postmortem scan --issues"

# 4.15.1: each detector's signature vocabulary; a value outside it is "other".
_ATTEMPT_FAILED_CAUSES = frozenset({
    "usage_limit_session", "usage_limit_weekly", "usage_limit_5h", "machine_sleep", "api_error",
    "interrupted", "unattributed", "launch_result_failed", "task_notification_failed",
})
_CODEX_MARKERS = frozenset({"sandbox_write_denied", "shell_guard_block"})
_PERMISSION_KINDS = ("auto_mode", "user", "permission_rule", "safety_check")
OTHER = "other"

_EVIDENCE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::|$)")


def _known(value: object, vocabulary: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in vocabulary else OTHER


def signature_of(finding) -> str | None:
    """The finding's signature (4.15.1): a word from its detector's own vocabulary, `other` for
    anything else, None for a detector that has no signature (the detector is the issue)."""
    metrics = finding.metrics if isinstance(finding.metrics, dict) else {}
    detector = finding.detector
    if detector == "attempt_failed":
        return _known(metrics.get("cause"), _ATTEMPT_FAILED_CAUSES)
    if detector == "mislabeled_kill":
        return _known(metrics.get("cause"), VOCAB["cause"])
    if detector in ("claim_contradiction", "codex_write_denied"):
        values = metrics.get("clauses" if detector == "claim_contradiction" else "marker")
        if not isinstance(values, list) or not values:
            return OTHER
        vocabulary = VOCAB["clause"] if detector == "claim_contradiction" else _CODEX_MARKERS
        return _known(values[0], vocabulary)
    if detector == "permission_denied":
        counts = [
            (metrics.get(kind), kind) for kind in _PERMISSION_KINDS
            if isinstance(metrics.get(kind), int) and not isinstance(metrics.get(kind), bool)
            and metrics.get(kind) > 0
        ]
        if not counts:
            return OTHER
        best = max(count for count, _kind in counts)
        return next(kind for count, kind in counts if count == best)
    return None


def issue_name(detector: str, signature: str | None) -> str:
    return detector if signature is None else f"{detector} ({signature})"


def _aware(value: datetime) -> datetime:
    """In UTC (4.15.6): a naive value is read as UTC, an aware one converted."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _holders(run) -> list:
    """The run's main thread (a session's) and its attempts."""
    main = getattr(run, "main", None)
    return [main, *run.attempts] if main is not None else list(run.attempts)


def _event_times(run) -> dict[tuple[str, int], datetime]:
    """(path as evidence names it, line) -> timestamp, over the run's own transcript events."""
    times: dict[tuple[str, int], datetime] = {}
    for holder in _holders(run):
        for event in getattr(holder, "events", None) or ():
            if event.ts is not None:
                times.setdefault((relative_path(run, event.path), event.line_no), event.ts)
    return times


def finding_times(run, finding, times: dict | None = None) -> list[datetime]:
    """When a finding happened (4.15.2), sorted: every timestamped event its evidence lines
    name; else its own attempt's last timestamp; else the run's start; else nothing."""
    times = _event_times(run) if times is None else times
    found: set[datetime] = set()
    for line in finding.evidence or ():
        match = _EVIDENCE_RE.match(line) if isinstance(line, str) else None
        if match is None:
            continue
        when = times.get((match["path"], int(match["line"])))
        if when is not None:
            found.add(_aware(when))
    if found:
        return sorted(found)
    holder = _holder_of(run, finding.agent_id)
    if holder is not None and holder.last_ts is not None:
        return [_aware(holder.last_ts)]
    if run.started_at is not None:
        return [_aware(run.started_at)]
    return []


def _holder_of(run, agent_id: str | None):
    """The main thread or attempt `agent_id` names, else None."""
    if agent_id is None:
        return None
    return next((h for h in _holders(run) if h.agent_id == agent_id), None)


def _labels_in(run, title: str) -> list[str]:
    """Every label of the run's attempts and agents that the title holds, in the run's order: the
    names `run` registers before it prints a title (a retry renamed after its first attempt keeps
    the agent's first label in its title)."""
    found: list[str] = []
    for holder in [*run.attempts, *(getattr(run, "agents", None) or ())]:
        label = getattr(holder, "label", None)
        if isinstance(label, str) and label and label in title and label not in found:
            found.append(label)
    return found


def _cwd_of(holder) -> str | None:
    facts = getattr(holder, "facts", None) if holder is not None else None
    cwds = getattr(facts, "cwds", None)
    if isinstance(cwds, list):
        return next((cwd for cwd in cwds if isinstance(cwd, str) and cwd), None)
    return None


def run_issue_facts(run, findings: list) -> list[dict]:
    """The issue facts one run contributes (4.15.7), one per key, sorted by key. `findings` are
    the run's shown findings; an info one forms no issue."""
    times = None
    by_key: dict[tuple[str, str | None], dict] = {}
    for finding in findings:
        if finding.severity not in _RANK:
            continue
        if times is None:
            times = _event_times(run)
        dates = finding_times(run, finding, times)
        key = (finding.detector, signature_of(finding))
        entry = by_key.get(key)
        if entry is None:
            entry = by_key[key] = {
                "detector": key[0], "signature": key[1], "severity": finding.severity,
                "findings": 0, "dates": set(), "example": None, "_example_at": None,
            }
        entry["findings"] += 1
        if _RANK[finding.severity] < _RANK[entry["severity"]]:
            entry["severity"] = finding.severity
        entry["dates"].update(dates)
        at = dates[-1] if dates else None
        if entry["example"] is None or (at is not None and (
                entry["_example_at"] is None or at > entry["_example_at"])):
            parts = finding.title_parts
            entry["_example_at"] = at
            entry["example"] = {
                "at": at.isoformat() if at is not None else None,
                "title": finding.title,
                "template": parts.template if parts is not None else None,
                "path": parts.path if parts is not None else None,
                # where `run` resolves that path from (report._register_names)
                "path_base": (_cwd_of(_holder_of(run, finding.agent_id))
                              if parts is not None else None),
                "labels": _labels_in(run, finding.title or ""),
            }
    facts = []
    for key in sorted(by_key, key=lambda k: (k[0], k[1] or "")):
        entry = by_key[key]
        del entry["_example_at"]
        entry["dates"] = [when.isoformat() for when in sorted(entry["dates"])]
        facts.append(entry)
    return facts


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def build(per_run: Iterable[tuple[str, list[dict]]], now: datetime,
          logs_from: datetime | None) -> dict:
    """Every issue over the runs' facts (4.15.3), sorted: new first, then severity, then runs in
    the last 7 days, then all runs, then the key. `logs_from` is the earliest start among the
    runs read; with none before the last 7 days nothing is called new."""
    now = _aware(now)
    window_start, previous_start = now - WINDOW, now - 2 * WINDOW
    history = logs_from is not None and _aware(logs_from) < window_start
    grouped: dict[tuple[str, str | None], dict] = {}
    for run_id, facts in per_run:
        for fact in facts or ():
            key = (fact["detector"], fact["signature"])
            issue = grouped.setdefault(key, {
                "detector": key[0], "signature": key[1], "severity": fact["severity"],
                "runs": 0, "findings": 0, "runs_7d": 0, "runs_prev": 0,
                "first": None, "last": None, "example": None, "_example_key": None,
            })
            issue["runs"] += 1
            issue["findings"] += fact["findings"]
            if _RANK.get(fact["severity"], 9) < _RANK.get(issue["severity"], 9):
                issue["severity"] = fact["severity"]
            dates = [d for d in (_parse(v) for v in fact.get("dates") or ()) if d is not None]
            if any(d >= window_start for d in dates):
                issue["runs_7d"] += 1
            if any(previous_start <= d < window_start for d in dates):
                issue["runs_prev"] += 1
            if dates:
                seen = [d for d in (issue["first"], issue["last"]) if d is not None] + dates
                issue["first"], issue["last"] = min(seen), max(seen)
            example = fact.get("example") or {}
            at = _parse(example.get("at"))
            # latest first; an undated example only when nothing dated has been seen; ties go to
            # the smaller run id
            candidate = (at is not None, at or datetime.min.replace(tzinfo=timezone.utc),
                         _Reversed(run_id))
            if issue["_example_key"] is None or candidate > issue["_example_key"]:
                issue["_example_key"] = candidate
                issue["example"] = {**example, "run_id": run_id, "at": at}
    issues = []
    for issue in grouped.values():
        del issue["_example_key"]
        issue["new"] = history and issue["first"] is not None and issue["first"] >= window_start
        issues.append(issue)
    issues.sort(key=lambda i: (not i["new"], _RANK.get(i["severity"], 9), -i["runs_7d"],
                               -i["runs"], i["detector"], i["signature"] or ""))
    return {
        "issues": issues,
        "logs_from": _aware(logs_from) if logs_from is not None else None,
        "history_before_window": history,
    }


class _Reversed:
    """Orders a string backwards, so the larger of two keys holds the smaller run id."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: "_Reversed") -> bool:
        return self.value > other.value

    def __gt__(self, other: "_Reversed") -> bool:
        return self.value < other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Reversed) and self.value == other.value


# --- rendering ---------------------------------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _date(value: datetime | None) -> str:
    return value.astimezone(timezone.utc).date().isoformat() if value is not None else "unknown"


def _example_title(example: dict, redactor) -> str:
    """The example's title as `run` prints a finding title (report._finding_title), after the
    names `run` registers first: the labels the title holds and the path it names."""
    for label in example.get("labels") or ():
        if isinstance(label, str) and label:
            redactor.names.agent(label)
    parts = None
    if isinstance(example.get("template"), str) and isinstance(example.get("path"), str):
        base = example.get("path_base")
        redactor.names.path(example["path"], base if isinstance(base, str) else None)
        parts = TitleParts(template=example["template"], path=example["path"])
    shim = SimpleNamespace(title=example.get("title") or "", title_parts=parts)
    return report._finding_title(shim, redactor)


def _example_line(issue: dict, redactor, now: datetime) -> str:
    example = issue["example"]
    age = f"  {report._age_string(example['at'], now, short=True)}" if example["at"] else ""
    return f"    e.g. {example['run_id']}{age}  {_example_title(example, redactor)}"


def scan_lines(view: dict, redactor, now: datetime) -> list[str]:
    """The group at the top of the default scan view (4.15.4); [] when there is no issue."""
    issues = view["issues"]
    if not issues:
        return []
    redactor.fresh_names(detailed=True)  # titles as `run` prints them at this level (5.1)
    total = len(issues)
    if not view["history_before_window"]:
        return [f"ISSUES  {total}; none called new, since the logs start "
                f"{_date(view['logs_from'])}, under 7 days ago: {_SCAN_POINTER}"]
    new = [issue for issue in issues if issue["new"]]
    if not new:
        return [f"ISSUES  {total}, none first seen in the last 7 days: {_SCAN_POINTER}"]
    shown = new[:SCAN_SHOWN]
    showing = f"; showing {len(shown)}" if len(shown) < len(new) else ""
    lines = [f"NEW ISSUES ({len(new)} of {_plural(total, 'issue')} first seen in the last 7 days"
             f"{showing}; all: {_SCAN_POINTER})"]
    for issue in shown:
        lines.append(
            f"  {issue_name(issue['detector'], issue['signature'])}  {issue['severity']}  "
            f"first {_date(issue['first'])}, {_plural(issue['runs_7d'], 'run')} in the last 7 "
            "days, none before"
        )
        lines.append(_example_line(issue, redactor, now))
    return lines


def render_text(view: dict, total_runs: int, redactor, now: datetime, limit: int) -> str:
    """`scan --issues` (4.15.5)."""
    redactor.fresh_names(detailed=True)  # titles as `run` prints them at this level (5.1)
    issues = view["issues"]
    if not issues:
        return (f"ISSUES (0 across {_plural(total_runs, 'run')})\n"
                "  no finding of minor severity or worse\n")
    logs = f", logs from {_date(view['logs_from'])}" if view["logs_from"] is not None else ""
    if view["history_before_window"]:
        new_count = sum(1 for issue in issues if issue["new"])
        newness = f"{new_count} new, first seen in the last 7 days"
    else:
        newness = "none called new: the logs start under 7 days ago"
    shown = issues[:max(limit, 0)]
    cut = f"; showing {len(shown)}, use --limit N for more" if len(shown) < len(issues) else ""
    lines = [f"ISSUES ({len(issues)} across {_plural(total_runs, 'run')}{logs}; {newness}{cut})"]
    for issue in shown:
        mark = "NEW  " if issue["new"] else ""
        lines.append(
            f"  {mark}{issue_name(issue['detector'], issue['signature'])}  {issue['severity']}  "
            f"first {_date(issue['first'])}, last {_date(issue['last'])}, "
            f"{_plural(issue['runs'], 'run')}, {_plural(issue['findings'], 'finding')}"
        )
        lines.append(f"    last 7 days: {_plural(issue['runs_7d'], 'run')}; the 7 days before: "
                     f"{issue['runs_prev']}")
        lines.append(_example_line(issue, redactor, now))
    lines.append("  open an example: agent-postmortem run <run id>")
    return "\n".join(lines) + "\n"


def json_entries(issues: list[dict], redactor) -> list[dict]:
    """4.15.6 entries, in the order given."""
    redactor.fresh_names(detailed=True)  # titles as `run --json` prints them at this level

    def iso(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    return [
        {
            "detector": issue["detector"], "signature": issue["signature"],
            "severity": issue["severity"], "new": issue["new"],
            "first_seen": iso(issue["first"]), "last_seen": iso(issue["last"]),
            "runs": issue["runs"], "findings": issue["findings"],
            "runs_last_7_days": issue["runs_7d"], "runs_previous_7_days": issue["runs_prev"],
            "example": {"run_id": issue["example"]["run_id"], "at": iso(issue["example"]["at"]),
                        "title": _example_title(issue["example"], redactor)},
        }
        for issue in issues
    ]


def json_document(view: dict, redactor) -> dict:
    return {
        "schema": report.SCHEMA_VERSION,
        "disclosure": redactor.level,
        "document": "issues",
        "logs_from": _date(view["logs_from"]) if view["logs_from"] is not None else None,
        "history_before_window": view["history_before_window"],
        "issues": json_entries(view["issues"], redactor),
    }
