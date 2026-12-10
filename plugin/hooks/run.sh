#!/usr/bin/env bash
# agent-postmortem plugin hook entry point (docs/DESIGN.md 7.2).
#
# Invoked by plugin/hooks/hooks.json as:
#   "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" <event>
#
# Resolves a compatible `agent-postmortem` CLI in this order:
#   1. $DATA_DIR/bin/agent-postmortem, if executable ($DATA_DIR: see below).
#   2. `agent-postmortem` on PATH, only if `agent-postmortem hook
#      capabilities` prints a single, well-formed {"protocol": 1, ...}
#      object within 2 seconds.
#   3. Otherwise, print a "CLI not found" systemMessage at most once a day
#      and exit 0.
# The original stdin (the hook JSON payload) reaches whichever CLI is
# resolved untouched -- byte for byte, trailing newline included -- since
# it is never captured into a shell variable along the way (docs/
# DESIGN.md 7.2's D10). The hook never fails a turn: a non-zero exit or
# malformed (non-JSON-object) output from the CLI is swallowed into a
# silent exit 0, and every code path below ends with `exit 0`.
#
# set -u catches a typo'd variable; set -e is deliberately NOT used, since
# most of the control flow here depends on commands (command -v, the CLI
# itself, uv) that are *expected* to fail along some paths.
set -u

EVENT="${1:-}"

# docs/DESIGN.md 4.14.5: tells the CLI that this plugin's hooks.json starts the idle watcher. An
# older plugin's run.sh sets nothing, so a newer CLI behind it keeps the Stop deadline request.
export AGENT_POSTMORTEM_WATCHER_HOOK=1

# docs/DESIGN.md 4.14.5 (0.4): post-tool and prompt-submit run at every tool call and prompt
# under a 5 s hooks.json timeout, so the PATH probe (step 2 below) and the call share 4 s: 1 s
# for the probe, 3 s for the call. Every other event keeps 2 s for the probe.
case "$EVENT" in
    post-tool|prompt-submit|pre-bash) PROBE_DEADLINE=1; PROBE_TRIES="1" ;;
    *) PROBE_DEADLINE=2; PROBE_TRIES="1 2" ;;
esac

# docs/DESIGN.md 7.2's D6: nothing below may reach Claude Code's own
# stderr unless a person opted in. Most individual writes already carry
# their own `2>/dev/null`, but a redirection target itself failing to open
# (an unwritable/missing directory) prints to whatever stderr already is
# *before* a same-command `2>/dev/null` can apply -- this blanket
# redirection, applied before any file is ever written, is what actually
# makes that silent.
# docs/DESIGN.md 4.14.5: stop-watch's stderr is the message Claude Code wakes the session with, so
# the real one is kept on fd 3 for that event alone.
if [ "$EVENT" = "stop-watch" ]; then
    exec 3>&2
fi
if [ -z "${AGENT_POSTMORTEM_DEBUG:-}" ]; then
    exec 2>/dev/null
fi

# The CLI install sources (docs/DESIGN.md 7.3): PyPI at the plugin version first, then the
# public repository at the tag v<plugin version> if that install fails.
PYPI_PACKAGE="agent-postmortem"
GIT_SOURCE="git+https://github.com/zeyusuntt/agent-postmortem"

# docs/DESIGN.md 7.2's D9: one data directory, derived once, used for
# resolution step (1), the install, the daily-gate markers, and the
# install log -- $CLAUDE_PLUGIN_DATA when set, else the XDG state
# directory. Never /tmp: a fallback there would be shared by every
# unrelated tool on the machine and would not survive a reboot on most
# distros, silently re-arming the "run the install/print the hint" gates
# far more often than once a day.
if [ -n "${CLAUDE_PLUGIN_DATA:-}" ]; then
    DATA_DIR="$CLAUDE_PLUGIN_DATA"
else
    DATA_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/agent-postmortem/plugin"
fi

# Scratch files (docs/DESIGN.md 7.2): every program a per-call hook starts costs milliseconds, so
# while $DATA_DIR exists and is writable the scratch files are named there, in this shell, with no
# mktemp: "$DATA_DIR/.run.$$.<tag><n>". The counter lives in the shell that calls _scratch, which
# sets REPLY (a name handed out inside $( ) would repeat). Parallel hooks and other sessions share
# the dir, and a killed call can leave a file whose pid is later reused: a name is taken only by
# creating it exclusively (noclobber), so a file that already exists is never reused, read or
# removed here; the next counter value is tried instead (at most 20 times, then mktemp). Only the
# files this shell created are ever removed (_SCRATCH_FILES), never a pattern.
_SCRATCH_TAG=""
_SCRATCH_N=0
_SCRATCH_FILES=()

