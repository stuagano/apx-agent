"""The pull-request bead check, issue-state sync, the bd pin, and hive push retry."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


class _ShimBD(str):
    calls: list[str]


@pytest.fixture(autouse=True)
def hermetic_bd(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Point BD at a stub that records calls and fails, so no test reaches a real hive.

    The worktree has no .beads, so a bare `bd` resolves to the real
    ~/Documents/apx-agent database.
    """
    folder = tmp_path_factory.mktemp("bd-shim")
    log = folder / "calls.log"
    shim = folder / "bd"
    shim.write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\necho "bd shim: unexpected real bd call" >&2\nexit 97\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("BD", str(shim))
    recorder = _ShimBD(str(shim))
    recorder.calls = []
    yield recorder
    recorded = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    assert recorded == [], f"test called real bd: {recorded}"


BEADS_PY = ROOT / "scripts" / "beads" / "beads.py"
PIN = (ROOT / "scripts" / "beads" / "BD_VERSION").read_text(encoding="utf-8").strip()

_spec = importlib.util.spec_from_file_location("apx_beads", BEADS_PY)
assert _spec is not None and _spec.loader is not None
beads = importlib.util.module_from_spec(_spec)
sys.modules["apx_beads"] = beads
_spec.loader.exec_module(beads)


def test_pin_is_the_only_copy() -> None:
    assert PIN == "1.4.0-rc.4"
    banned = [
        ROOT / "scripts" / "beads" / "setup_bd.sh",
        ROOT / "scripts" / "beads" / "beads.py",
        ROOT / "AGENTS.md",
        ROOT / "README.md",
        ROOT / ".github" / "workflows" / "beads-issue.yml",
        ROOT / ".github" / "workflows" / "beads-pr.yml",
        ROOT / ".github" / "workflows" / "beads-merge.yml",
        ROOT / ".github" / "workflows" / "beads-sync.yml",
    ]
    for path in banned:
        assert PIN not in path.read_text(encoding="utf-8"), path.name
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "scripts/beads/BD_VERSION" in agents
    assert "bd update <id> --claim" in agents
    assert "Never delete a closed bead" in agents


def test_repo_name_is_not_a_bead() -> None:
    result = beads.evaluate_pr("fix apx-agent", "see apx-agent", "cursor/apx-agent-docs", [], "octocat")
    assert result.ok is False
    assert result.bead_ids == []


def test_branch_title_and_child_ids_count() -> None:
    by_branch = beads.evaluate_pr("fix", "", "wt/bead/issue/apx-om5", [], "octocat")
    assert by_branch.ok is True
    assert by_branch.bead_ids == ["apx-om5"]
    by_body = beads.evaluate_pr("fix", "closes apx-ije.2.", "cursor/work-3518", [], "octocat")
    assert by_body.bead_ids == ["apx-ije.2"]
    by_title = beads.evaluate_pr("apx-merge-slot", "", "cursor/work-3518", [], "octocat")
    assert by_title.bead_ids == ["apx-merge-slot"]


def test_exempt_author_and_label() -> None:
    for author in ("dependabot[bot]", "github-actions[bot]"):
        result = beads.evaluate_pr("chore(deps): bump", "", "dependabot/uv", [], author)
        assert result.ok is True
        assert result.bead_ids == []
    labeled = beads.evaluate_pr("docs", "", "cursor/typo-3518", ["beads:exempt"], "octocat")
    assert labeled.ok is True


GRADED = (
    "Fixes #12\n\n"
    "<!-- ticket-discipline:graded -->\n"
    "## Acceptance criteria (#12)\n"
    "2 met, 0 not met, 0 not tested\n"
    "- [x] a test pins the port error: **met** - python/tests/test_cli.py:10\n"
    "- [x] the doc names the flag: **met** - docs/a.md:3\n\n"
    "## Test plan\n- [ ] run the suite\n"
)


def test_closing_pr_needs_a_fully_met_graded_checklist() -> None:
    plain = beads.evaluate_pr("fix apx-om5", "Fixes #12", "cursor/x", [], "octocat")
    assert plain.ok is False
    assert "graded acceptance-criteria checklist" in plain.reason
    assert plain.bead_ids == ["apx-om5"]
    graded = beads.evaluate_pr("fix apx-om5", GRADED, "cursor/x", [], "octocat")
    assert graded.ok is True
    unmet = GRADED.replace("- [x] the doc names the flag", "- [ ] the doc names the flag")
    result = beads.evaluate_pr("fix apx-om5", unmet, "cursor/x", [], "octocat")
    assert result.ok is False
    assert "1 of 2 acceptance criteria are not marked met" in result.reason
    empty = beads.evaluate_pr("fix apx-om5", "Fixes #12\n\n## Acceptance criteria\nnone\n", "cursor/x", [], "octocat")
    assert empty.ok is False
    assert "no - [x] / - [ ] items" in empty.reason


def test_marker_alone_starts_the_checklist() -> None:
    body = "Closes #3\n<!-- ticket-discipline:graded -->\n- [x] done: **met** - a.py:1\n"
    assert beads.criteria_gap("t", body) == ""


def test_refs_exempt_and_bot_prs_skip_the_criteria_gate() -> None:
    refs = beads.evaluate_pr("fix apx-om5", "Refs #12", "cursor/x", [], "octocat")
    assert refs.ok is True
    labeled = beads.evaluate_pr("fix apx-om5", "Fixes #12", "cursor/x", ["beads:exempt"], "octocat")
    assert labeled.ok is True
    bot = beads.evaluate_pr("bump", "Fixes #12", "dependabot/uv", [], "dependabot[bot]")
    assert bot.ok is True


def test_issue_criteria_reads_the_criteria_or_verification_section() -> None:
    form = "### Context\n\nwhy\n\n### Verification\n\nA test shows X.\n- Y holds\n\n### Notes\n\nn/a\n"
    assert beads.issue_criteria(form) == "A test shows X.\n- Y holds"
    assert beads.issue_criteria("## Acceptance criteria\n- [ ] one\n- [ ] two\n") == "- [ ] one\n- [ ] two"
    assert beads.issue_criteria("### Verification\n\n_No response_\n") == ""
    assert beads.issue_criteria("no sections here") == ""


def test_issue_criteria_reads_a_done_when_section() -> None:
    body = "## Goal\n\nDo X.\n\n## Done when\n\n- X works\n- tests pass\n\n## Notes\n\nn/a\n"
    assert beads.issue_criteria(body) == "- X works\n- tests pass"
    both = "## Acceptance criteria\n- A wins\n\n## Done when\n- B loses\n"
    assert beads.issue_criteria(both) == "- A wins"


def test_close_still_sees_an_id_on_an_exempt_pr() -> None:
    ids = beads.referenced_bead_ids("chore apx-om5", "", "dependabot/uv")
    assert ids == ["apx-om5"]


