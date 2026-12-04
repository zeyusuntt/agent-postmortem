"""Synthetic worker SendMessage delivery failures, DESIGN 4.14.5."""
import json
import os

import pytest
from live_helpers import FAKE_UUID, tool_result, tool_use, write_jsonl
from test_stop_watch import Life, _versioned
from test_worker_notice import SHORT, Manager, _ago, _hook

from agent_postmortem import live, state


def identity(m, *, name="tower (2)", socket="/tmp/zz-manager.sock", bridge="bridge-current"):
    root = m.main.parent.parent.parent / "sessions"
    root.mkdir(exist_ok=True)
    path = root / f"{os.getpid()}.json"
    path.write_text(json.dumps({"sessionId": FAKE_UUID, "pid": os.getpid(), "name": name,
                                "messagingSocketPath": socket, "bridgeSessionId": bridge}))
    return path


def transcript(m, short=SHORT):
    return m.main.parent / f"{short}-0000-4000-8000-000000000000.jsonl"


def send(m, *, target="tower (2)", success=False, error="No agent named tower is reachable",
         call="send-1", short=SHORT, append=False, ago=30, is_error=False, extra=None):
    entries = [tool_use(None, _ago(ago), call, "SendMessage",
                        {"to": target, "message": "zz-secret-message", **(extra or {})}),
               tool_result(None, _ago(ago - 1), call,
                           json.dumps({"success": success, "message": error}), is_error=is_error)]
    path = transcript(m, short)
    if append and path.exists():
        entries = [*[json.loads(s) for s in path.read_text().splitlines()], *entries]
    write_jsonl(path, entries)


def setup(tmp_path):
    m = Manager(tmp_path)
    m.launched()
    identity(m)
    return m


def test_failed_once_and_private(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, target="tower (2) [zz-secret-ref]", error="No agent named zz-secret is reachable")
    text = _hook(monkeypatch, capsys, m)
    assert f"WORKER night-run ({SHORT}) sent this session a message" in text
    assert "was not delivered (no session of that name was reachable), and none after it" in text
    assert "zz-secret" not in text
    assert _hook(monkeypatch, capsys, m) == ""
    assert "zz-secret" not in state.live_store_path().read_text()