# A subshell that removes its own scratch files ($( ) callers, the detached session-start work)
# starts its own list and tag: $$ is still the main shell's pid there, the inherited list names the
# main shell's files, and the detached subshell outlives the main shell, whose pid (and so its
# names) a later call can then take.
_scratch_subshell() {
    _SCRATCH_TAG="$1"
    _SCRATCH_FILES=()
}

_list_scratch() {
    _SCRATCH_FILES[${#_SCRATCH_FILES[@]}]="$1"
}

# REPLY = a new scratch file, listed for removal at the end unless $1 is "unlisted" (the caller
# lists it once nothing else still uses it).
_scratch() {
    REPLY=""
    if [ -d "$DATA_DIR" ] && [ -w "$DATA_DIR" ]; then
        scratch_tries=0
        set -C
        while [ "$scratch_tries" -lt 20 ]; do
            scratch_tries=$((scratch_tries + 1))
            _SCRATCH_N=$((_SCRATCH_N + 1))
            if true 2>/dev/null >"$DATA_DIR/.run.$$.$_SCRATCH_TAG$_SCRATCH_N"; then
                REPLY="$DATA_DIR/.run.$$.$_SCRATCH_TAG$_SCRATCH_N"
                break
            fi
        done
        set +C
    fi
    if [ -z "$REPLY" ]; then
        REPLY="$(mktemp 2>/dev/null)" || REPLY="${DATA_DIR}/.run.$$.$RANDOM"
    fi
    [ "${1:-}" = unlisted ] || _list_scratch "$REPLY"
}

# One rm for every scratch file this shell handed out.
_remove_scratch() {
    if [ "${#_SCRATCH_FILES[@]}" -gt 0 ]; then
        rm -f "${_SCRATCH_FILES[@]}" 2>/dev/null
        _SCRATCH_FILES=()
    fi
}

# REPLY = the content of file $1 with trailing newlines stripped, as $(cat "$1") gives it, using
# only builtins. Empty when the file is missing. For files of a few bytes (a pid, an exit status):
# bash 3.2's read takes a system call per byte, and the strip below grows with the square of the
# size in a UTF-8 locale (32 KB: 0.6 s), so a CLI's output is read with _read_output instead.
_read_file() {
    REPLY=""
    IFS= read -r -d '' REPLY 2>/dev/null <"$1"
    while [ "${REPLY%$'\n'}" != "$REPLY" ]; do
        REPLY="${REPLY%$'\n'}"
    done
}

# REPLY = a CLI's output in file $1, as $(cat "$1") gives it. An empty file (a call with nothing
# new, the common case) is not read at all, so it starts no program; any other output, of any size,
# costs one cat.
_read_output() {
    REPLY=""
    if [ -s "$1" ]; then
        REPLY="$(cat "$1" 2>/dev/null)"
    fi
}

# docs/DESIGN.md 7.2's D6: mkdir -p DATA_DIR, gating every later write on
# its own success -- an unwritable/missing DATA_DIR means no marker, no
# log, no install, and no hint: run.sh prints nothing and exits 0.
_ensure_data_dir() {
    mkdir -p "$DATA_DIR" 2>/dev/null
}

# --- deadlines: kill the whole process group, not just one pid -------------
#
# docs/DESIGN.md 7.2's D3/D4: every real subprocess (the capabilities
# probe, the real hook call, the one-time install) runs under an internal
# deadline here, shorter than the outer hook timeout Claude Code itself
# enforces, so a hang inside agent-postmortem (or uv) ends in *this*
# script's own silent exit 0 instead of a hook-timeout error surfaced to
# the person. A deadline kill targets the command's whole process group
# (`setsid` when available makes the launched command its own session/
# group leader outright; otherwise a `set -m` subshell does the same for
# its own backgrounded job), plus a `pkill -P` sweep of direct children by
# parent pid as a second net -- killing only the one pid this script
# itself launched leaves any descendant (for example a CLI that shells
# out and backgrounds a slow subprocess of its own) running as an orphan
# after run.sh has already exited.

_run_with_deadline() {
    deadline_seconds="$1"
    shift
    # Bash job control (`set -m`, needed below on a platform with no
    # setsid) silently redirects a *backgrounded* command's stdin to
    # /dev/null on its own -- not something a plain '&' does outside job
    # control, but very much something this function's own use of it
    # would do by accident. Save whatever fd 0 currently is (the real hook
    # payload for the main call; /dev/null, explicitly, for the probe and
    # the install) on fd 8 so it can be reattached explicitly below,
    # regardless of that job-control side effect (docs/DESIGN.md 7.2's
    # D10: exact bytes, unmodified, must still reach the launched command).
    exec 8<&0
    _scratch unlisted
    pid_file="$REPLY"
    _scratch unlisted
    status_file="$REPLY"

    # This whole wrapper runs as one background job so the deadline
    # watcher below and the main script can each proceed independently of
    # it; within it, the real command is itself backgrounded (via setsid
    # or set -m) so it gets a process group of its own, distinct from the
    # wrapper's.
    (
        if command -v setsid >/dev/null 2>&1; then
            setsid "$@" 0<&8 &
        else
            set -m
            "$@" 0<&8 &
        fi
        child_pid=$!
        printf '%s' "$child_pid" >"$pid_file" 2>/dev/null
        wait "$child_pid" 2>/dev/null
        printf '%s' "$?" >"$status_file" 2>/dev/null
    ) &
    wrapper_pid=$!
    exec 8<&-

    # The watcher's own stdout/stderr/stdin are explicitly severed from
    # whatever run.sh's are: left connected to run.sh's real stdout (the
    # hook's output pipe) or stdin (the hook payload), an orphaned sleep,
    # or a `wait` that never returns, would hold that pipe open and the
    # process reading it (Claude Code, or a test's subprocess.run) would
    # block long after run.sh itself has exited.
    (
        sleep "$deadline_seconds"
        _read_file "$pid_file"
        child_pid="$REPLY"
        if [ -n "$child_pid" ]; then
            pgid="$(ps -o pgid= -p "$child_pid" 2>/dev/null | tr -d '[:space:]')"
            if [ -n "$pgid" ]; then
                kill -9 -- "-$pgid" 2>/dev/null
            fi
            pkill -9 -P "$child_pid" 2>/dev/null
            kill -9 "$child_pid" 2>/dev/null
        fi
        kill -9 "$wrapper_pid" 2>/dev/null
    ) </dev/null >/dev/null 2>&1 &
    watcher_pid=$!

    wait "$wrapper_pid" 2>/dev/null
    _read_file "$status_file"
    status="$REPLY"

    # Cleanup, from a trap-like sequence run unconditionally here (not an
    # actual `trap`, since this function can be called more than once per
    # script invocation and each call's cleanup is local to it): stop the
    # watcher's own sleep so it never outlives this function. The scratch files are removed
    # once, by the caller (_remove_scratch, or the EXIT trap in the main shell).
    kill "$watcher_pid" 2>/dev/null
    wait "$watcher_pid" 2>/dev/null
    # Listed for removal only now: a signal that ends this script while the command runs must not
    # take the pid file from the watcher, which would then kill nothing at the deadline (D4), or the
    # status file from the wrapper. Such a call leaves the two files behind instead, never to be read
    # again (names are taken exclusively), for the sweep at session start.
    _list_scratch "$pid_file"
    _list_scratch "$status_file"

    if [ -z "$status" ]; then
        status=137  # killed before it recorded its own real exit status
    fi
    return "$status"
}

_is_executable_file() {
    [ -n "${1:-}" ] && [ -f "$1" ] && [ -x "$1" ]
}

# --- JSON validation: python3 when available, a strict regex otherwise -----
#
# docs/DESIGN.md 7.2's D2: the CLI always emits either nothing or a single
# json.dumps(...) object, never a bare array/string/number and never more
# than one value; this rejects a stack trace, garbage, or two concatenated
# objects without requiring python3 (jq is not assumed to exist either).

# Presence on PATH is not enough: macOS ships a /usr/bin/python3 stub that
# refuses to run at all (exit 69) until the Xcode license is accepted, and
# a restricted PATH (this script's own tests; some CI images) can resolve
# exactly that stub with nothing real behind it. Actually try running it,
# once per script invocation (cached; both the probe and the main call
# ask this).
_python3_usable=""
_have_python3() {
    if [ -z "$_python3_usable" ]; then
        if command -v python3 >/dev/null 2>&1 && printf '' | python3 -c 'import json, sys' >/dev/null 2>&1; then
            _python3_usable=yes
        else
            _python3_usable=no
        fi
    fi
    [ "$_python3_usable" = yes ]
}

# True (exit 0) iff $1 is exactly one JSON object -- no trailing data, no
# second object concatenated after it.
_looks_like_json_object() {
    if _have_python3; then
        printf '%s' "$1" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
sys.exit(0 if isinstance(data, dict) else 1)
' 2>/dev/null
        py_status=$?
        case "$py_status" in
            0) return 0 ;;
            1) return 1 ;;
        esac
        # python3 itself misbehaved (crashed, wrong exit code) rather than
        # validly answering yes/no -- fall through to the regex path
        # rather than trusting a meaningless status.
    fi
    _looks_like_json_object_regex "$1"
}