def test_check_pr_cli_exit_codes(tmp_path: Path) -> None:
    body = tmp_path / "body.txt"
    body.write_text("no bead here\n", encoding="utf-8")
    missing = subprocess.run(
        [
            sys.executable,
            str(BEADS_PY),
            "check-pr",
            "--title",
            "fix",
            "--body-file",
            str(body),
            "--branch",
            "cursor/work-3518",
            "--author",
            "octocat",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert missing.returncode == 1
    present = subprocess.run(
        [
            sys.executable,
            str(BEADS_PY),
            "check-pr",
            "--title",
            "fix apx-om5",
            "--body-file",
            str(body),
            "--branch",
            "cursor/work-3518",
            "--author",
            "octocat",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert present.returncode == 0


def test_push_retries_then_succeeds() -> None:
    calls: list[list[str]] = []

    def execute(args: list[str]) -> beads.CmdResult:
        calls.append(args)
        if args[-1] == "push" and sum(1 for call in calls if call[-1] == "push") == 1:
            return beads.CmdResult(1, "", "rejected")
        return beads.CmdResult(0, "", "")

    pauses: list[int] = []
    beads.push_with_retry(execute, pauses.append)
    assert [call[-1] for call in calls] == ["push", "pull", "push"]
    assert pauses == [2]


def test_push_stops_after_the_attempt_budget() -> None:
    def execute(args: list[str]) -> beads.CmdResult:
        del args
        return beads.CmdResult(1, "", "rejected")

    with pytest.raises(SystemExit, match="bd dolt push failed"):
        beads.push_with_retry(execute, lambda _delay: None)


def test_plan_issue_sync_follows_github_state() -> None:
    assert beads.plan_issue_sync("open", None) == "create"
    assert beads.plan_issue_sync("OPEN", None) == "create"
    assert beads.plan_issue_sync("closed", None) == "skip"
    assert beads.plan_issue_sync("CLOSED", "open") == "close"
    assert beads.plan_issue_sync("closed", "in_progress") == "close"
    assert beads.plan_issue_sync("closed", "closed") == "unchanged"
    assert beads.plan_issue_sync("open", "closed") == "reopen"
    assert beads.plan_issue_sync("OPEN", "in_progress") == "unchanged"
    with pytest.raises(SystemExit, match="unsupported issue state"):
        beads.plan_issue_sync("reopened", "closed")


def test_issues_from_payload_normalizes_cli_state() -> None:
    rows = beads.issues_from_payload(
        [
            {
                "number": 3,
                "title": "closed upstream",
                "url": "https://github.com/stuagano/apx-agent/issues/3",
                "state": "CLOSED",
                "body": None,
            }
        ]
    )
    assert len(rows) == 1
    assert rows[0].state == "closed"
    assert rows[0].body == ""
    assert rows[0].url.endswith("/issues/3")


def test_pull_request_url_is_not_an_issue() -> None:
    with pytest.raises(SystemExit, match="issue url"):
        beads.issues_from_payload(
            [
                {
                    "number": 1,
                    "title": "a pull request",
                    "url": "https://github.com/stuagano/apx-agent/pull/1",
                    "state": "closed",
                }
            ]
        )


def _issue(number: int, state: str) -> beads.IssueSnapshot:
    return beads.IssueSnapshot(
        number,
        "title",
        "body",
        f"https://github.com/stuagano/apx-agent/issues/{number}",
        state,
    )


def test_closed_issue_force_closes_the_matching_bead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(beads, "issue_close_gate", lambda _cwd, _id: "already graded")
    monkeypatch.setattr(beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-om5", "status": "open"})
    seen: dict[str, str] = {}

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        seen["bead_id"] = bead_id
        seen["reason"] = reason
        seen["force"] = "true" if force else "false"
        seen["dry_run"] = "true" if dry_run else "false"
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    result = beads.apply_issue_sync(Path("."), _issue(12, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-om5", "closed")
    assert seen["bead_id"] == "apx-om5"
    assert seen["reason"] == "GitHub issue #12 is closed"
    assert seen["force"] == "true"
    assert seen["dry_run"] == "false"


def test_open_issue_reopens_a_closed_bead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-om5", "status": "closed"}
    )
    seen: dict[str, str] = {}

    def fake_reopen(_cwd: Path, bead_id: str, reason: str, *, dry_run: bool) -> str:
        del dry_run
        seen["bead_id"] = bead_id
        seen["reason"] = reason
        return "reopened"

    monkeypatch.setattr(beads, "reopen_bead", fake_reopen)
    result = beads.apply_issue_sync(Path("."), _issue(12, "open"), dry_run=False)
    assert result.outcome == "reopened"
    assert seen["reason"] == "GitHub issue #12 is open"


def test_open_issue_leaves_in_progress_and_skips_a_missing_closed_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beads, "issue_close_gate", lambda _cwd, _id: "already graded")
    monkeypatch.setattr(
        beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-om5", "status": "in_progress"}
    )

    def forbidden(*_args: str, **_kwargs: str) -> str:
        raise AssertionError("should not write")

    monkeypatch.setattr(beads, "close_bead", forbidden)
    monkeypatch.setattr(beads, "reopen_bead", forbidden)
    monkeypatch.setattr(beads, "create_bead", forbidden)
    open_result = beads.apply_issue_sync(Path("."), _issue(4, "open"), dry_run=False)
    assert open_result.outcome == "unchanged"
    monkeypatch.setattr(beads, "find_bead_row", lambda _cwd, _url: None)
    closed_result = beads.apply_issue_sync(Path("."), _issue(4, "closed"), dry_run=False)
    assert closed_result == beads.IssueSync("", "skipped")


def test_sync_open_rejects_a_missing_state_and_a_full_page(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    missing.write_text(
        '[{"number": 1, "title": "t", "url": "https://github.com/stuagano/apx-agent/issues/1"}]',
        encoding="utf-8",
    )
    no_state = subprocess.run(
        [sys.executable, str(BEADS_PY), "sync-open", "--issues-file", str(missing)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert no_state.returncode != 0
    assert "state" in no_state.stderr
    full = tmp_path / "full.json"
    full.write_text(
        '[{"number": 1, "title": "t", "url": "https://github.com/stuagano/apx-agent/issues/1", "state": "closed"}]',
        encoding="utf-8",
    )
    capped = subprocess.run(
        [
            sys.executable,
            str(BEADS_PY),
            "sync-open",
            "--issues-file",
            str(full),
            "--limit",
            "1",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert capped.returncode != 0
    assert "limit" in capped.stderr


def test_sync_issue_rejects_pull_requests_and_missing_args(tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    event.write_text(
        '{"action": "closed", "issue": {"number": 9, "title": "pr", "html_url": '
        '"https://github.com/stuagano/apx-agent/pull/9", "state": "closed", "pull_request": {}}}',
        encoding="utf-8",
    )
    rejected = subprocess.run(
        [sys.executable, str(BEADS_PY), "sync-issue", "--event", str(event)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rejected.returncode != 0
    assert "pull request" in rejected.stderr
    bare = subprocess.run(
        [sys.executable, str(BEADS_PY), "sync-issue"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert bare.returncode != 0
    assert "--state" in bare.stderr


def test_workflows_sync_issue_state_with_the_pinned_bd() -> None:
    issue = (ROOT / ".github" / "workflows" / "beads-issue.yml").read_text(encoding="utf-8")
    assert "types: [opened, closed, reopened]" in issue
    assert "group: beads-issue-${{ github.run_id }}" in issue
    assert "cancel-in-progress: false" in issue
    assert "bash scripts/beads/setup_bd.sh" in issue
    assert 'beads.py sync-issue --event "$GITHUB_EVENT_PATH"' in issue
    daily = (ROOT / ".github" / "workflows" / "beads-sync.yml").read_text(encoding="utf-8")
    assert "group: beads-sync-${{ github.run_id }}" in daily
    assert "cancel-in-progress: false" in daily
    assert "workflow_dispatch" in daily
    assert 'cron: "17 6 * * *"' in daily
    assert "bash scripts/beads/setup_bd.sh" in daily
    assert "--state all" in daily
    assert "number,title,body,url,state" in daily
    assert "beads.py sync-open --issues-file" in daily
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "external_ref is the issue URL" in agents
    assert "already closed or reopened" in agents


def test_merge_workflow_catches_token_squash_without_dropping_runs() -> None:
    merge = (ROOT / ".github" / "workflows" / "beads-merge.yml").read_text(encoding="utf-8")
    assert "pull_request_target:" not in merge
    assert "types: [closed]" in merge
    assert "workflow_dispatch" in merge
    assert 'cron: "14,29,44,59 * * * *"' in merge
    assert "group: beads-merge-${{ github.run_id }}" in merge
    assert "cancel-in-progress: false" in merge
    assert "issues: write" in merge
    assert "close-merged" in merge
    assert "--within-hours 12" in merge
    assert 'beads.py close-pr --event "$GITHUB_EVENT_PATH"' in merge
    assert "2026-11-23" not in merge
    assert "MERGE_CLOSE_SKIP" in merge


def test_ci_completion_dispatches_merge_followups() -> None:
    after = yaml.safe_load((ROOT / ".github" / "workflows" / "after-auto-merge.yml").read_text(encoding="utf-8"))
    assert after[True]["workflow_run"] == {"workflows": ["CI"], "types": ["completed"]}
    assert after["permissions"] == {"actions": "write", "pull-requests": "read"}
    job = after["jobs"]["dispatch"]
    assert "github.event.workflow_run.event == 'pull_request'" in job["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in job["if"]
    # GitHub empties pull_requests once the PR merges (#1288); never gate on it.
    assert "pull_requests" not in job["if"]
    script = job["steps"][0]["run"]
    assert "gh workflow run beads-merge.yml" in script
    assert "gh workflow run post-merge-ci.yml" in script
    assert "CLOSED)" in script
    for name in ("beads-merge.yml", "post-merge-ci.yml", "ci.yml"):
        dispatched = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
        assert "workflow_dispatch" in dispatched[True], name


_FAKE_GH = """#!/usr/bin/env bash
case "$1 $2" in
  "pr list")
    # Resolves only the #1287 head branch at its CI head_sha.
    case "$*" in
      *"--head stuart/memory-store-limit"*0878ccc53e12d449e1a574bae97cfa1e29a8a3c9*) echo 1287 ;;
    esac ;;
  "pr view") echo "PR $3" >> "$GH_LOG"; echo "$FAKE_STATE" ;;
  "workflow run") echo "dispatch $3" >> "$GH_LOG" ;;
esac
"""


@pytest.mark.parametrize(
    ("pr", "sha", "state", "expected"),
    [
        # #1287: auto-merge landed before workflow_run, so pull_requests was [].
        ("", "0878ccc53e12d449e1a574bae97cfa1e29a8a3c9", "MERGED",
         ["PR 1287", "dispatch beads-merge.yml", "dispatch post-merge-ci.yml"]),
        # #1285: the event arrived before the merge and carried the PR number.
        ("1285", "unused", "MERGED",
         ["PR 1285", "dispatch beads-merge.yml", "dispatch post-merge-ci.yml"]),
        ("", "0878ccc53e12d449e1a574bae97cfa1e29a8a3c9", "CLOSED", ["PR 1287"]),
        ("", "0000000000000000000000000000000000000000", "MERGED", []),
    ],
)
def test_after_auto_merge_resolves_pr_when_pull_requests_is_empty(
    tmp_path: Path, pr: str, sha: str, state: str, expected: list[str]
) -> None:
    after = yaml.safe_load((ROOT / ".github" / "workflows" / "after-auto-merge.yml").read_text(encoding="utf-8"))
    script = after["jobs"]["dispatch"]["steps"][0]["run"]
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    log = tmp_path / "gh.log"
    log.touch()
    env = {
        "PATH": f"{gh.parent}:/usr/bin:/bin",
        "GH_LOG": str(log),
        "FAKE_STATE": state,
        "GITHUB_REPOSITORY": "stuagano/apx-agent",
        "PR": pr,
        "HEAD_BRANCH": "stuart/memory-store-limit",
        "HEAD_SHA": sha,
    }
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert log.read_text(encoding="utf-8").splitlines() == expected


def test_closing_keywords_find_issue_numbers() -> None:
    assert beads.closing_issue_numbers("Fixes #1233\n") == [1233]
    assert beads.closing_issue_numbers("Closes #1237.") == [1237]
    assert beads.closing_issue_numbers("Resolves: #4 and closes #5") == [4, 5]
    assert beads.closing_issue_numbers("Fixes #1\nfixes #1") == [1]
    assert beads.closing_issue_numbers(
        "Fixes https://github.com/stuagano/apx-agent/issues/1233"
    ) == [1233]
    assert beads.closing_issue_numbers("fixed in #12") == []
    assert beads.closing_issue_numbers("see #9 and apx-om5") == []
    assert beads.closing_issue_numbers("prefixFixes #3") == []
    assert beads.closing_issue_numbers("CLOSED #6") == [6]
    assert beads.closing_issue_numbers("fix: #7") == [7]
    assert beads.closing_issue_numbers("Resolved: #8") == [8]
    assert beads.closing_issue_numbers("Refs #10") == []
    assert beads.closing_issue_numbers("Related to #11") == []
    assert beads.closing_issue_numbers("#12") == []


def test_only_intake_hold_gates_force_a_merge_close() -> None:
    gate = {
        "issue_type": "gate",
        "status": "open",
        "dependency_type": "blocks",
        "description": "Ad-hoc gate blocking apx-n0o\n\nReason: intake-hold: external report, never work",
    }
    closed_gate = {
        "issue_type": "gate",
        "status": "closed",
        "dependency_type": "blocks",
        "description": "Reason: intake-hold: external report, never work",
    }
    tracked = {
        "issue_type": "task",
        "status": "open",
        "dependency_type": "tracks",
        "description": "Reason: intake-hold: external report, never work",
    }
    task = {
        "issue_type": "task",
        "status": "open",
        "dependency_type": "blocks",
        "description": "still open work",
    }
    assert beads.only_intake_hold_blockers([gate, tracked, closed_gate]) is True
    assert beads.only_intake_hold_blockers([gate, task]) is False
    assert beads.only_intake_hold_blockers([tracked]) is False
    assert beads.only_intake_hold_blockers([]) is False


def test_merge_close_force_reads_show_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _bead_id: {
            "status": "open",
            "dependencies": [
                {
                    "id": "apx-abl",
                    "issue_type": "gate",
                    "status": "open",
                    "dependency_type": "blocks",
                    "description": "Reason: intake-hold: external report, never work",
                }
            ],
        },
    )
    assert beads.merge_close_force(Path("."), "apx-n0o") is True


def test_merge_close_force_overrides_an_assignee_without_open_blockers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "apx-none": {"status": "open", "assignee": "someone"},
        "apx-closed": {
            "status": "open",
            "assignee": "someone",
            "dependencies": [{"id": "apx-q7f", "status": "closed", "dependency_type": "blocks"}],
        },
        "apx-task": {
            "status": "open",
            "dependencies": [
                {
                    "id": "apx-abl",
                    "issue_type": "task",
                    "status": "open",
                    "dependency_type": "blocks",
                    "description": "still open work",
                }
            ],
        },
    }
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, bead_id: rows[bead_id])
    assert beads.merge_close_force(Path("."), "apx-none") is True
    assert beads.merge_close_force(Path("."), "apx-closed") is True
    assert beads.merge_close_force(Path("."), "apx-task") is False


def test_close_pull_request_reports_failures_and_keeps_going(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/1"):
            return "apx-bad"
        if url.endswith("/issues/2"):
            return "apx-good"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del reason, dry_run, force
        if bead_id == "apx-bad":
            raise SystemExit("bd --sandbox close failed: assignee guard")
        return "closed"

    def fake_issue(_repository: str, number: int, _note: str) -> str:
        if number == 1:
            raise SystemExit("gh issue close failed: not found")
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    monkeypatch.setattr(beads, "close_linked_issue", fake_issue)
    pr = beads.PrSnapshot(9, "Fix the pair", "Fixes #1\nFixes #2", "cursor/x")
    result = beads.close_pull_request(Path("."), pr, "o/r", "Merged PR #9", dry_run=False)
    assert result == beads.PrClose(changed=True, failed=True)
    out = capsys.readouterr().out
    assert "apx-bad failed: bd --sandbox close failed: assignee guard" in out
    assert "apx-good closed" in out
    assert "#1 failed: gh issue close failed: not found" in out
    assert "issue #2 closed" in out


def test_finish_closes_pushes_what_closed_then_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    pushed: list[bool] = []
    monkeypatch.setattr(beads, "push_with_retry", lambda _execute, _sleep: pushed.append(True))
    failed = beads.PrClose(changed=True, failed=True)
    assert beads._finish_closes(Path("."), failed, dry_run=False, no_push=False) == 1
    assert pushed == [True]
    clean = beads.PrClose(changed=False, failed=False)
    assert beads._finish_closes(Path("."), clean, dry_run=False, no_push=False) == 0
    assert pushed == [True]


def test_close_merged_exits_one_when_a_bead_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    path = tmp_path / "prs.json"
    path.write_text(
        '[{"number": 1, "title": "bad", "body": "Fixes #1", "headRefName": "a", "mergedAt": null},'
        ' {"number": 2, "title": "good", "body": "Fixes #2", "headRefName": "b", "mergedAt": null}]',
        encoding="utf-8",
    )

    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/1"):
            return "apx-bad"
        if url.endswith("/issues/2"):
            return "apx-good"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "close_linked_issue", lambda _repo, _number, _note: "closed")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)
    closed: list[str] = []

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del reason, dry_run, force
        if bead_id == "apx-bad":
            raise SystemExit("bd --sandbox close failed")
        closed.append(bead_id)
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    pushed: list[bool] = []
    monkeypatch.setattr(beads, "push_with_retry", lambda _execute, _sleep: pushed.append(True))
    code = beads.main(["close-merged", "--prs-file", str(path), "--within-hours", "0"])
    assert code == 1
    assert closed == ["apx-good"]
    assert pushed == [True]


def test_close_pr_exit_code_follows_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    body = tmp_path / "body.txt"
    body.write_text("Fixes #1\n", encoding="utf-8")

    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/1"):
            return "apx-bad"
        if url.endswith("/issues/2"):
            return "apx-good"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "close_linked_issue", lambda _repo, _number, _note: "closed")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del reason, dry_run, force
        if bead_id == "apx-bad":
            raise SystemExit("bd --sandbox close failed")
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    pushed: list[bool] = []
    monkeypatch.setattr(beads, "push_with_retry", lambda _execute, _sleep: pushed.append(True))
    argv = [
        "close-pr",
        "--title",
        "Fixes #2",
        "--body-file",
        str(body),
        "--branch",
        "cursor/x",
        "--author",
        "octocat",
    ]
    assert beads.main(argv) == 1
    assert pushed == [True]
    body.write_text("plain body\n", encoding="utf-8")
    assert beads.main(argv) == 0
    assert pushed == [True, True]


def test_ensure_database_locks_down_the_hive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def fake_run(args: list[str], *, cwd: Path, check: bool) -> beads.CmdResult:
        del check
        assert args[1] == "bootstrap"
        (cwd / ".beads").mkdir(mode=0o755)
        return beads.CmdResult(0, "", "")

    monkeypatch.setattr(beads, "_run", fake_run)
    beads.ensure_database(tmp_path)
    assert (tmp_path / ".beads").stat().st_mode & 0o777 == 0o700


def test_close_pull_request_forces_an_intake_hold_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    monkeypatch.setattr(beads, "find_bead", lambda _cwd, _url: "apx-n0o")
    monkeypatch.setattr(beads, "close_linked_issue", lambda _repo, _number, _note: "closed")
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)
    seen: dict[str, bool] = {}

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del bead_id, reason, dry_run
        seen["force"] = force
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    pr = beads.PrSnapshot(
        1234,
        "Move eval assets",
        "Fixes #4321\napx-n0o",
        "cursor/apx-n0o-eval-judge-assets-bdd3",
    )
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1234", dry_run=False
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert seen["force"] is True


def test_blocking_ids_keep_open_block_edges() -> None:
    row = {
        "dependencies": [
            {"id": "apx-abl", "status": "open", "dependency_type": "blocks"},
            {"id": "apx-q7f", "status": "closed", "dependency_type": "blocks"},
            {"id": "apx-tracks", "status": "open", "dependency_type": "tracks"},
        ]
    }
    assert beads.blocking_ids(row) == ["apx-abl"]
    assert beads.blocking_ids({}) == []


def test_force_close_logs_the_blocker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _bead_id: {
            "status": "open",
            "dependencies": [
                {"id": "apx-abl", "status": "open", "dependency_type": "blocks"},
                {"id": "apx-q7f", "status": "closed", "dependency_type": "blocks"},
            ],
        },
    )

    def fake_run(args: list[str], *, cwd: Path, check: bool) -> beads.CmdResult:
        del cwd, check
        assert args[-1] == "--force"
        return beads.CmdResult(0, "", "")

    monkeypatch.setattr(beads, "_run", fake_run)
    outcome = beads.close_bead(Path("."), "apx-n0o", "Merged PR #1234", dry_run=False, force=True)
    assert outcome == "closed"
    logged = capsys.readouterr().out
    assert "apx-n0o is blocked by [apx-abl]; closing with --force" in logged
    assert "apx-q7f" not in logged


def test_fixes_keyword_closes_the_issue_bead_when_the_title_has_no_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/1233"):
            return "apx-pry"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: False)
    seen: dict[str, str | bool] = {}

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        seen["bead_id"] = bead_id
        seen["reason"] = reason
        seen["force"] = force
        seen["dry_run"] = dry_run
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    notes: list[tuple[str, int, str]] = []

    def fake_issue(repository: str, number: int, note: str) -> str:
        notes.append((repository, number, note))
        return "closed"

    monkeypatch.setattr(beads, "close_linked_issue", fake_issue)
    pr = beads.PrSnapshot(
        1242,
        "Seed deploy-time app: constants from app_state (#1233)",
        "Fixes #1233\n",
        "cursor/app-state-constants-1610",
    )
    result = beads.close_pull_request(
        Path("."),
        pr,
        "stuagano/apx-agent",
        "Merged PR #1242",
        dry_run=False,
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert seen["bead_id"] == "apx-pry"
    assert seen["force"] is False
    assert seen["reason"] == "Merged PR #1242"
    assert notes == [
        (
            "stuagano/apx-agent",
            1233,
            "Closed by merged PR #1242: Seed deploy-time app: constants from app_state (#1233)",
        )
    ]


def test_merge_close_ignores_a_refs_only_pull_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs #N plus a Bead: line for that issue's bead closes nothing."""

    def forbidden(*_args: str, **_kwargs: str) -> str:
        raise AssertionError("a Refs-only pull request closes nothing")

    monkeypatch.setattr(beads, "find_bead", lambda _cwd, _url: "apx-49x")
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"status": "open", "external_ref": "https://github.com/stuagano/apx-agent/issues/855"},
    )
    monkeypatch.setattr(beads, "close_bead", forbidden)
    monkeypatch.setattr(beads, "close_linked_issue", forbidden)
    pr = beads.PrSnapshot(
        1353,
        "Record the denied and App-startup runs for #855",
        "Refs #855\n\nBead: apx-49x\n",
        "stuart/record-runs",
    )
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1353", dry_run=False
    )
    assert result == beads.PrClose(changed=False, failed=False)


def test_merge_close_closes_the_bead_of_a_closes_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    """Closes #N closes the bead whose external_ref is issue N."""

    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/300"):
            return "apx-aaa"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)
    closed: list[str] = []

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del reason, dry_run, force
        closed.append(bead_id)
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    issues: list[int] = []

    def fake_issue(_repository: str, number: int, _note: str) -> str:
        issues.append(number)
        return "closed"

    monkeypatch.setattr(beads, "close_linked_issue", fake_issue)
    pr = beads.PrSnapshot(1400, "Do the work", "Closes #300\n\nBead: apx-aaa\n", "cursor/work")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1400", dry_run=False
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert closed == ["apx-aaa"]
    assert issues == [300]


def test_merge_close_handles_refs_and_closes_per_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {
            "status": "open",
            "external_ref": "https://github.com/stuagano/apx-agent/issues/400",
        },
    )
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    """Closes #A plus Refs #B closes only the bead and issue of A."""

    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/300"):
            return "apx-aaa"
        if url.endswith("/issues/400"):
            return "apx-bbb"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: True)
    closed: list[str] = []

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        del reason, dry_run, force
        closed.append(bead_id)
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    issues: list[int] = []

    def fake_issue(_repository: str, number: int, _note: str) -> str:
        issues.append(number)
        return "closed"

    monkeypatch.setattr(beads, "close_linked_issue", fake_issue)
    pr = beads.PrSnapshot(
        1401,
        "Mixed references",
        "Closes #300\nRefs #400\n\nBead: apx-bbb\n",
        "cursor/mixed",
    )
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1401", dry_run=False
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert closed == ["apx-aaa"]
    assert issues == [300]


def test_close_pr_with_only_a_bead_mention_closes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    body = tmp_path / "body.txt"
    body.write_text("Refs #855\n", encoding="utf-8")

    def forbidden(*_args: str, **_kwargs: str) -> None:
        raise AssertionError("no closing keyword means no hive or close calls")

    monkeypatch.setattr(beads, "ensure_database", forbidden)
    monkeypatch.setattr(beads, "close_bead", forbidden)
    code = beads.main(
        [
            "close-pr",
            "--title",
            "Record the evidence runs apx-49x",
            "--body-file",
            str(body),
            "--branch",
            "stuart/apx-49x-evidence",
            "--author",
            "octocat",
        ]
    )
    assert code == 0
    assert "nothing to close" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Issue-less beads named on a `Bead: <id>` line
# ---------------------------------------------------------------------------

_TWO_CRITERIA = "- [ ] Behavior: the widget saves\n- [ ] New unit tests cover the widget\n"

_BEAD_ONLY_BODY = (
    "Verifies the graded close gate for issue-less beads.\n\n"
    "## Acceptance criteria\n"
    "- [x] Behavior: the widget saves\n"
    "- [x] New unit tests cover the widget\n\n"
    "Bead: apx-x9x\n"
)


def _issueless_hive(monkeypatch: pytest.MonkeyPatch, criteria: str) -> dict[str, list]:
    """An in-memory hive row for one issue-less bead, with bd calls recorded.

    comment_bead_text feeds bead_comments, so comment_once's marker check and
    the merge gate run for real against the fake hive.
    """
    state = {"status": "open", "acceptance_criteria": criteria, "external_ref": ""}
    calls: dict[str, list] = {"comments": [], "updates": [], "closes": []}
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: dict(state))
    monkeypatch.setattr(beads, "bead_comments", lambda _cwd, _id: list(calls["comments"]))
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _id: True)
    monkeypatch.setattr(beads, "find_bead", lambda _cwd, _url: None)

    def fake_comment(_cwd: Path, _bead_id: str, text: str) -> None:
        calls["comments"].append(text)

    def fake_run(args: list[str], *, cwd: Path, check: bool) -> beads.CmdResult:
        del cwd, check
        if "--acceptance" in args:
            value = args[args.index("--acceptance") + 1]
            calls["updates"].append(value)
            state["acceptance_criteria"] = value
        elif len(args) > 3 and args[2] == "close":
            calls["closes"].append(args[3])
            state["status"] = "closed"
        return beads.CmdResult(0, "", "")

    monkeypatch.setattr(beads, "comment_bead_text", fake_comment)
    monkeypatch.setattr(beads, "_run", fake_run)
    return calls


def _close_pr_argv(body_path: Path) -> list[str]:
    return [
        "close-pr",
        "--title",
        "Verify the graded close",
        "--body-file",
        str(body_path),
        "--branch",
        "cursor/x",
        "--author",
        "octocat",
    ]


def test_bead_line_pr_closes_an_issueless_bead(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    calls = _issueless_hive(monkeypatch, _TWO_CRITERIA)
    pushed: list[bool] = []
    monkeypatch.setattr(beads, "push_with_retry", lambda _execute, _sleep: pushed.append(True))
    body = tmp_path / "body.txt"
    body.write_text(_BEAD_ONLY_BODY, encoding="utf-8")
    assert beads.main(_close_pr_argv(body)) == 0
    assert calls["closes"] == ["apx-x9x"]
    assert len(calls["comments"]) == 1
    assert beads.GRADED_COMMENT_MARKER in calls["comments"][0]
    assert calls["updates"] == [
        "- [x] Behavior: the widget saves\n- [x] New unit tests cover the widget\n"
    ]
    assert pushed == [True]


@pytest.mark.parametrize(
    ("criteria", "body"),
    [
        (
            _TWO_CRITERIA,
            _BEAD_ONLY_BODY.replace("- [x] New unit tests", "- [ ] New unit tests"),
        ),
        (_TWO_CRITERIA + "- [ ] CHANGELOG updated\n", _BEAD_ONLY_BODY),
    ],
)
def test_bead_line_pr_holds_an_issueless_bead(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    criteria: str,
    body: str,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    calls = _issueless_hive(monkeypatch, criteria)
    body_path = tmp_path / "body.txt"
    body_path.write_text(body, encoding="utf-8")
    assert beads.main(_close_pr_argv(body_path)) == 0
    assert calls["closes"] == []
    assert calls["updates"] == []
    assert len(calls["comments"]) == 1
    assert beads.HELD_COMMENT_MARKER in calls["comments"][0]
    assert "apx-x9x held open" in capsys.readouterr().out


def test_bead_line_pr_merge_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    calls = _issueless_hive(monkeypatch, _TWO_CRITERIA)
    monkeypatch.setattr(beads, "push_with_retry", lambda _execute, _sleep: None)
    body = tmp_path / "body.txt"
    body.write_text(_BEAD_ONLY_BODY, encoding="utf-8")
    argv = _close_pr_argv(body)
    assert beads.main(argv) == 0
    assert calls["closes"] == ["apx-x9x"]
    first = (list(calls["closes"]), list(calls["comments"]), list(calls["updates"]))
    assert beads.main(argv) == 0
    assert (list(calls["closes"]), list(calls["comments"]), list(calls["updates"])) == first


def test_bead_reachable_by_issue_and_bead_line_is_graded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _gate_env(monkeypatch, _TWO_CRITERIA)
    pr = beads.PrSnapshot(
        1402,
        "Do the work",
        "Fixes #300\n\n## Acceptance criteria\n"
        "- [x] Behavior: the widget saves\n"
        "- [x] New unit tests cover the widget\n\nBead: apx-aaa\n",
        "cursor/work",
    )
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1402", dry_run=False
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert calls["closed"] == ["apx-aaa"]
    assert calls["issues"] == [300]
    assert len(calls["comments"]) == 1
    assert len([args for args in calls["updates"] if "--acceptance" in args]) == 1


def test_bead_line_bead_with_a_linked_issue_follows_the_issue(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"status": "open", "external_ref": "https://github.com/o/r/issues/400"},
    )

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a Bead:-named bead with a linked issue is not graded or closed")

    monkeypatch.setattr(beads, "apply_merge_gate", forbidden)
    monkeypatch.setattr(beads, "close_bead", forbidden)
    pr = beads.PrSnapshot(1403, "Follow the issue", "Refs #400\n\nBead: apx-bbb\n", "cursor/x")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1403", dry_run=False
    )
    assert result == beads.PrClose(changed=False, failed=False)
    assert "apx-bbb has a linked issue" in capsys.readouterr().out


def test_bead_line_unknown_id_is_logged_and_skipped(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def missing(_cwd: Path, bead_id: str) -> dict[str, Any]:
        raise SystemExit(f"bead {bead_id} was not found")

    monkeypatch.setattr(beads, "show_bead", missing)
    pr = beads.PrSnapshot(1404, "Unknown id", "Bead: apx-zzz\n", "cursor/x")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1404", dry_run=False
    )
    assert result == beads.PrClose(changed=False, failed=False)
    assert "apx-zzz is not on the hive; skipping the Bead: line" in capsys.readouterr().out


def test_bead_line_merge_respects_the_skip_list(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _issueless_hive(monkeypatch, _TWO_CRITERIA)
    monkeypatch.setattr(beads, "MERGE_CLOSE_SKIP", frozenset({(1405, "apx-x9x")}))
    pr = beads.PrSnapshot(1405, "Skip pair", _BEAD_ONLY_BODY, "cursor/x")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1405", dry_run=False
    )
    assert result == beads.PrClose(changed=False, failed=False)
    assert calls["closes"] == []
    assert calls["comments"] == []


def test_checklist_count_gap_grades_a_bead_line_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _BEAD_ONLY_BODY
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA + "- [ ] CHANGELOG updated\n"},
    )
    gap = beads.checklist_count_gap(Path("."), "o/r", "Do the work", body)
    assert "2 item(s) but bead apx-x9x has 3" in gap
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA})
    unchecked = body.replace("- [x] New unit tests", "- [ ] New unit tests")
    gap = beads.checklist_count_gap(Path("."), "o/r", "Do the work", unchecked)
    assert "1 of 2 checklist item(s) for bead apx-x9x are not checked" in gap
    gap = beads.checklist_count_gap(Path("."), "o/r", "Do the work", "Bead: apx-x9x\n")
    assert "closes only with a graded acceptance-criteria checklist" in gap
    assert beads.checklist_count_gap(Path("."), "o/r", "Do the work", body) == ""
    linked = {"acceptance_criteria": _TWO_CRITERIA, "external_ref": "https://github.com/o/r/issues/4"}

    def missing(_cwd: Path, bead_id: str) -> dict[str, Any]:
        raise SystemExit(f"bead {bead_id} was not found")

    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: linked)
    assert beads.checklist_count_gap(Path("."), "o/r", "Do the work", "Bead: apx-bbb\n") == ""
    monkeypatch.setattr(beads, "show_bead", missing)
    assert beads.checklist_count_gap(Path("."), "o/r", "Do the work", "Bead: apx-zzz\n") == ""