def test_retry_success_same_read_suppresses(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    send(m, success=True, call="retry", append=True)
    assert _hook(monkeypatch, capsys, m) == ""


@pytest.mark.parametrize("target", ["tower", "tower (3)", "tower (3) [ref]"])
def test_success_to_similar_name(tmp_path, monkeypatch, capsys, target):
    m = setup(tmp_path)
    send(m, target=target, success=True)
    assert "to another session named like this one, not to this session" in _hook(monkeypatch, capsys, m)


@pytest.mark.parametrize("target", ["tower (2)", "tower (2) [ref]", "uds:/tmp/zz-manager.sock",
                                     "bridge:bridge-current", "main", "agent-zz-secret", "unrelated"])
def test_current_and_unrelated_silent(tmp_path, monkeypatch, capsys, target):
    m = setup(tmp_path)
    send(m, target=target, success=True)
    assert _hook(monkeypatch, capsys, m) == ""


def test_old_bridge_observed_before_change(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    assert _hook(monkeypatch, capsys, m) == ""
    identity(m, bridge="bridge-next")
    send(m, target="bridge:bridge-current", success=True)
    m.job(state="blocked", needs="awaiting input")
    assert "to an old address of this session" in _hook(monkeypatch, capsys, m)


def test_old_worker_first_look_starts_at_eof(tmp_path, monkeypatch, capsys):
    m = Manager(tmp_path, launched_ago=3600)
    m.launched(ago=3600)
    identity(m)
    send(m)
    assert _hook(monkeypatch, capsys, m) == ""


def test_three_lost_sends_eventually_fit(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    for i in range(3):
        send(m, call=f"lost-{i}", append=i > 0)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(5)]
    assert sum(t.count("was not delivered") for t in texts) == 3
    assert all(len(t) <= 400 for t in texts)


def test_watcher_wakes_once(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    _versioned(m)
    assert _hook(monkeypatch, capsys, m) == ""
    def failed():
        send(m)
        m.job(state="blocked", needs="awaiting input")
    assert Life(m, {1: failed}).run() == 2
    assert "was not delivered" in capsys.readouterr().err
    assert "was not delivered" not in _hook(monkeypatch, capsys, m)


def record(m):
    return state.read_cache(state.live_store_path())["sessions"][live.session_key(m.main)]


def change(m):
    m.job(state="blocked", needs="awaiting input")


@pytest.mark.parametrize("error,is_error,reason", [
    ("3 agents are named tower", False, "the name matched more than one session"),
    ("Failed to send to uds:/tmp/zz-secret: ENOENT", False, "its address was gone"),
    ("HTTP 409 zz-secret", False, "the delivery failed"),
    ("zz-secret", True, "the delivery failed"),
])
def test_failure_reasons(tmp_path, monkeypatch, capsys, error, is_error, reason):
    m = setup(tmp_path)
    send(m, error=error, is_error=is_error)
    assert f"was not delivered ({reason})" in _hook(monkeypatch, capsys, m)


@pytest.mark.parametrize("kind", ["absent", "nameless", "dead", "other-session"])
def test_manager_must_be_named_and_alive(tmp_path, monkeypatch, capsys, kind):
    m = setup(tmp_path)
    path = identity(m)
    data = json.loads(path.read_text())
    if kind == "absent":
        path.unlink()
    else:
        if kind == "nameless":
            data.pop("name")
        elif kind == "dead":
            data["pid"] = 999999999
        else:
            data["sessionId"] = "unrelated"
        path.write_text(json.dumps(data))
    send(m)
    assert _hook(monkeypatch, capsys, m) == ""
    assert not record(m).get("worker_sends")


def test_offset_only_reads_added_bytes(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)
    before = record(m)["worker_sends"][SHORT]
    assert before["offset"] == transcript(m).stat().st_size
    assert before["uses"] == {}
    change(m)
    assert "was not delivered" not in _hook(monkeypatch, capsys, m)
    assert record(m)["worker_sends"][SHORT]["offset"] == before["offset"]


def test_use_result_split_and_old_address_reclassified(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, target="bridge:bridge-current", success=True)
    entries = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    write_jsonl(transcript(m), entries[:1])
    assert _hook(monkeypatch, capsys, m) == ""
    identity(m, bridge="bridge-next")
    write_jsonl(transcript(m), entries)
    change(m)
    assert "to an old address of this session" in _hook(monkeypatch, capsys, m)


def test_retry_use_order_with_interleaved_results(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    first = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    send(m, call="retry", success=True)
    second = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    write_jsonl(transcript(m), [first[0], second[0], second[1], first[1]])
    assert _hook(monkeypatch, capsys, m) == ""


def _sends_with_one_result_to_come(m, *, together: bool) -> dict:
    """A failed send A, then a successful send B; only B's result is written yet. Returns A's."""
    send(m)
    failed = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    send(m, call="retry", success=True)
    retried = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    if together:
        failed[0]["message"]["content"].extend(retried[0]["message"]["content"])
        write_jsonl(transcript(m), [failed[0], retried[1]])
    else:
        write_jsonl(transcript(m), [failed[0], retried[0], retried[1]])
    return failed[1]


@pytest.mark.parametrize("together", [True, False], ids=["one-entry", "two-entries"])
def test_a_later_send_delivered_before_the_failures_result_arrives_suppresses_it(
        tmp_path, monkeypatch, capsys, together):
    """Review r2 B1: B's success was dropped at the end of its read, so A's failure read later
    was told with "and none after it"."""
    m = setup(tmp_path)
    result = _sends_with_one_result_to_come(m, together=together)
    assert _hook(monkeypatch, capsys, m) == ""
    write_jsonl(transcript(m), [result], mode="a")
    change(m)
    assert "was not delivered" not in _hook(monkeypatch, capsys, m)
    assert "success" not in record(m)["worker_sends"][SHORT]  # no earlier send waits any more


@pytest.mark.parametrize("earlier_success", [True, False], ids=["success-before", "alone"])
def test_a_failure_read_later_with_no_later_success_is_still_told(
        tmp_path, monkeypatch, capsys, earlier_success):
    m = setup(tmp_path)
    before = []
    if earlier_success:
        send(m, call="before", success=True)
        before = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    send(m)
    failed = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    write_jsonl(transcript(m), [*before, failed[0]])
    assert _hook(monkeypatch, capsys, m) == ""
    write_jsonl(transcript(m), [failed[1]], mode="a")
    change(m)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_four_mb_boundary_keeps_unmatched_use(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    entries = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    # Whole short lines cross the read bound, without one line exceeding it.
    filler = {"type": "progress", "value": "x" * 1000}
    write_jsonl(transcript(m), [entries[0], *[filler] * 4200, entries[1]])
    texts = [_hook(monkeypatch, capsys, m) for _ in range(4)]
    assert sum(t.count("was not delivered") for t in texts) == 1
    assert record(m)["worker_sends"][SHORT]["offset"] == transcript(m).stat().st_size


def test_oversized_line_does_not_spin(tmp_path, monkeypatch, capsys):
    from agent_postmortem import worker_sends
    m = setup(tmp_path)
    transcript(m).write_text(json.dumps({"type": "progress", "value": "x" * worker_sends.READ_BYTES}) + "\n")
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""
    assert record(m)["worker_sends"][SHORT]["offset"] == 0
    assert not record(m)["worker_send_pending"]


@pytest.mark.parametrize("replacement", ["shrink", "inode"])
def test_transcript_replacement_resets_cursor(tmp_path, monkeypatch, capsys, replacement):
    m = setup(tmp_path)
    send(m, success=True, error="x" * 1000)
    assert _hook(monkeypatch, capsys, m) == ""
    if replacement == "inode":
        transcript(m).rename(transcript(m).with_suffix(".old"))
    send(m, call="after-replacement")
    change(m)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_three_workers_take_turns(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    shorts = [SHORT, "b1b2c3d4", "c1b2c3d4"]
    for short in shorts[1:]:
        m.launched(short=short)
    for short in shorts:
        send(m, short=short)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(6)]
    for short in shorts:
        assert sum(t.count(f"({short}) sent this session") for t in texts) == 1


def test_midturn_send_waits_for_state_change(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""  # finish the gate's first-look bookkeeping
    send(m)
    assert _hook(monkeypatch, capsys, m) == ""
    change(m)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_failed_send_to_known_old_socket(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    assert _hook(monkeypatch, capsys, m) == ""
    identity(m, socket="/tmp/zz-next.sock")
    send(m, target="uds:/tmp/zz-manager.sock", error="Failed to send to uds:zz-secret ENOENT")
    change(m)
    assert "was not delivered (its address was gone)" in _hook(monkeypatch, capsys, m)


def test_content_text_list(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    entries = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    block = entries[1]["message"]["content"][0]
    block["content"] = [{"type": "text", "text": block["content"]}]
    write_jsonl(transcript(m), entries)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_first_look_ignores_day_old_send(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, ago=90000)
    assert _hook(monkeypatch, capsys, m) == ""


def test_addresses_are_deduplicated_and_bounded(tmp_path):
    from agent_postmortem import worker_sends
    m = setup(tmp_path)
    saved = {}
    for i in range(20):
        identity(m, socket=f"/tmp/zz-socket-{i}", bridge=f"bridge-{i}")
        worker_sends.refresh(saved, m.main, {}, deadline=0)
    addresses = saved["worker_send_addresses"]
    assert len(addresses) == len(set(addresses)) == 16
    assert addresses[-2:] == ["uds:/tmp/zz-socket-19", "bridge:bridge-19"]
    assert "bridge:bridge-0" not in addresses


@pytest.mark.parametrize("key,value", [("worker_sends", []), ("worker_send_addresses", {}),
                                       ("worker_send_pending", {}),
                                       ("worker_sends", {SHORT: {"uses": [], "due": "broken"}})])
def test_malformed_new_store_fields_do_not_hide_alerts(tmp_path, monkeypatch, capsys, key, value):
    m = setup(tmp_path)
    assert _hook(monkeypatch, capsys, m) == ""
    with state.cache_transaction(state.live_store_path()) as saved:
        saved["sessions"][live.session_key(m.main)][key] = value
    send(m)
    change(m)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_same_state_new_session_id_opens_gate(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, success=True)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""
    new_session = f"{SHORT}-1111-4000-8000-000000000000"
    send(m)
    transcript(m).rename(m.main.parent / f"{new_session}.jsonl")
    m.job(state="working", sessionId=new_session)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_retry_later_in_same_assistant_entry(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    first = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    send(m, call="retry", success=True)
    second = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    first[0]["message"]["content"].extend(second[0]["message"]["content"])
    first[1]["message"]["content"].extend(second[1]["message"]["content"])
    write_jsonl(transcript(m), first)
    assert _hook(monkeypatch, capsys, m) == ""


def test_send_waits_through_watcher_cooldown(tmp_path, monkeypatch, capsys):
    import time
    m = setup(tmp_path)
    _versioned(m)
    assert _hook(monkeypatch, capsys, m) == ""
    with state.cache_transaction(state.live_store_path()) as saved:
        saved["sessions"][live.session_key(m.main)]["last_wake"] = time.time()
    def failed():
        send(m)
        change(m)
    life = Life(m, {1: failed})
    assert life.run() == 2
    assert life.polls >= 15
    assert capsys.readouterr().err.count("was not delivered") == 1
    assert "was not delivered" not in _hook(monkeypatch, capsys, m)


def test_stale_prepared_claim_does_not_rewind_newer_offset(tmp_path, monkeypatch, capsys):
    from agent_postmortem import hooks_cli
    m = setup(tmp_path)
    send(m)
    older, _ = hooks_cli.post_tool_check(str(m.main), m.payload())
    newer, _ = hooks_cli.post_tool_check(str(m.main), m.payload())
    assert "was not delivered" in newer()
    send(m, call="new-send", append=True)
    change(m)
    latest, _ = hooks_cli.post_tool_check(str(m.main), m.payload())
    assert "was not delivered" in latest()
    offset = record(m)["worker_sends"][SHORT]["offset"]
    assert "was not delivered" not in (older() or "")
    assert record(m)["worker_sends"][SHORT]["offset"] == offset


def test_replacement_with_partial_line_keeps_reset_offset(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, success=True)
    assert _hook(monkeypatch, capsys, m) == ""
    transcript(m).rename(transcript(m).with_suffix(".old"))
    transcript(m).write_bytes(b'{"type":"progress"')
    change(m)
    assert "was not delivered" not in _hook(monkeypatch, capsys, m)
    assert record(m)["worker_sends"][SHORT]["offset"] == 0


@pytest.mark.parametrize("base", ["main", "a" * 17])
@pytest.mark.parametrize("ref", ["", " [ref]"])
@pytest.mark.parametrize("success", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_reserved_same_base_failure_and_success_rules(
        tmp_path, monkeypatch, capsys, base, ref, success, split):
    m = setup(tmp_path)
    identity(m, name=f"{base} (2)")
    send(m, target=base + ref, success=success)
    if split:
        entries = [json.loads(x) for x in transcript(m).read_text().splitlines()]
        write_jsonl(transcript(m), entries[:1])
        assert _hook(monkeypatch, capsys, m) == ""
        write_jsonl(transcript(m), entries)
        change(m)
    text = _hook(monkeypatch, capsys, m)
    if success:
        assert "sent a message" not in text
        assert "was not delivered" not in text
    else:
        assert "sent this session a message" in text
        assert "was not delivered" in text


def test_sends_with_no_result_do_not_pile_up():
    """Review of batch 3: a use whose result never came stayed in the cursor for good."""
    from agent_postmortem import worker_sends

    now = 1_000_000.0
    uses = {f"{n:024x}": {"target": "current", "ts": now - n, "order": [n, 0]} for n in range(3000)}
    kept = worker_sends._bounded_uses(uses, now)
    assert len(kept) <= worker_sends.USES_KEPT
    assert all(use["ts"] >= now - worker_sends.USE_SECONDS for use in kept.values())
    assert f"{0:024x}" in kept  # the newest stay


# 2026-11-19 field entry: Claude Code answers a send it queued for an offline session of that
# name with success true. A running session is never the offline one, so it was not delivered.
OFFLINE = ("“zz-secret summary” → tower (2) (a Claude session on another machine, "
           "over Remote Control; not confirmed read — that session may hold it or refuse it, "
           "and this route reports nothing back; it is offline right now — delivery is "
           "queued until that machine reconnects)")
UNCONFIRMED = ("“zz-secret summary” → bridge:bridge-current; accepted by the server "
               "for that session, but delivery is not confirmed: it has not reported that it can "
               "receive cross-session messages and may be on an older version that cannot")


def test_success_queued_for_offline_session_of_this_name_is_told(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, success=True, error=OFFLINE)
    text = _hook(monkeypatch, capsys, m)
    assert (f"WORKER night-run ({SHORT}) sent this session a message" in text
            and "was not delivered (it was queued for an offline session of that name), "
                "and none after it" in text)
    assert "zz-secret" not in text
    assert _hook(monkeypatch, capsys, m) == ""


def test_offline_retry_does_not_suppress_failure(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m)
    send(m, success=True, error=OFFLINE, call="retry", append=True)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(3)]
    assert sum(t.count("was not delivered") for t in texts) == 2


@pytest.mark.parametrize("target,error", [("bridge:bridge-current", UNCONFIRMED),
                                          ("unrelated", OFFLINE)])
def test_unconfirmed_bridge_and_unrelated_offline_silent(tmp_path, monkeypatch, capsys, target, error):
    m = setup(tmp_path)
    send(m, target=target, success=True, error=error)
    assert _hook(monkeypatch, capsys, m) == ""


def test_offline_words_in_the_workers_own_summary_are_not_the_runtimes(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, success=True, error=("“it is offline right now — delivery is queued until that "
                                 "machine reconnects)” → tower (2)"))
    assert _hook(monkeypatch, capsys, m) == ""



CHILD = [{"recipient": "a0000000000000001"}, {"recipient_kind": "agent"}]


@pytest.mark.parametrize("extra", CHILD)
def test_a_send_to_a_subagent_named_like_the_manager_clears_nothing(tmp_path, monkeypatch, capsys, extra):
    m = setup(tmp_path)
    send(m, success=True, error=OFFLINE)
    send(m, success=True, error="Message queued for delivery to tower (2) at its next tool round.",
         call="child", append=True, extra=extra)
    assert "was not delivered (it was queued for an offline session of that name)" in _hook(monkeypatch, capsys, m)


@pytest.mark.parametrize("extra", CHILD)
def test_a_failed_send_to_a_subagent_named_like_the_manager_is_silent(tmp_path, monkeypatch, capsys, extra):
    m = setup(tmp_path)
    send(m, error="Synthetic agent was stopped and won't be resumed.", extra=extra)
    assert _hook(monkeypatch, capsys, m) == ""


def test_a_subagent_result_shape_is_not_a_send_to_this_session(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    send(m, success=True, error=OFFLINE)
    send(m, success=True, error="Message queued for delivery to tower (2) at its next tool round.",
         call="child", append=True)
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


# --- review of 0.6.0, round 1 ---------------------------------------------------------------


def _as_left_by_0_5_3(m):
    """A version-2 gate with no `worker_sessions` and a store with no send cursors: what a session
    whose workers 0.5.3 already saw holds at the upgrade."""
    from agent_postmortem import hook_gate
    path = hook_gate._gate_path(str(m.main))
    gate = hook_gate._read_gate(path)
    assert gate["v"] == 2 and gate["pending"] is False
    gate.pop("worker_sessions", None)
    hook_gate._write_gate(path, gate)
    with state.cache_transaction(state.live_store_path()) as saved:
        kept = saved["sessions"][live.session_key(m.main)]
        for key in ("worker_sends", "worker_send_pending", "worker_send_addresses"):
            kept.pop(key, None)


def test_a_worker_seen_before_the_upgrade_has_its_next_lost_send_told(tmp_path, monkeypatch, capsys):
    """Review A: the first send cursor of an unchanged worker began at EOF, after its send."""
    m = Manager(tmp_path, launched_ago=3600)
    m.launched(ago=3600)
    identity(m)
    send(m, success=True, ago=3000)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""
    _as_left_by_0_5_3(m)
    assert _hook(monkeypatch, capsys, m) == ""  # an ordinary call after the upgrade
    assert _hook(monkeypatch, capsys, m) == ""
    with monkeypatch.context() as patched:  # the upgrade opened the gate for one check, not for good
        from agent_postmortem import hooks_cli
        patched.setattr(hooks_cli, "post_tool_check",
                        lambda *a, **k: pytest.fail("the gate opened with nothing changed"))
        assert _hook(monkeypatch, capsys, m) == ""
    send(m, call="lost", append=True)
    m.job(state="done", output={"result": "the report"})
    assert "was not delivered" in _hook(monkeypatch, capsys, m)


def test_a_lost_send_just_before_the_job_is_removed_is_told(tmp_path, monkeypatch, capsys):
    """Review B: a removed job's last send was never read; only `gone` was told."""
    import shutil
    m = setup(tmp_path)
    send(m, success=True)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""
    assert record(m)["worker_sends"][SHORT]["offset"] == transcript(m).stat().st_size
    send(m, call="lost", append=True)
    shutil.rmtree(m.jobs / SHORT)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(3)]
    assert sum(t.count("was not delivered") for t in texts) == 1, texts
    assert sum(t.count("is gone") for t in texts) == 1, texts


def test_the_watcher_reads_a_removed_jobs_last_send(tmp_path, monkeypatch, capsys):
    import shutil
    m = setup(tmp_path)
    _versioned(m)
    send(m, success=True)
    assert _hook(monkeypatch, capsys, m) == ""
    assert _hook(monkeypatch, capsys, m) == ""

    def removed():
        send(m, call="lost", append=True)
        shutil.rmtree(m.jobs / SHORT)
    assert Life(m, {1: removed}).run() == 2
    assert "was not delivered" in capsys.readouterr().err


def _across_the_read_bound(m, *, retry: bool):
    send(m)
    failed = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    send(m, call="retry", success=True)
    retried = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    filler = {"type": "progress", "value": "x" * 1000}
    write_jsonl(transcript(m), [*failed, *[filler] * 4200, *(retried if retry else [])])


def test_a_retry_past_the_read_bound_suppresses_the_failure(tmp_path, monkeypatch, capsys):
    """Review C: the first 4 MB read told a failure whose successful retry lay past it."""
    m = setup(tmp_path)
    _across_the_read_bound(m, retry=True)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(4)]
    assert not any("was not delivered" in t for t in texts), texts
    assert record(m)["worker_sends"][SHORT]["offset"] == transcript(m).stat().st_size


def test_a_failure_with_no_retry_past_the_read_bound_is_told_once(tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    _across_the_read_bound(m, retry=False)
    texts = [_hook(monkeypatch, capsys, m) for _ in range(4)]
    assert sum(t.count("was not delivered") for t in texts) == 1, texts
    assert record(m)["worker_sends"][SHORT]["offset"] == transcript(m).stat().st_size


def test_a_failure_before_a_line_too_long_to_read_is_still_told(tmp_path, monkeypatch, capsys):
    from agent_postmortem import worker_sends
    m = setup(tmp_path)
    send(m)
    failed = [json.loads(x) for x in transcript(m).read_text().splitlines()]
    filler = {"type": "progress", "value": "x" * 1000}
    huge = {"type": "progress", "value": "x" * worker_sends.READ_BYTES}
    write_jsonl(transcript(m), [*failed, *[filler] * 3000, huge])
    texts = [_hook(monkeypatch, capsys, m) for _ in range(4)]
    assert sum(t.count("was not delivered") for t in texts) == 1, texts


def test_a_failure_held_when_the_transcript_goes_is_told_and_nothing_stays_pending(
        tmp_path, monkeypatch, capsys):
    m = setup(tmp_path)
    _across_the_read_bound(m, retry=False)
    assert _hook(monkeypatch, capsys, m) == ""  # the first 4 MB: the failure waits for the rest
    transcript(m).unlink()
    texts = [_hook(monkeypatch, capsys, m) for _ in range(3)]
    assert sum(t.count("was not delivered") for t in texts) == 1, texts
    assert not record(m)["worker_send_pending"]