_looks_like_json_object_regex() {
    trimmed="$(printf '%s' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    case "$trimmed" in
        \{*\}) ;;
        *) return 1 ;;
    esac
    # A crude but effective concatenated-object guard: a single well-formed
    # object never has a '}' followed later by a '{' (nesting only ever
    # opens *before* it closes going outside-in); "{}{}" or "{}garbage{"
    # both get caught here even though the plain \{*\} glob alone would
    # accept them.
    case "$trimmed" in
        *"}"*"{"*) return 1 ;;
    esac
    return 0
}

# True (exit 0) iff $1 is exactly one JSON object whose top-level
# "protocol" field is the integer 1 (not 1.5, not "1", not true).
_looks_like_capabilities_v1() {
    if _have_python3; then
        printf '%s' "$1" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
protocol = data.get("protocol") if isinstance(data, dict) else None
ok = isinstance(data, dict) and type(protocol) is int and protocol == 1
sys.exit(0 if ok else 1)
' 2>/dev/null
        py_status=$?
        case "$py_status" in
            0) return 0 ;;
            1) return 1 ;;
        esac
        # As in _looks_like_json_object: an unexpected exit status means
        # python3 itself misbehaved, not that it validly said no.
    fi
    _looks_like_json_object_regex "$1" || return 1
    printf '%s' "$1" | grep -Eq '"protocol"[[:space:]]*:[[:space:]]*1([^0-9.]|$)'
}