def test_check_pr_fails_a_bead_line_pr_with_a_short_checklist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "stuagano/apx-agent")
    monkeypatch.setattr(beads, "ensure_database", lambda _cwd: None)
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA + "- [ ] CHANGELOG updated\n"},
    )
    body = tmp_path / "body.txt"
    body.write_text(_BEAD_ONLY_BODY, encoding="utf-8")
    argv = [
        "check-pr",
        "--title",
        "Do the work",
        "--body-file",
        str(body),
        "--branch",
        "cursor/x",
        "--author",
        "octocat",
    ]
    assert beads.main(argv) == 1
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA})
    assert beads.main(argv) == 0


def test_select_recent_prs_drops_merges_outside_the_window() -> None:
    now = datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)
    rows = beads.select_recent_prs(
        [
            {
                "number": 1247,
                "title": "after the floor",
                "body": "Fixes #1",
                "headRefName": "cursor/after-the-floor",
                "mergedAt": "2026-11-23T17:51:00Z",
            },
            {
                "number": 1246,
                "title": "floor explanation",
                "body": "names the #911 work",
                "headRefName": "cursor/beads-reconcile-f7e5",
                "mergedAt": "2026-11-23T17:49:08Z",
            },
            {
                "number": 1242,
                "title": "Seed app_state",
                "body": "Fixes #1233",
                "headRefName": "cursor/app-state-constants-1610",
                "mergedAt": "2026-11-23T17:16:53Z",
            },
            {
                "number": 1230,
                "title": "caller identity",
                "body": None,
                "headRefName": "cursor/apx-gar-caller-identity-blocker-50f5",
                "mergedAt": "2026-11-23T02:59:53Z",
            },
            {
                "number": 1236,
                "title": "docs: name the UI step",
                "body": "Refs #911\napx-e0i",
                "headRefName": "cursor/unity-gateway-guardrail-docs-8a76",
                "mergedAt": "2026-11-23T16:49:41Z",
            },
        ],
        within_hours=12,
        now=now,
    )
    assert [pr.number for pr in rows] == [1247, 1246, 1242, 1236]
    assert rows[0].body == "Fixes #1"
    later = beads.select_recent_prs(
        [
            {
                "number": 1300,
                "title": "later work",
                "body": "",
                "headRefName": "cursor/later-work",
                "mergedAt": "2026-11-24T02:00:00Z",
            },
            {
                "number": 1299,
                "title": "just outside",
                "body": "",
                "headRefName": "cursor/just-outside",
                "mergedAt": "2026-11-23T23:30:00Z",
            },
        ],
        within_hours=12,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
    )
    assert [pr.number for pr in later] == [1300]
    with pytest.raises(SystemExit, match="within-hours"):
        beads.select_recent_prs([], within_hours=-1, now=now)


