"""Prompt output checks distinguish host files, relative suffixes and folder patterns."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from live_helpers import assistant_text, notification, user, write_jsonl
from test_live_session import T0, _follower, _launch, _session, _sub_path

from agent_postmortem import live, reader, severity
from agent_postmortem.cli import main
from agent_postmortem.detectors.missing_artifact import (
    DETECTOR,
    artifact_absence,
    artifact_paths,
    is_placeholder,
)


def _returned(tmp_path: Path, prompt: str) -> tuple[Path, Path]:
    main_path = _session(tmp_path)
    agent = "a0000000000000001"
    _launch(main_path, agent, "toolu_claim", T0)
    sub = _sub_path(main_path, agent)
    write_jsonl(sub, [user(agent, T0, prompt, cwd=str(tmp_path)),
                      assistant_text(agent, T0 + timedelta(seconds=9), "Done.")])
    write_jsonl(main_path, [notification(T0 + timedelta(seconds=10), agent, "toolu_claim",
                                        "completed", 'Agent "d" finished')], mode="a")
    return main_path, sub


def _assert_no_claim(tmp_path: Path, prompt: str) -> None:
    main_path, sub = _returned(tmp_path, prompt)
    assert live.claim_for(sub) is None
    assert DETECTOR.run(reader.load_run(main_path)) == []
    follower = _follower(tmp_path, main_path)
    try:
        assert not [e for e in follower.poll() + follower.poll() if e["event"] == "CLAIM"]
    finally:
        follower.close()


def test_a_written_ledger_after_a_quoted_relative_folder_is_not_a_claim(tmp_path):
    target = tmp_path / "RUN" / "30-ledger.md"
    target.parent.mkdir()
    target.write_text("written", encoding="utf-8")
    prompt = "Write `RUN`/30-ledger.md"
    assert artifact_paths(prompt) == []
    _assert_no_claim(tmp_path, prompt)


@pytest.mark.parametrize("prefix", ["`RUN`", '"run"', "'run'", "[run]", "`RUN`/nested"])
def test_a_quoted_or_bracketed_relative_tail_is_not_an_absolute_path(prefix):
    assert artifact_paths(f"Write {prefix}/30-ledger.md") == []


@pytest.mark.parametrize("quote", ["`", '"', "'"])
def test_a_complete_quoted_absolute_path_still_names_an_output(quote):
    assert artifact_paths(f"Write {quote}/tmp/out/ledger.md{quote}") == ["/tmp/out/ledger.md"]


def test_container_roots_and_template_run_folders_are_not_host_claims(tmp_path, monkeypatch):
    real_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda p: False if str(p) in ("/app", "/workspace")
                        else real_is_dir(p))
    _assert_no_claim(tmp_path, "Write /app/hello.txt. Write /app/mcp.txt. "
                     "Write /workspace/out/report.md. Write runs/mock-<task>-<timestamp>/out.md")
    assert live.missing_outputs(["/app/hello.txt", "/app/mcp.txt", "/workspace/out/report.md",
                                 "runs/mock-<task>-<timestamp>/out.md"]) == []


def test_a_root_level_file_is_not_a_host_claim(tmp_path):
    _assert_no_claim(tmp_path, "Write /30-ledger.md")
    assert live.missing_outputs(["/30-ledger.md"]) == []


def test_unreadable_host_root_is_unknown_and_does_not_hide_other_missing_outputs(
        tmp_path, monkeypatch):
    target = "/restricted-output/report.md"
    real_is_dir = Path.is_dir

    def denied(path):
        if path == Path("/restricted-output"):
            raise PermissionError("synthetic root denial")
        return real_is_dir(path)

    monkeypatch.setattr(Path, "is_dir", denied)
    assert artifact_absence(target) == "unknown"
    main_path, sub = _returned(tmp_path, f"Write {target}")
    assert live.claim_for(sub) is None
    follower = _follower(tmp_path, main_path)
    try:
        assert not [e for e in follower.poll() + follower.poll() if e["event"] == "CLAIM"]
    finally:
        follower.close()
    missing = str(tmp_path / "missing.md")
    assert live.missing_outputs([target, missing]) == [missing]


@pytest.mark.parametrize("segment", ["N", "TN", "ID", "XX", "task-TN", "TN_part"])
def test_short_capital_words_in_any_folder_are_placeholders(segment):
    assert is_placeholder(f"tasks/{segment}/notes/brief_B.md")
    assert is_placeholder(f"tasks/plain/{segment}/brief_B.md")


@pytest.mark.parametrize("name", ["README.md", "NOTES.txt", "Xray-N1.json", "run-X7.md"])
def test_real_names_and_numbered_folders_are_not_placeholders(name):
    assert not is_placeholder(f"tasks/T1/{name}")


@pytest.mark.parametrize("name", ["README.md", "NOTES.txt", "Xray-N1.json", "run-X7.md"])
def test_a_missing_concrete_uppercase_path_remains_reportable(tmp_path, name):
    target = str(tmp_path / "tasks" / "T1" / name)
    assert artifact_paths(f"Write {target}") == [target]
    assert live.missing_outputs([target]) == [target]


@pytest.mark.parametrize("path", ["runs/mock-<task>-<timestamp>/out.md", "out/{id}/brief.md",
                                  "out/*/brief.md", "out/$TASK/brief.md", "out/reply-N.json"])
def test_cached_filename_and_template_paths_still_name_no_one_file(path):
    assert is_placeholder(path)
    assert live.missing_outputs([path]) == []


def test_folder_placeholder_matches_existing_files_from_prompt_and_cached_outputs(tmp_path):
    for n in range(1, 4):
        target = tmp_path / "tasks" / f"T{n}" / "brief_B.md"
        target.parent.mkdir(parents=True)
        target.write_text("brief", encoding="utf-8")
    pattern = str(tmp_path / "tasks" / "TN" / "brief_B.md")
    assert artifact_paths(f"Write {pattern}") == [pattern]
    _assert_no_claim(tmp_path, f"Write {pattern}")
    assert live.missing_outputs([pattern]) == []
    assert live.missing_outputs(["tasks/TN/brief_B.md"], str(tmp_path)) == []


@pytest.mark.parametrize("folder,part", [("T1", "part-2"), ("TN", "part-ID")])
def test_every_placeholder_folder_is_globbed_and_only_a_file_satisfies_it(tmp_path, folder, part):
    target = tmp_path / "tasks" / folder / part / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    pattern = str(tmp_path / "tasks" / "TN" / "part-ID" / "brief_B.md")
    assert live.missing_outputs([pattern]) == []
    target.unlink()
    target.mkdir()
    assert live.missing_outputs([pattern]) == [pattern]


def test_unmatched_folder_placeholder_remains_a_missing_obligation(tmp_path):
    pattern = str(tmp_path / "tasks" / "TN" / "brief_B.md")
    main_path, sub = _returned(tmp_path, f"Write {pattern}")
    assert live.claim_for(sub) == {"check": "output_missing_at_return", "missing": [pattern]}
    assert [f.metrics["paths"] for f in DETECTOR.run(reader.load_run(main_path))] == [[pattern]]
    assert live.missing_outputs(["tasks/TN/brief_B.md"], str(tmp_path)) == [
        "tasks/TN/brief_B.md"]


def test_relative_cached_folder_patterns_check_the_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "tasks" / "T1" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    assert live.missing_outputs(["tasks/TN/brief_B.md"]) == []
    target.unlink()
    assert live.missing_outputs(["tasks/TN/brief_B.md"]) == ["tasks/TN/brief_B.md"]


def test_an_uncheckable_folder_pattern_is_not_claimed_missing(tmp_path, monkeypatch):
    pattern = str(tmp_path / "tasks" / "TN" / "brief_B.md")
    monkeypatch.setattr(severity, "absence", lambda _path: "unknown")
    assert live.missing_outputs([pattern]) == []


def test_a_folder_listing_error_keeps_the_output_unknown(tmp_path, monkeypatch):
    target = tmp_path / "tasks" / "T1" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    pattern = str(tmp_path / "tasks" / "TN" / "brief_B.md")
    _main, sub = _returned(tmp_path, f"Write {pattern}")
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == target.parent.parent:
            raise PermissionError("directory is searchable but cannot be listed")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert target.is_file()  # A known concrete path can still be checked without listing tasks.
    assert artifact_absence(pattern) == "unknown"
    assert live.missing_outputs([pattern]) == []
    assert live.claim_for(sub) is None


def test_an_exact_file_satisfies_a_pattern_without_listing_its_parent(tmp_path, monkeypatch):
    target = tmp_path / "tasks" / "TN" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == target.parent.parent:
            raise PermissionError("the known file needs no parent listing")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert target.is_file()
    assert artifact_absence(str(target)) == "present_now"
    assert live.missing_outputs([str(target)]) == []


def test_an_exact_file_with_different_case_satisfies_a_pattern(tmp_path):
    target = tmp_path / "tasks" / "TASK-tn" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    pattern = tmp_path / "tasks" / "task-TN" / "brief_B.md"
    if not pattern.is_file():
        pytest.skip("requires a case-insensitive filesystem")
    assert artifact_absence(str(pattern)) == "present_now"
    assert live.missing_outputs([str(pattern)]) == []


@pytest.mark.parametrize("matching_file", [False, True])
def test_an_exact_stat_error_remains_unknown_unless_another_file_matches(
    tmp_path, monkeypatch, matching_file,
):
    pattern = tmp_path / "tasks" / "TN" / "brief_B.md"
    if matching_file:
        target = tmp_path / "tasks" / "T1" / "brief_B.md"
        target.parent.mkdir(parents=True)
        target.write_text("brief", encoding="utf-8")
    real_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path == pattern:
            raise PermissionError("the exact path cannot be checked")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    assert artifact_absence(str(pattern)) == ("present_now" if matching_file else "unknown")
    assert live.missing_outputs([str(pattern)]) == []


@pytest.mark.parametrize("blocked_folder", ["T1", "T2"])
def test_a_matching_file_satisfies_a_pattern_despite_another_listing_error(
    tmp_path, monkeypatch, blocked_folder,
):
    tasks = tmp_path / "tasks"
    for folder in ("T1", "T2"):
        (tasks / folder).mkdir(parents=True)
    matching_folder = "T2" if blocked_folder == "T1" else "T1"
    target = tasks / matching_folder / "part-2" / "brief_B.md"
    target.parent.mkdir()
    target.write_text("brief", encoding="utf-8")
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == tasks / blocked_folder:
            raise PermissionError("one matching folder cannot be listed")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    pattern = str(tasks / "TN" / "part-ID" / "brief_B.md")
    assert artifact_absence(pattern) == "present_now"
    assert live.missing_outputs([pattern]) == []


def test_folder_patterns_preserve_literal_glob_characters(tmp_path):
    target = tmp_path / "tasks[one]" / "T1" / "part.+2" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    pattern = str(tmp_path / "tasks[one]" / "TN" / "part.+ID" / "brief_B.md")
    assert artifact_absence(pattern) == "present_now"


@pytest.mark.parametrize("folder_pattern,missing", [("TN", True), (".TN", False)])
def test_folder_patterns_keep_glob_hidden_folder_semantics(tmp_path, folder_pattern, missing):
    target = tmp_path / "tasks" / ".T1" / "brief_B.md"
    target.parent.mkdir(parents=True)
    target.write_text("brief", encoding="utf-8")
    pattern = str(tmp_path / "tasks" / folder_pattern / "brief_B.md")
    assert live.missing_outputs([pattern]) == ([pattern] if missing else [])


def test_a_genuinely_missing_absolute_path_still_claims(tmp_path):
    target = str(tmp_path / "out" / "ledger.md")
    main_path, sub = _returned(tmp_path, f"Write {target}")
    assert live.claim_for(sub) == {"check": "output_missing_at_return", "missing": [target]}
    assert [f.metrics["paths"] for f in DETECTOR.run(reader.load_run(main_path))] == [[target]]


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_local_status_names_the_actual_missing_path(tmp_path, capsys, flags):
    target = str(tmp_path / "out" / "ledger.md")
    main_path, _sub = _returned(tmp_path, f"Write {target}")
    assert main(["status", str(main_path), "--local", *flags]) == 0
    out = capsys.readouterr().out
    assert target in out
    if flags:
        claim = json.loads(out)["subagents"][0]["claim"]
        assert claim["missing"] == [target]
    else:
        assert "CLAIM" in out


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_default_status_keeps_missing_paths_private(tmp_path, capsys, flags):
    target = str(tmp_path / "out" / "ledger.md")
    main_path, _sub = _returned(tmp_path, f"Write {target}")
    assert main(["status", str(main_path), *flags]) == 0
    out = capsys.readouterr().out
    assert target not in out and "ledger.md" not in out
    if flags:
        assert json.loads(out)["subagents"][0]["claim"]["missing"] == 1
    else:
        assert "CLAIM" in out and "1 file" in out


def test_raw_status_keeps_the_actual_missing_path(tmp_path, capsys):
    target = str(tmp_path / "out" / "ledger.md")
    main_path, _sub = _returned(tmp_path, f"Write {target}")
    assert main(["status", str(main_path), "--raw", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["subagents"][0]["claim"]["missing"] == [target]
