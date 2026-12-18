"""Carrying a merged PR's graded checklist onto the bead it closes."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BEADS_PY = ROOT / "scripts" / "beads" / "beads.py"

_spec = importlib.util.spec_from_file_location("apx_beads_carry", BEADS_PY)
assert _spec is not None and _spec.loader is not None
beads = importlib.util.module_from_spec(_spec)
sys.modules["apx_beads_carry"] = beads
_spec.loader.exec_module(beads)

REPO = "stuagano/apx-agent"


class FakeHive:
    """In-memory stand-in for bd and gh, recording every call."""

    def __init__(self, criteria: str, status: str = "closed") -> None:
        self.criteria = criteria
        self.status = status
        self.comments: list[str] = []
        self.calls: list[list[str]] = []
        self.gh: dict[str, tuple[int, str]] = {}

    def run(self, args: list[str], *, cwd: Path, check: bool) -> Any:
        del cwd, check
        self.calls.append(list(args))
        if args[0] == "gh":
            return self._gh(args)
        rest = [a for a in args[1:] if a != "--sandbox"]
        if rest[:1] == ["show"]:
            row = {"id": rest[1], "status": self.status, "acceptance_criteria": self.criteria}
            return beads.CmdResult(0, json.dumps([row]), "")
        if rest[:1] == ["comments"] and rest[1:2] != ["add"]:
            rows = [{"text": text} for text in self.comments]
            return beads.CmdResult(0, json.dumps(rows), "")
        if rest[:2] == ["comments", "add"]:
            self.comments.append(rest[3])
            return beads.CmdResult(0, "", "")
        if rest[:1] == ["update"] and "--acceptance" in rest:
            self.criteria = rest[rest.index("--acceptance") + 1]
            return beads.CmdResult(0, "", "")
        if rest[:1] == ["close"]:
            self.status = "closed"
            return beads.CmdResult(0, "", "")
        if rest[:1] == ["reopen"]:
            self.status = "open"
            return beads.CmdResult(0, "", "")
        return beads.CmdResult(0, "[]", "")

    def _gh(self, args: list[str]) -> Any:
        key = "graphql" if "graphql" in args else "list"
        code, out = self.gh.get(key, (1, ""))
        return beads.CmdResult(code, out, "")

    def reopened(self) -> bool:
        return any("reopen" in call for call in self.calls)


def _install(monkeypatch: pytest.MonkeyPatch, hive: FakeHive) -> None:
    monkeypatch.setattr(beads, "_run", hive.run)
    monkeypatch.setattr(beads, "_bd", lambda: "bd")


def _pr_body(items: list[str]) -> str:
    return "Bead: apx-test\nCloses #1\n\n## Acceptance criteria\n\n" + "\n".join(items) + "\n"


BEAD = (
    "- [ ] `apx sandbox up` writes a preview row (test).\n"
    "- [ ] `apx sandbox down` marks the row retired (test).\n"
    "- [ ] Docs cover the behavior; `CHANGELOG.md` is updated."
)


def test_full_match_checks_every_criterion_by_normalized_text() -> None:
    graded = beads.graded_checklist(_pr_body([
        "- [x] `apx sandbox up` writes a preview row (test) — met: test_up.",
        "- [x] `apx sandbox down` marks the row retired (test).",
        "- [x] Docs cover the behavior; CHANGELOG.md is updated.",
    ]))
    result = beads.carry_graded_criteria(BEAD, graded, 10)
    assert result.newly_checked == 3
    assert result.unchecked == []
    assert result.criteria.count("- [x]") == 3
    assert "met: test_up. (graded in PR #10)" in result.criteria


def test_same_count_matches_paraphrases_by_position() -> None:
    graded = beads.graded_checklist(_pr_body([
        "- [x] `up` writes a preview row — met: test_up.",
        "- [x] `down` retires the row.",
        "- [x] Docs and changelog updated.",
    ]))
    result = beads.carry_graded_criteria(BEAD, graded, 10)
    assert result.newly_checked == 3
    assert result.unchecked == []
    assert "`down` retires the row. — graded in PR #10" in result.criteria.splitlines()[1]


def test_partial_match_leaves_unchecked_pr_item_flagged() -> None:
    bead = BEAD + "\n- [ ] An extra criterion the PR did not grade."
    graded = beads.graded_checklist(_pr_body([
        "- [x] `apx sandbox up` writes a preview row (test).",
        "- [ ] `apx sandbox down` marks the row retired (test).",
        "- [x] Docs cover the behavior; `CHANGELOG.md` is updated.",
    ]))
    result = beads.carry_graded_criteria(bead, graded, 10)
    assert result.newly_checked == 2
    assert len(result.unchecked) == 2
    assert result.unchecked[0].startswith("`apx sandbox down`")
    assert result.unchecked[1].startswith("An extra criterion")
    assert result.criteria.splitlines()[1].startswith("- [ ]")


def test_paraphrase_with_different_count_is_flagged_not_ticked() -> None:
    graded = beads.graded_checklist(_pr_body([
        "- [x] Starting the sandbox records a preview row.",
        "- [x] Stopping the sandbox retires it.",
        "- [x] Docs and changelog updated.",
        "- [x] Live smoke test passed.",
    ]))
    result = beads.carry_graded_criteria(BEAD, graded, 10)
    assert result.newly_checked == 0
    assert len(result.unchecked) == 3
    assert result.criteria == BEAD


def test_positional_pair_never_crosses_a_normalized_match() -> None:
    bead = "- [ ] Alpha works.\n- [ ] Beta works."
    graded = beads.graded_checklist(_pr_body([
        "- [x] Beta works.",
        "- [x] Something else entirely.",
    ]))
    result = beads.carry_graded_criteria(bead, graded, 10)
    # "Beta works." matches position 2 by text; position 1 must not be paired
    # with it, and must not be paired across it either.
    assert result.criteria.splitlines()[1].startswith("- [x] Beta works.")
    assert result.criteria.splitlines()[0].startswith("- [ ] Alpha works.")
    assert result.newly_checked == 1
    assert result.unchecked == ["Alpha works."]


def test_carry_flags_unchecked_in_comment_and_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    hive = FakeHive(BEAD)
    _install(monkeypatch, hive)
    body = _pr_body([
        "- [x] `apx sandbox up` writes a preview row (test).",
        "- [ ] `apx sandbox down` marks the row retired (test).",
        "- [x] Docs cover the behavior; `CHANGELOG.md` is updated.",
    ])
    first = beads.carry_pr_checklist(
        Path("."), "apx-test", pr_number=10, pr_body=body, closed_by="Merged PR #10", dry_run=False
    )
    assert first == "carried 2, 1 still unchecked (flagged)"
    assert hive.criteria.count("- [x]") == 2
    assert len(hive.comments) == 1
    assert beads._CARRY_FLAG in hive.comments[0]
    assert "- [ ] `apx sandbox down` marks the row retired (test)." in hive.comments[0]
    second = beads.carry_pr_checklist(
        Path("."), "apx-test", pr_number=10, pr_body=body, closed_by="Merged PR #10", dry_run=False
    )
    assert second == "already-carried"
    assert len(hive.comments) == 1
    assert hive.status == "closed"
    assert not hive.reopened()


def _issue(number: int, state: str) -> Any:
    return beads.IssueSnapshot(
        number, "t", "", f"https://github.com/{REPO}/issues/{number}", state
    )


def test_issue_close_path_looks_up_the_merged_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    hive = FakeHive(BEAD, status="open")
    body = _pr_body([
        "- [x] `apx sandbox up` writes a preview row (test).",
        "- [x] `apx sandbox down` marks the row retired (test).",
        "- [x] Docs cover the behavior; `CHANGELOG.md` is updated.",
    ])
    hive.gh["graphql"] = (0, json.dumps({"data": {"repository": {"issue": {
        "closedByPullRequestsReferences": {"nodes": [{"number": 11, "merged": True, "body": body}]}
    }}}}))
    _install(monkeypatch, hive)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-test", "status": "open"})
    result = beads.apply_issue_sync(Path("."), _issue(1, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-test", "closed")
    assert hive.status == "closed"
    assert hive.criteria.count("- [x]") == 3
    assert "graded in PR #11" in hive.criteria
    assert len(hive.comments) == 1
    assert not hive.reopened()


def test_issue_close_falls_back_to_a_merged_pr_that_closes_the_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hive = FakeHive(BEAD)
    body = _pr_body(["- [x] `apx sandbox up` writes a preview row (test)."])
    hive.gh["graphql"] = (0, json.dumps({"data": {"repository": {"issue": {
        "closedByPullRequestsReferences": {"nodes": [{"number": 12, "merged": False, "body": ""}]}
    }}}}))
    hive.gh["list"] = (0, json.dumps([
        {"number": 13, "title": "docs", "body": "Refs #1"},
        {"number": 14, "title": "stacked", "body": body},
    ]))
    _install(monkeypatch, hive)
    assert beads.merged_pr_for_issue(REPO, 1) == (14, body)


def test_issue_close_without_a_merged_pr_flags_every_criterion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hive = FakeHive(BEAD)
    _install(monkeypatch, hive)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-test", "status": "closed"})
    result = beads.apply_issue_sync(Path("."), _issue(1, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-test", "carried")
    assert hive.criteria == BEAD
    assert beads._CARRY_FLAG in hive.comments[0]
    assert "no graded acceptance-criteria checklist" in hive.comments[0]
    assert not hive.reopened()


def test_already_graded_closed_bead_is_left_alone_by_issue_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hive = FakeHive(BEAD.replace("- [ ]", "- [x]"))
    _install(monkeypatch, hive)
    monkeypatch.setattr(beads, "find_bead_row", lambda _cwd, _url: {"id": "apx-test", "status": "closed"})
    result = beads.apply_issue_sync(Path("."), _issue(1, "closed"), dry_run=False)
    assert result == beads.IssueSync("apx-test", "unchanged")
    assert hive.comments == []


def test_merge_close_carries_checklist_and_never_reopens(monkeypatch: pytest.MonkeyPatch) -> None:
    hive = FakeHive(BEAD, status="open")
    _install(monkeypatch, hive)
    monkeypatch.setattr(beads, "linked_bead_ids", lambda _cwd, _repo, _nums: ["apx-test"])
    monkeypatch.setattr(beads, "merge_close_force", lambda _cwd, _id: False)
    monkeypatch.setattr(beads, "close_linked_issue", lambda *_a: "closed")
    body = _pr_body([
        "- [x] `apx sandbox up` writes a preview row (test).",
        "- [x] `apx sandbox down` marks the row retired (test).",
        "- [x] Docs cover the behavior; `CHANGELOG.md` is updated.",
    ])
    pr = beads.PrSnapshot(10, "Do it", body, "branch")
    result = beads.close_pull_request(Path("."), pr, REPO, "Merged PR #10", dry_run=False)
    assert result.changed
    assert hive.status == "closed"
    assert hive.criteria.count("- [x]") == 3
    assert len(hive.comments) == 1
    # A later run (already closed) does not carry again and never reopens.
    beads.close_pull_request(Path("."), pr, REPO, "Merged PR #10", dry_run=False)
    assert len(hive.comments) == 1
    assert hive.status == "closed"
    assert not hive.reopened()