@pytest.mark.parametrize("within_hours", [0, 12])
def test_skip_list_keeps_the_911_bead_open_under_any_window(
    monkeypatch: pytest.MonkeyPatch, within_hours: int
) -> None:
    # These cases predate the close gate; let every checklist pass it.
    monkeypatch.setattr(beads, "show_bead", lambda _cwd, _id: {"status": "open"})
    monkeypatch.setattr(
        beads, "apply_merge_gate", lambda _cwd, _id, _pr, *, dry_run: beads.MergeGateOutcome(True, False)
    )
    def fake_find(_cwd: Path, url: str) -> str | None:
        if url.endswith("/issues/1250"):
            return "apx-n0r"
        if url.endswith("/issues/1246"):
            return "apx-9rz"
        if url.endswith("/issues/911"):
            return "apx-e0i"
        return None

    monkeypatch.setattr(beads, "find_bead", fake_find)
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _bead_id: False)
    monkeypatch.setattr(beads, "close_linked_issue", lambda _repo, _number, _note: "closed")
    closed: list[tuple[str, str]] = []

    def fake_close(
        _cwd: Path,
        bead_id: str,
        reason: str,
        *,
        dry_run: bool,
        force: bool = False,
    ) -> str:
        closed.append((bead_id, reason))
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    payload = [
        {
            "number": 1250,
            "title": "Normal work (apx-n0r)",
            "body": "Closes #1250",
            "headRefName": "cursor/normal-work",
            "mergedAt": "2026-11-24T11:00:00Z",
        },
        {
            "number": 1246,
            "title": "Force-close a merged bead only when intake-hold gates are the blockers (apx-9rz)",
            "body": "Closes #1246\n`#1236` names `apx-e0i` as a docs reference",
            "headRefName": "cursor/beads-reconcile-f7e5",
            "mergedAt": "2026-11-24T10:00:00Z",
        },
        {
            "number": 1236,
            "title": "docs: name the UI step for Unity Gateway external guardrails",
            "body": "Closes #911\napx-e0i",
            "headRefName": "cursor/unity-gateway-guardrail-docs-8a76",
            "mergedAt": "2026-11-24T09:00:00Z",
        },
    ]
    prs = beads.select_recent_prs(
        payload,
        within_hours=within_hours,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
    )
    assert [pr.number for pr in prs] == [1250, 1246, 1236]
    results = [
        beads.close_pull_request(Path("."), pr, "stuagano/apx-agent", f"Merged PR #{pr.number}", dry_run=False)
        for pr in prs
    ]
    assert [result.changed for result in results] == [True, True, False]
    assert closed == [("apx-n0r", "Merged PR #1250"), ("apx-9rz", "Merged PR #1246")]
    other = beads.PrSnapshot(1251, "Finish the guardrail (apx-e0i)", "Closes #911", "cursor/finish")
    assert beads.close_pull_request(Path("."), other, "stuagano/apx-agent", "Merged PR #1251", dry_run=False).changed
    assert closed[-1] == ("apx-e0i", "Merged PR #1251")