# True (exit 0) iff `agent-postmortem hook capabilities` is on PATH and
# prints a well-formed {"protocol": 1, ...} within 2 seconds. Reads from
# /dev/null (docs/DESIGN.md 7.2's D10: a capability probe must never
# consume the real hook payload run.sh still needs to pass through).
_probe_path_cli() {
    command -v agent-postmortem >/dev/null 2>&1 || return 1
    # macOS can hold the first run of a new file for seconds (1 of 150 on a real machine, up to
    # 3 s), which is just when a CLI was installed. A probe that ran out of time gets one more try;
    # one that answered wrongly does not. The file is no longer new by then. Not on a per-call
    # event: each tool call would pay for a CLI that hangs, and the next call catches up anyway.
    _scratch_subshell p # runs inside $( )
    for probe_attempt in $PROBE_TRIES; do
        _scratch
        out_file="$REPLY"
        _run_with_deadline "$PROBE_DEADLINE" agent-postmortem hook capabilities >"$out_file" 2>/dev/null </dev/null
        probe_status=$?
        _read_output "$out_file"
        probe_output="$REPLY"
        _remove_scratch
        _looks_like_capabilities_v1 "$probe_output" && return 0
        [ "$probe_status" -eq 137 ] || return 1
    done
    return 1
}

# Prints the resolved CLI (a path or "agent-postmortem") on stdout and
# returns 0, or prints nothing and returns 1 when no compatible CLI
# resolves.
_resolve_cli() {
    if _is_executable_file "$DATA_DIR/bin/agent-postmortem"; then
        printf '%s' "$DATA_DIR/bin/agent-postmortem"
        return 0
    fi
    if _probe_path_cli; then
        printf '%s' "agent-postmortem"
        return 0
    fi
    return 1
}

