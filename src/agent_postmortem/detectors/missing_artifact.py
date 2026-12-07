"""Detects an attempt told to write a file that never showed up.

DESIGN.md 4.3, 4.13.4: info severity (D2), fires when an attempt's first user
event names an absolute path it must write (a write/save/append/create/persist
verb followed within 80 chars by a path ending .md/.json/.txt/.jsonl) and the
path is not present at scan time. This is the only detector that touches
anything outside the run directory, with claim_contradiction: filesystem
metadata checks on the named path, its host root and folder-pattern matches. The
check is `observed_later`: the file may have existed when the run ended and
been moved or removed since, and the finding's title says so. The `verified`
metric records whether the path is under the home directory or /tmp.
rule_id: R-ASSERT-ARTIFACT.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

from .. import severity as severity_rules
from ..models import Attempt, Event, Finding, Run, TitleParts
from .base import KINDS_BOTH, Detector, evidence_line, make_finding_id

ID = "missing_artifact"
SEVERITY = "info"  # the highest (only) row of docs/DESIGN.md 4.3
RULE_ID = "R-ASSERT-ARTIFACT"
_MAX_GAP = 80

# A write/save/append/create/persist verb, then up to _MAX_GAP arbitrary
# characters, then an absolute path ending in one of the artifact
# extensions. (v0.4, 4.14.2) The path must start a token: a slash inside a
# relative path (`data/v2/x.json`), after a placeholder (`<vault>/x.md`,
# `${OUT}/x.md`, `{out}/x.md`, `$(pwd)/x.md`) or after `~` is not an
# absolute path the prompt names. A quote or closing bracket can also end
# a relative prefix; an opening quote is consumed outside the path capture.
# On the reference
# corpus those were the false matches of this rule. The path itself is not
# length-limited, only its start. The trailing (?!...) boundary keeps a
# longer filename that merely contains one of the extensions
# (report.md.backup) from being truncated into a shorter path that does not
# actually exist as its own file (report.md); (v0.4) a period that ends the
# sentence right after the path ("... to /tmp/x/report.md.") does not count
# as that longer name.
_ARTIFACT_PATH_RE = re.compile(
    r"""\b(?:write|save|append|create|persist)\b.{0,80}?(?<![\w.~<>/}){$\]`"'-])[`"']?"""
    r"""(/[^\s,;:"'()]+\.(?:md|json|txt|jsonl))(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])""",
    re.IGNORECASE | re.DOTALL,
)

# A negation immediately before the verb ("Do not write ..."). Checked in a
# short fixed window before the verb rather than a variable-length regex
# lookbehind, which Python's re module does not support.
_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|does\s+not|don't|never|must\s+not|should\s+not|won't|cannot|can't)\s*$",
    re.IGNORECASE,
)
_NEGATION_WINDOW = 20

# /tmp is kept literally (it is the conventional POSIX temp root real
# prompts name, and what DESIGN.md's own fixtures use) and supplemented with
# tempfile.gettempdir(), since on some machines and on any non-POSIX system
# the OS temp root is elsewhere. gettempdir() is resolved lazily, inside
# _allowed_roots() below, not here at import time: some sandboxes have no
# discoverable temp directory at all, and gettempdir() raises in that case
# (docs/DESIGN.md 4.3). Since detectors/__init__.py imports every detector
# module eagerly, a module-level call here would crash importing
# agent_postmortem itself -- including `agent-postmortem demo`, which needs
# no filesystem access at all.
_STATIC_ALLOWED_ROOTS = (Path.home(), Path("/tmp"))


def _allowed_roots() -> tuple[Path, ...]:
    """Path.home() and /tmp, plus tempfile.gettempdir() when it can be
    resolved. A gettempdir() failure is tolerated as simply 'no extra temp
    root' rather than propagated -- it is not evidence that a path is
    untrusted, only that this one extra check could not run."""
    try:
        extra = Path(tempfile.gettempdir())
    except OSError:
        return _STATIC_ALLOWED_ROOTS
    return _STATIC_ALLOWED_ROOTS + (extra,)

def _first_user_event(attempt: Attempt) -> Event | None:
    for event in attempt.events:
        if event.kind == "user":
            return event
    return None