def test_close_merged_ignores_pull_requests_outside_the_window(tmp_path: Path) -> None:
    path = tmp_path / "prs.json"
    path.write_text(
        '[{"number": 1230, "title": "caller identity", "body": "", '
        '"headRefName": "cursor/apx-gar-caller-identity-blocker-50f5", '
        '"mergedAt": "2020-01-01T00:00:00Z"}]',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(BEADS_PY),
            "close-merged",
            "--prs-file",
            str(path),
            "--within-hours",
            "12",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "no merged pull requests in the window" in proc.stdout


# ---------------------------------------------------------------------------
# Close gate
# ---------------------------------------------------------------------------

_GRADED_BODY = (
    "Fixes #300\n\n## Acceptance criteria\n"
    "- [x] Behavior: the widget saves\n"
    "- [x] New unit tests cover the widget\n"
)


def _gate_env(monkeypatch: pytest.MonkeyPatch, criteria: str) -> dict[str, list]:
    calls: dict[str, list] = {"closed": [], "issues": [], "comments": [], "updates": []}
    monkeypatch.setattr(beads, "find_bead", lambda _cwd, _url: "apx-aaa")
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"status": "open", "acceptance_criteria": criteria},
    )
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _id: True)
    monkeypatch.setattr(beads, "bead_comments", lambda _cwd, _id: [])

    def fake_close(
        _cwd: Path, bead_id: str, _reason: str, *, dry_run: bool, force: bool = False
    ) -> str:
        del dry_run, force
        calls["closed"].append(bead_id)
        return "closed"

    def fake_issue(_repo: str, number: int, _note: str) -> str:
        calls["issues"].append(number)
        return "closed"

    def fake_run(args: list[str], *, cwd: Path, check: bool) -> beads.CmdResult:
        del cwd, check
        calls["updates"].append(args)
        return beads.CmdResult(0, "", "")

    monkeypatch.setattr(beads, "close_bead", fake_close)
    monkeypatch.setattr(beads, "close_linked_issue", fake_issue)
    monkeypatch.setattr(
        beads,
        "comment_bead_text",
        lambda _cwd, bead_id, text: calls["comments"].append((bead_id, text)),
    )
    monkeypatch.setattr(beads, "_run", fake_run)
    return calls