# True iff $1 is a file that was modified in the last 24 hours (`find
# -mtime -1` is the portable BSD/GNU way to ask that; it avoids a `stat`
# whose flags differ between macOS and Linux).
_modified_within_a_day() {
    [ -f "$1" ] && [ -n "$(find "$1" -mtime -1 -print -quit 2>/dev/null)" ]
}

# True (exit 0) iff this call created file $1 itself: noclobber, so of any number of callers at
# most one succeeds, whatever any lock does. `true`, not `:`: a failed redirection on a special
# builtin ends the shell in POSIX mode (POSIXLY_CORRECT), and this one fails whenever $1 exists.
_create_exclusively() {
    set -C
    true 2>/dev/null >"$1"
    created=$?
    set +C
    return "$created"
}

# docs/DESIGN.md 7.2's D5: true iff this call claims today's turn (the machine's local calendar
# day, so a notice comes back after local midnight, usually off hours) for the notice whose marker
# prefix is $1. The claim is the creation of "$1.<local date>", exclusive (noclobber), so of the
# callers that read the same date at most one wins, with no age check that could fail open (0.6.3
# CI once showed the missing-CLI notice to 2 of 8 concurrent calls) and no lock that a killed call
# could leave behind. A caller that finds a marker for its date or a later one stays silent, so a
# clock set back or a session in another time zone does not reopen a day; a later marker counts
# only up to the latest date anywhere on Earth now (UTC+14), since one beyond that comes from a
# clock that ran ahead. A date that cannot be read shows nothing. The winner removes, with one rm,
# markers beyond that limit, the undated marker of 0.6.2 and earlier, and earlier days' markers
# only once no time zone is on that day any more (before the date at UTC-12): a call elsewhere may
# still be about to claim that day, and removing its marker would let it show the notice twice.
_claim_daily() {
    today="$(date +%Y-%m-%d 2>/dev/null)"
    case "$today" in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
        *) return 1 ;;
    esac
    now="${today//-/}"
    latest=""
    stale=()
    older=()
    for old in "$1" "$1".*; do
        [ -e "$old" ] || continue
        suffix="${old#"$1"}"
        case "$suffix" in
            "") stale[${#stale[@]}]="$old" ;;
            .[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9])
                day="${suffix#.}"
                day="${day//-/}"
                [ "$day" -ne "$now" ] || return 1
                if [ "$day" -lt "$now" ]; then
                    older[${#older[@]}]="$old"
                    continue
                fi
                if [ "$day" -gt "$now" ]; then
                    if [ -z "$latest" ]; then
                        # POSIX zone strings need no zoneinfo: XXX-14 is UTC+14
                        latest="$(TZ=XXX-14 date +%Y%m%d 2>/dev/null)"
                        case "$latest" in
                            [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;;
                            *) return 1 ;;
                        esac
                    fi
                    [ "$day" -gt "$latest" ] || return 1
                fi
                stale[${#stale[@]}]="$old"
                ;;
        esac
    done
    _create_exclusively "$1.$today" || return 1
    if [ "${#older[@]}" -gt 0 ]; then
        # XXX+12 is UTC-12, the earliest date anywhere now
        earliest="$(TZ=XXX+12 date +%Y%m%d 2>/dev/null)"
        case "$earliest" in
            [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9])
                for old in "${older[@]}"; do
                    day="${old##*.}"
                    day="${day//-/}"
                    if [ "$day" -lt "$earliest" ]; then
                        stale[${#stale[@]}]="$old"
                    fi
                done
                ;;
        esac
    fi
    if [ "${#stale[@]}" -gt 0 ]; then
        rm -f "${stale[@]}" 2>/dev/null
    fi
    return 0
}

# docs/DESIGN.md 7.2's D5: an atomic, non-blocking lock via `mkdir` (which
# either creates the directory or fails, atomically, even across
# processes sharing a filesystem) so two hooks racing the same 24 h
# install or upgrade gate can never both see it as due and both act on it. A
# process that loses the race simply skips acting this one time -- there
# is always a later hook invocation to try again, and blocking/retrying
# here would risk this hook itself hanging. The held locks are an array: a data dir with a space in
# its path (a home folder with one) must not split a lock's name.
_LOCKS_HELD=()

_try_lock() {
    if mkdir "$1" 2>/dev/null; then
        _LOCKS_HELD[${#_LOCKS_HELD[@]}]="$1"
        return 0
    fi
    return 1
}

# The scratch files go first: a released install lock then means this shell is done with them.
_release_locks() {
    _remove_scratch
    if [ "${#_LOCKS_HELD[@]}" -gt 0 ]; then
        for lock_dir in "${_LOCKS_HELD[@]}"; do
            rmdir "$lock_dir" 2>/dev/null
        done
    fi
    _LOCKS_HELD=()
}
trap _release_locks EXIT

# docs/DESIGN.md 7.3/7.4: at most once a day, tell the user how to install
# the CLI, via a marker file under $DATA_DIR. Silent (no hint, no marker
# write attempted) when $DATA_DIR itself cannot be created -- docs/
# DESIGN.md 7.2's D6.
_print_missing_cli_hint_if_due() {
    _ensure_data_dir || return 0
    _claim_daily "$DATA_DIR/cli-missing-hint" || return 0
    printf '{"systemMessage": "agent-postmortem CLI not found; run: uv tool install %s"}\n' \
        "$PYPI_PACKAGE"
}

_plugin_version() {
    # A crude, dependency-free extraction of "version": "X" from
    # plugin.json; avoids requiring jq or python3 just to read one field.
    # hooks/run.sh -> plugin root is one directory up. Only session-start needs it.
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
    plugin_root="$(cd "$script_dir/.." >/dev/null 2>&1 && pwd)"
    sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$plugin_root/.claude-plugin/plugin.json" 2>/dev/null | head -n 1
}

# docs/DESIGN.md 7.3: the plugin's network action (with _maybe_upgrade_bundled, 4.14.11).
# SessionStart only, and only when no compatible CLI resolved above.
_maybe_install() {
    [ "$EVENT" = "session-start" ] || return 0
    [ -z "${AGENT_POSTMORTEM_NO_AUTO_INSTALL:-}" ] || return 0
    command -v uv >/dev/null 2>&1 || return 0
    _ensure_data_dir || return 0
    _try_lock "$DATA_DIR/install.lock" || return 0

    install_log="$DATA_DIR/install.log"
    if _modified_within_a_day "$install_log"; then
        return 0
    fi

    pinned_version="$(_plugin_version)"
    [ -n "$pinned_version" ] || return 0

    # PyPI at the plugin version first; the matching GitHub tag only if that install fails
    # (for example in the minutes between a release reaching GitHub and reaching PyPI). Both
    # run under the one 60-second deadline the single install had, so the hook's time budget
    # is unchanged.
    pypi_source="$PYPI_PACKAGE==$pinned_version"
    git_source="$GIT_SOURCE@v$pinned_version"
    {
        printf '%s attempting: uv tool install %s (fallback: %s)\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$pypi_source" "$git_source"
    } >>"$install_log" 2>/dev/null

    mkdir -p "$DATA_DIR/bin" 2>/dev/null
    UV_TOOL_DIR="$DATA_DIR" UV_TOOL_BIN_DIR="$DATA_DIR/bin" \
        _run_with_deadline 60 sh -c \
        'uv tool install "$1" --python 3.11+ || uv tool install "$2" --python 3.11+' \
        sh "$pypi_source" "$git_source" \
        </dev/null >>"$install_log" 2>&1
}

# What a CLI's `hook capabilities` says, when it is a well-formed answer.
_cli_capabilities() {
    _scratch_subshell c # runs inside $( )
    _scratch
    out_file="$REPLY"
    _run_with_deadline 2 "$1" hook capabilities >"$out_file" 2>/dev/null </dev/null
    _read_output "$out_file"
    caps="$REPLY"
    _remove_scratch
    _looks_like_capabilities_v1 "$caps" || return 0
    printf '%s' "$caps"
}

# docs/DESIGN.md 4.14.11: the version a CLI's `hook capabilities` reports, or nothing.
_cli_version() {
    caps="$(_cli_capabilities "$1")"
    printf '%s' "$caps" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1
}

# docs/DESIGN.md 4.14.11: on SessionStart, a bundled CLI whose version is not the plugin's is
# reinstalled at the plugin's version (PyPI first, then the matching tag), under the same 60 s
# deadline and install lock as 7.3, with the 24 h gate kept per target version. The CLI already
# resolved keeps serving this hook; a CLI on PATH is the person's own and is never touched.
# docs/DESIGN.md 4.14.11 (0.4): true iff $1 is a symlink whose own target lies outside the data
# dir: the person's own link (for example to a local build), never replaced by an upgrade. uv's
# entry points for the CLI it installed here link inside the data dir.
_is_own_link() {
    [ -L "$1" ] || return 1
    link_target="$(readlink "$1" 2>/dev/null)" || return 1
    [ -n "$link_target" ] || return 1
    case "$link_target" in
        /*) ;;
        *) link_target="$(dirname "$1")/$link_target" ;;
    esac
    # physical directories, so a relative target that climbs out with .. is seen as outside
    # cd -P: resolve each symlink before a following .., as the kernel does
    target_dir="$(cd -P "$(dirname "$link_target")" 2>/dev/null && pwd -P)" || return 0
    data_dir="$(cd -P "$DATA_DIR" 2>/dev/null && pwd -P)" || return 0
    case "$target_dir/" in
        "$data_dir"/*) return 1 ;;
    esac
    return 0
}

_maybe_upgrade_bundled() {
    [ "$EVENT" = "session-start" ] || return 0
    [ -z "${AGENT_POSTMORTEM_NO_AUTO_INSTALL:-}" ] || return 0
    [ "$CLI" = "$DATA_DIR/bin/agent-postmortem" ] || return 0
    ! _is_own_link "$CLI" || return 0
    command -v uv >/dev/null 2>&1 || return 0
    pinned_version="$(_plugin_version)"
    [ -n "$pinned_version" ] || return 0
    current_version="$(_cli_version "$CLI")"
    [ "$current_version" != "$pinned_version" ] || return 0
    _ensure_data_dir || return 0
    _try_lock "$DATA_DIR/install.lock" || return 0
    upgrade_log="$DATA_DIR/install-$pinned_version.log"
    if _modified_within_a_day "$upgrade_log"; then
        return 0
    fi
    pypi_source="$PYPI_PACKAGE==$pinned_version"
    git_source="$GIT_SOURCE@v$pinned_version"
    {
        printf '%s upgrading %s -> %s: uv tool install --force %s (fallback: %s)\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${current_version:-unknown}" "$pinned_version" \
            "$pypi_source" "$git_source"
    } >>"$upgrade_log" 2>/dev/null
    UV_TOOL_DIR="$DATA_DIR" UV_TOOL_BIN_DIR="$DATA_DIR/bin" \
        _run_with_deadline 60 sh -c \
        'uv tool install --force "$1" --python 3.11+ || uv tool install --force "$2" --python 3.11+' \
        sh "$pypi_source" "$git_source" \
        </dev/null >>"$upgrade_log" 2>&1
}

# docs/DESIGN.md 4.14.5 (the PATH-CLI skew): a CLI on PATH is the person's own and is never
# upgraded here, and it stays silent for a hook it does not have. At a session start with nothing
# else to say, at most once a day, say so. A bundled CLI is upgraded instead (above).
_print_old_cli_hint_if_due() {
    [ "$EVENT" = "session-start" ] || return 0
    [ "$CLI" = "agent-postmortem" ] || return 0
    case "$(_cli_capabilities "$CLI")" in
        *'"stop-watch"'*) return 0 ;;
        *'"protocol"'*) ;;
        *) return 0 ;; # a probe that timed out says nothing about its age
    esac
    _ensure_data_dir || return 0
    _claim_daily "$DATA_DIR/cli-old-hint" || return 0
    printf '{"systemMessage": "agent-postmortem on PATH is older than this plugin, so its newer hooks stay silent; run: uv tool upgrade %s"}\n' \
        "$PYPI_PACKAGE"
}

# ---- main -----------------------------------------------------------------

CLI="$(_resolve_cli)"

# Resolved again only after an install could have run (session-start): for any other event a
# second probe would only double the time a missing or slow CLI costs (4.14.5).
if [ -z "$CLI" ] && [ "$EVENT" = "session-start" ]; then
    _maybe_install
    CLI="$(_resolve_cli)"
fi

if [ "$EVENT" = "stop-watch" ]; then
    # docs/DESIGN.md 4.14.5: Claude Code runs this one in the background and an exit 2 wakes the
    # session, so it is the one event whose exit code and stderr are passed on: no deadline here
    # (it lives while it watches, and watches its own parent), no missing-CLI hint on a background
    # hook, and only a CLI that says it has this hook, since an older one's usage error exits 2.
    [ -n "$CLI" ] || exit 0
    case "$(_cli_capabilities "$CLI")" in
        *'"stop-watch"'*) ;;
        *) exit 0 ;;
    esac
    exec "$CLI" hook stop-watch 2>&3 3>&-
fi

if [ -z "$CLI" ]; then
    _print_missing_cli_hint_if_due
    exit 0
fi

# docs/DESIGN.md 7.2's D3: an internal deadline shorter than this event's
# own outer hook timeout (hooks.json: check/workflow-launched 10s,
# session-end 20s, session-start 90s), so a hang inside the CLI ends here,
# silently, rather than as a hook-timeout Claude Code itself reports.
case "$EVENT" in
    session-end) HOOK_DEADLINE=18 ;;
    session-start) HOOK_DEADLINE=80 ;;
    # docs/DESIGN.md 4.14.5 (0.4): every tool call and prompt; hooks.json gives them 5s, of
    # which the PATH probe may take 1s
    post-tool|prompt-submit|pre-bash) HOOK_DEADLINE=3 ;;
    *) HOOK_DEADLINE=8 ;;
esac

# docs/DESIGN.md 12's D-B: a test-only override. Never read by a real
# invocation of the plugin (nothing sets this env var outside the test
# suite) -- it exists solely so a test can exercise the real deadline-kill
# path against a fake CLI that sleeps a couple of seconds past a 1s
# deadline, instead of waiting out the real 8/18/80s default.
if [ -n "${AGENT_POSTMORTEM_HOOK_DEADLINE_SECONDS:-}" ]; then
    HOOK_DEADLINE="$AGENT_POSTMORTEM_HOOK_DEADLINE_SECONDS"
fi

# A probe's second try comes out of the call's own time: the hook's outer timeout does not move, and
# it could stop this script before it cleans up. SECONDS is whole seconds, hence the one more. Only
# where a second try exists: on a per-call event SECONDS can reach 1 within a millisecond.
if [ "$PROBE_TRIES" != "1" ] && [ "$SECONDS" -ge "$PROBE_DEADLINE" ]; then
    HOOK_DEADLINE=$((HOOK_DEADLINE - (SECONDS - PROBE_DEADLINE + 1)))
    [ "$HOOK_DEADLINE" -ge 1 ] || HOOK_DEADLINE=1
fi

_scratch
out_file="$REPLY"
# No stdin redirection here at all: this inherits run.sh's own stdin
# exactly as Claude Code gave it -- byte for byte, trailing newline
# included (docs/DESIGN.md 7.2's D10) -- all the way through
# _run_with_deadline's setsid/set-m backgrounding, neither of which
# touches fd 0 for the command they launch.
_run_with_deadline "$HOOK_DEADLINE" "$CLI" hook "$EVENT" >"$out_file" 2>/dev/null
cli_status=$?
_read_output "$out_file"
cli_output="$REPLY"

if [ "$cli_status" -eq 0 ] && [ -n "$cli_output" ] && _looks_like_json_object "$cli_output"; then
    printf '%s\n' "$cli_output"
else
    _print_old_cli_hint_if_due
fi

# docs/DESIGN.md 7.2: a call ended by a signal (an outer hook timeout, say) leaves its scratch
# files behind. They are never read again, since names are taken exclusively; at session start
# those over an hour old are removed. No call keeps one that long: the longest deadline is 80 s.
_sweep_stale_scratch() {
    [ -d "$DATA_DIR" ] || return 0
    # the trailing slash: find enters a start directory that is a symlink only when told to
    find "$DATA_DIR/" -maxdepth 1 -type f -name '.run.*' -mmin +60 -exec rm -f {} + 2>/dev/null
}

# docs/DESIGN.md 4.14.11: the upgrade runs detached, after this hook's output, with every fd
# severed from the hook's pipes, so it never delays the session or holds its stdout open. The
# sweep of stale scratch files runs there too.
if [ "$EVENT" = "session-start" ]; then
    (
        _scratch_subshell u
        # the main shell can still hold install.lock here (a first install that resolved the CLI);
        # its locks are its own to release
        _LOCKS_HELD=()
        trap _release_locks EXIT
        _sweep_stale_scratch
        _maybe_upgrade_bundled
    ) </dev/null >/dev/null 2>&1 &
fi

exit 0