def _is_under_allowed_root(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in _allowed_roots():
        try:
            resolved.relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            continue
    return False


_ABSENT_TEMPLATE = (
    "{path} is absent now; the tool cannot tell whether it existed when the run ended"
)
_GONE_TEMPLATE = (
    "{path} is in a working directory that no longer exists (a worktree removed after the "
    "run?); the tool cannot check it"
)
_UNCHECKED_TEMPLATE = (
    "{path} could not be checked now; the tool cannot tell whether it existed "
    "when the run ended"
)


def _title_parts(path: str, state: str, gone: bool = False) -> TitleParts:
    """D2 (docs/DESIGN.md 4.13.4): a check made now says nothing about the end of the run. The
    title is a fixed template and the path (F fix 7, W7-2): a renderer formats it once and never
    scans the result. A path in a working directory that is gone now says so (0.4)."""
    if gone:
        return TitleParts(_GONE_TEMPLATE, path)
    template = _ABSENT_TEMPLATE if state == "absent_now" else _UNCHECKED_TEMPLATE
    return TitleParts(template, path)


def _title(path: str, state: str) -> str:
    """The title with the real path (what `raw` prints)."""
    return _title_parts(path, state).raw()


_TEMPLATE_RE = re.compile(r"[<>*{}$]")
# `reply-N.json for N 1 to 4` names no one file. A capital placeholder as a
# whole word of the file name; `README.md`, `Xray-N1.json` and `run-X7.log` are names.
_PLACEHOLDER_RE = re.compile(r"(?<![A-Za-z0-9])(?:N{1,3}|X{1,3}|K|ID)(?![A-Za-z0-9])")
_FOLDER_PLACEHOLDER_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{1,3}(?![A-Za-z0-9])")


def _omitted_template(path: str) -> bool:
    return _TEMPLATE_RE.search(path) is not None \
        or _PLACEHOLDER_RE.search(path.rsplit("/", 1)[-1]) is not None


def is_placeholder(path: str) -> bool:
    """A template, filename placeholder, or short capital word in any folder segment."""
    return _omitted_template(path) or any(
        _FOLDER_PLACEHOLDER_RE.search(part) for part in path.split("/")[:-1]
    )


def _folder_pattern_state(target: Path) -> str:
    """Expand only placeholder folder segments, retaining errors that glob hides.

    A branch that cannot be listed or checked leaves the result unknown unless another branch
    supplies a file. Traversal has the fixed depth of the named path, with no recursive glob.
    """
    unknown = False
    try:
        # Honor the filesystem's own name lookup before case-sensitive wildcard expansion.
        # A known regular file also needs no directory listing to satisfy the obligation.
        if stat.S_ISREG(target.stat().st_mode):
            return "present_now"
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        unknown = True
    candidates = [Path(target.anchor)]
    for part in target.parts[1:-1]:
        if not _FOLDER_PLACEHOLDER_RE.search(part):
            candidates = [parent / part for parent in candidates]
            continue
        # Only placeholder words become wildcards. Brackets and every other literal character
        # keep their path meaning, and a wildcard does not include hidden folders by default.
        pattern = re.compile(".*".join(
            re.escape(piece) for piece in _FOLDER_PLACEHOLDER_RE.split(part)
        ), re.DOTALL)
        expanded: list[Path] = []
        for parent in candidates:
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        if entry.name.startswith(".") and not part.startswith("."):
                            continue
                        if pattern.fullmatch(entry.name):
                            expanded.append(parent / entry.name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError):
                unknown = True
        candidates = expanded
    for parent in candidates:
        try:
            if stat.S_ISREG((parent / target.name).stat().st_mode):
                return "present_now"
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            unknown = True
    return "unknown" if unknown else "absent_now"


def artifact_absence(path: str, cwd: str | None = None) -> str | None:
    """Check a prompt output on this host; None means it names no checkable host file.

    Folder placeholders remain obligations unless an existing file matches their glob. The
    original pattern is retained by callers when no file matches, including cached outputs.
    Journal report_path checks have their own semantics and do not use this helper.
    """
    if _omitted_template(path):
        return None
    target = Path(path)
    if not target.is_absolute():
        try:
            target = (Path(cwd) / target if cwd is not None else target).absolute()
        except OSError:
            return "unknown"
    if target.is_absolute():
        # A container's root or a truncated root-level filename is not a host obligation.
        if len(target.parts) < 3:
            return None
        try:
            if not Path(target.anchor, target.parts[1]).is_dir():
                return None
        except OSError:
            return "unknown"
    folders = target.parts[:-1]
    if any(_FOLDER_PLACEHOLDER_RE.search(part) for part in folders):
        state = _folder_pattern_state(target)
        if state != "absent_now":
            return state
        state = severity_rules.absence(str(target))
        # The literal pattern can itself be a directory. Only a file satisfies the output;
        # an inaccessible target still retains absence()'s uncheckable state.
        return "absent_now" if state == "present_now" else state
    return severity_rules.absence(str(target))


def artifact_paths(text: str) -> list[str]:
    """The absolute artifact paths a prompt tells its agent to write, in order, negated ones left
    out: the one rule this detector and live mode's R4 (docs/DESIGN.md 4.14.2) share."""
    paths: list[str] = []
    for match in _ARTIFACT_PATH_RE.finditer(text):
        preceding = text[max(0, match.start() - _NEGATION_WINDOW):match.start()]
        if _NEGATION_RE.search(preceding):
            continue
        if _omitted_template(match.group(1)):
            continue  # a template (<case>, {id}, *, $VAR, reply-N.json) names no one file
        paths.append(match.group(1))
    return paths


class MissingArtifact:
    id = ID
    severity_default = SEVERITY
    kinds = KINDS_BOTH

    def run(self, run: Run) -> list[Finding]:
        findings: list[Finding] = []
        for attempt in run.attempts:
            event = _first_user_event(attempt)
            if event is None:
                continue
            for path_str in artifact_paths(event.text):
                state = artifact_absence(path_str)
                if state is None or state == "present_now":
                    continue
                verified = _is_under_allowed_root(Path(path_str))
                severity = severity_rules.resolve(
                    run, ID, obligation="prompt_path", absence=state,
                )
                evidence = [evidence_line(run, event)]
                gone = state == "absent_now" and severity_rules.working_dir_gone(
                    path_str, attempt.facts.cwds if attempt.facts is not None else (),
                )
                parts = _title_parts(path_str, state, gone)
                findings.append(
                    Finding(
                        detector=ID,
                        severity=severity,
                        title=parts.raw(),
                        title_parts=parts,
                        run_id=run.run_id,
                        agent_id=attempt.agent_id,
                        evidence=evidence,
                        metrics={"paths": [path_str], "verified": verified,
                                 **({"working_dir_gone": True} if gone else {})},
                        rule_id=RULE_ID,
                        finding_id=make_finding_id(run.run_id, ID, attempt.agent_id, evidence[0]),
                    )
                )
        return findings


DETECTOR: Detector = MissingArtifact()