def test_merge_gate_closes_and_ticks_a_fully_graded_bead(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gate_env(monkeypatch, _TWO_CRITERIA)
    pr = beads.PrSnapshot(1400, "Do the work", _GRADED_BODY, "cursor/work")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1400", dry_run=False
    )
    assert result == beads.PrClose(changed=True, failed=False)
    assert calls["closed"] == ["apx-aaa"]
    assert calls["issues"] == [300]
    updates = [args for args in calls["updates"] if "--acceptance" in args]
    assert len(updates) == 1
    assert updates[0][updates[0].index("--acceptance") + 1] == (
        "- [x] Behavior: the widget saves\n- [x] New unit tests cover the widget\n"
    )
    assert len(calls["comments"]) == 1
    assert beads.GRADED_COMMENT_MARKER in calls["comments"][0][1]


def test_merge_gate_holds_a_bead_when_the_checklist_is_unchecked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _gate_env(monkeypatch, _TWO_CRITERIA)
    body = _GRADED_BODY.replace("- [x] New unit", "- [ ] New unit")
    pr = beads.PrSnapshot(1400, "Do the work", body, "cursor/work")
    result = beads.close_pull_request(
        Path("."), pr, "stuagano/apx-agent", "Merged PR #1400", dry_run=False
    )
    assert calls["closed"] == []
    assert calls["issues"] == []
    assert result.changed is True
    assert len(calls["comments"]) == 1
    assert beads.HELD_COMMENT_MARKER in calls["comments"][0][1]
    assert "not checked" in calls["comments"][0][1]
    out = capsys.readouterr().out
    assert "apx-aaa held open" in out
    assert "issue #300 left open" in out


def test_merge_gate_holds_a_bead_when_the_checklist_is_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _gate_env(monkeypatch, _TWO_CRITERIA + "- [ ] CHANGELOG updated\n")
    pr = beads.PrSnapshot(1400, "Do the work", _GRADED_BODY, "cursor/work")
    beads.close_pull_request(Path("."), pr, "stuagano/apx-agent", "Merged PR #1400", dry_run=False)
    assert calls["closed"] == []
    assert calls["issues"] == []
    assert "2 item(s) but the bead has 3" in calls["comments"][0][1]


def test_merge_gate_holds_a_bead_with_no_checklist(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gate_env(monkeypatch, _TWO_CRITERIA)
    pr = beads.PrSnapshot(1400, "Do the work", "Closes #300\n", "cursor/work")
    beads.close_pull_request(Path("."), pr, "stuagano/apx-agent", "Merged PR #1400", dry_run=False)
    assert calls["closed"] == []
    assert calls["issues"] == []
    assert "no graded acceptance-criteria checklist" in calls["comments"][0][1]


def _issue_gate_env(monkeypatch: pytest.MonkeyPatch, graded: bool, link: str) -> list[str]:
    monkeypatch.setattr(
        beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-om5", "status": "open"}
    )
    monkeypatch.setattr(
        beads, "show_bead", lambda _cwd, _id: {"status": "open", "acceptance_criteria": ""}
    )
    monkeypatch.setattr(beads, "bead_is_graded", lambda _cwd, _id, _row: graded)
    monkeypatch.setattr(beads, "duplicate_or_superseding_link", lambda _cwd, _id: link)
    monkeypatch.setattr(beads, "bead_comments", lambda _cwd, _id: [])
    monkeypatch.setattr(beads, "comment_bead_text", lambda _cwd, _id, _text: None)
    closed: list[str] = []

    def fake_close(
        _cwd: Path, bead_id: str, _reason: str, *, dry_run: bool, force: bool = False
    ) -> str:
        del dry_run, force
        closed.append(bead_id)
        return "closed"

    monkeypatch.setattr(beads, "close_bead", fake_close)
    return closed


def test_issue_close_closes_a_graded_bead(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = _issue_gate_env(monkeypatch, graded=True, link="")
    result = beads.apply_issue_sync(Path("."), _issue(12, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-om5", "closed")
    assert closed == ["apx-om5"]


def test_issue_close_closes_a_bead_with_a_superseding_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = _issue_gate_env(monkeypatch, graded=False, link="apx-new (supersedes)")
    result = beads.apply_issue_sync(Path("."), _issue(12, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-om5", "closed")
    assert closed == ["apx-om5"]


def test_issue_close_holds_an_ungraded_bead_without_a_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = _issue_gate_env(monkeypatch, graded=False, link="")
    posted: list[str] = []
    monkeypatch.setattr(beads, "comment_bead_text", lambda _cwd, _id, text: posted.append(text))
    result = beads.apply_issue_sync(Path("."), _issue(12, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-om5", "held")
    assert closed == []
    assert len(posted) == 1 and beads.HELD_COMMENT_MARKER in posted[0]
    assert "held" in beads._PUSH_OUTCOMES


def test_checklist_count_gap_compares_items_with_bead_criteria(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beads, "find_bead", lambda _cwd, _url: "apx-aaa")
    monkeypatch.setattr(
        beads,
        "show_bead",
        lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA + "- [ ] CHANGELOG updated\n"},
    )
    gap = beads.checklist_count_gap(Path("."), "o/r", "Do the work", _GRADED_BODY)
    assert "2 item(s) but bead apx-aaa has 3" in gap
    monkeypatch.setattr(
        beads, "show_bead", lambda _cwd, _id: {"acceptance_criteria": _TWO_CRITERIA}
    )
    assert beads.checklist_count_gap(Path("."), "o/r", "Do the work", _GRADED_BODY) == ""
    assert beads.checklist_count_gap(Path("."), "o/r", "Do the work", "Refs #300\n") == ""
