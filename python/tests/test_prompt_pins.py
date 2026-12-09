"""Pinned Prompt Registry bindings: parse, load, doctor, traces, eval, promotion."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from ctk import Artifact, verify

from apx_agent._agents import LlmAgent
from apx_agent._doctor import Status
from apx_agent._prompt_pins import (
    PromptLoadError,
    PromptPinError,
    apply_pinned_prompts,
    bump_prompt_pin,
    check_prompt_grants,
    check_prompt_pins,
    instruction_pin,
    open_prompt_pin_pr,
    promote_instruction_pin,
    read_prompt_bindings,
)
from apx_agent._resolved_versions import clear_resolved

_HEADER = """\
schema_version = 1

[agent]
framework = "langgraph"
server = "agentbricks"

[experimental.prompts]
"""


class _Version:
    def __init__(self, template: str, version: int) -> None:
        self.template = template
        self.version = version


@pytest.fixture(autouse=True)
def _clear_prompt_tags():
    clear_resolved()
    yield
    clear_resolved()


def _write(root: Path, body: str) -> Path:
    path = root / "agent.toml"
    path.write_text(_HEADER + body, encoding="utf-8")
    return path


def _texts(uri: str) -> _Version:
    return _Version(f"text for {uri}", int(uri.rsplit("/", 1)[-1]))


def test_version_comment_is_a_pin_and_name_stays_upstream(tmp_path: Path) -> None:
    from databricks_agentkit.runtime.prompt_registry import schema_of

    from apx_agent._agent_toml import load_agent_toml

    path = _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'judge = "main.prompts.reviewer"\n'
        'alias = "main.prompts.alias" # prompts:/main.prompts.alias@production\n',
    )
    verify(Artifact(str(path), min_bytes=80, must_contain="prompts:/main.prompts.writer/7"))
    project = load_agent_toml(tmp_path)
    assert project is not None
    assert project.prompts["writer"] == "main.prompts.writer"
    assert schema_of(project.prompts["writer"]) == "main.prompts"
    bindings = {binding.key: binding for binding in read_prompt_bindings(tmp_path)}
    assert bindings["writer"].uri == "prompts:/main.prompts.writer/7"
    assert bindings["writer"].version == 7
    assert bindings["judge"].uri is None
    assert bindings["judge"].alias is False
    assert bindings["alias"].uri is None
    assert bindings["alias"].alias is True


def test_uri_value_round_trips_upstream_and_apx_rejects_it(tmp_path: Path) -> None:
    from databricks_agentkit.runtime.prompt_registry import schema_of

    from apx_agent._agent_toml import load_agent_toml

    _write(tmp_path, 'writer = "prompts:/main.prompts.writer/7"\n')
    project = load_agent_toml(tmp_path)
    assert project is not None
    assert schema_of(project.prompts["writer"]) == "prompts:/main.prompts"
    binding = read_prompt_bindings(tmp_path)[0]
    assert binding.error is not None
    assert "schema_of" in binding.error
    assert 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7' in binding.error
    with pytest.raises(PromptPinError, match="schema_of"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)


def test_startup_loads_one_plain_pin_as_instructions(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    agent = LlmAgent(instructions="local")
    loaded = apply_pinned_prompts(agent, tmp_path, loader=_texts)
    assert loaded[0].template == "text for prompts:/main.prompts.writer/7"
    assert agent._instructions == loaded[0].template
    calls = {"n": 0}

    def counting(uri: str) -> _Version:
        calls["n"] += 1
        return _texts(uri)

    again = apply_pinned_prompts(agent, tmp_path, loader=counting)
    assert again[0].uri == loaded[0].uri
    assert calls["n"] == 0


def test_template_and_extra_plain_pins_stay_named(tmp_path: Path) -> None:
    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'note = "main.prompts.note" # prompts:/main.prompts.note/2\n',
    )
    agent = LlmAgent(instructions="local")
    loaded = apply_pinned_prompts(
        agent,
        tmp_path,
        loader=lambda uri: _Version("Hello {{ name }}" if uri.endswith("/2") else "plain", int(uri.rsplit("/", 1)[-1])),
    )
    assert agent._instructions == "local"
    by_key = {prompt.key: prompt for prompt in loaded}
    assert by_key["note"].variables == ("name",)
    assert by_key["writer"].variables == ()
    assert by_key["writer"].template == "plain"


def test_instructions_key_wins_when_several_pins_are_plain(tmp_path: Path) -> None:
    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )
    agent = LlmAgent(instructions="local")
    apply_pinned_prompts(agent, tmp_path, loader=_texts)
    assert agent._instructions == "text for prompts:/main.prompts.system/3"


def test_missing_prompt_fails_startup_with_the_uri(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')

    def deny(uri: str) -> _Version:
        raise PermissionError(f"PERMISSION_DENIED for {uri}")

    with pytest.raises(PromptLoadError, match="PERMISSION_DENIED") as raised:
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=deny)
    assert "prompts:/main.prompts.writer/7" in str(raised.value)
    assert "main.prompts" in str(raised.value)


def test_loaded_version_must_match_the_pin(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    with pytest.raises(PromptLoadError, match="loaded version 8"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=lambda uri: _Version("x", 8))


# ---------------------------------------------------------------------------
# APX_PROMPT_PINS: the preview-only re-pin (#1319)
# ---------------------------------------------------------------------------


def test_env_override_repins_the_preview_to_a_new_numbered_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setenv("APX_PROMPT_PINS", '{"writer": "prompts:/main.prompts.writer/9"}')
    agent = LlmAgent(instructions="local")
    loaded = apply_pinned_prompts(agent, tmp_path, loader=_texts)
    assert loaded[0].uri == "prompts:/main.prompts.writer/9"
    assert loaded[0].version == 9
    assert agent._instructions == "text for prompts:/main.prompts.writer/9"
    # the committed file keeps its pin — only this deploy was re-pinned
    assert "prompts:/main.prompts.writer/7" in (tmp_path / "agent.toml").read_text()


def test_env_override_never_follows_an_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setenv("APX_PROMPT_PINS", '{"writer": "prompts:/main.prompts.writer@production"}')
    with pytest.raises(PromptPinError, match="never an alias"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)


def test_env_override_cannot_repoint_at_a_different_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setenv("APX_PROMPT_PINS", '{"writer": "prompts:/main.prompts.other/2"}')
    with pytest.raises(PromptPinError, match="only changes the version"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)


def test_env_override_rejects_an_unknown_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setenv("APX_PROMPT_PINS", '{"nope": "prompts:/main.prompts.writer/9"}')
    with pytest.raises(PromptPinError, match="no version-pinned binding"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)


def test_env_override_rejects_malformed_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setenv("APX_PROMPT_PINS", "{not json")
    with pytest.raises(PromptPinError, match="not valid JSON"):
        apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)


def test_compile_agent_loads_the_pin_before_the_server_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from apx_agent._runtime_targets import compile_agent

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setattr("apx_agent._prompt_pins._default_loader", _texts)
    agent = LlmAgent(instructions="local")
    app = compile_agent(
        agent,
        target="durable_agent_server",
        model="test-model",
        project_root=tmp_path,
        service_ws=MagicMock(),
    )
    assert type(app).__name__ == "DurableAgentServer"
    assert agent._instructions == "text for prompts:/main.prompts.writer/7"


def test_name_only_binding_is_not_loaded(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer"\n')
    agent = LlmAgent(instructions="local")

    def deny(uri: str) -> _Version:
        raise AssertionError(uri)

    assert apply_pinned_prompts(agent, tmp_path, loader=deny) == []
    assert agent._instructions == "local"


def test_doctor_offline_does_not_contact_the_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._doctor import run_checks

    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'judge = "main.prompts.reviewer"\n',
    )
    def deny(uri: str) -> _Version:
        raise AssertionError(uri)

    monkeypatch.setattr("apx_agent._prompt_pins._default_loader", deny)
    rows = check_prompt_pins(tmp_path, online=False, auth_ok=True)
    by_name = {row.name: row for row in rows}
    assert by_name["Prompt registry (writer)"].status is Status.SKIP
    assert "registry not contacted" in by_name["Prompt registry (writer)"].detail
    assert "prompts:/main.prompts.writer/7" in by_name["Prompt registry (writer)"].detail
    assert by_name["Prompt registry (judge)"].status is Status.WARN
    assert "does not load" in by_name["Prompt registry (judge)"].detail
    checks = [check for _, group in run_checks(tmp_path, online=False) for check in group]
    assert any(check.name == "Prompt registry (writer)" and check.status is Status.SKIP for check in checks)


def test_doctor_skips_the_registry_without_auth(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')

    def deny(uri: str) -> _Version:
        raise AssertionError(uri)

    rows = check_prompt_pins(tmp_path, online=True, auth_ok=False, loader=deny)
    assert rows[0].status is Status.SKIP
    assert "auth is not configured" in rows[0].detail


def test_doctor_online_reports_load_success_and_denial(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    ok = check_prompt_pins(tmp_path, online=True, auth_ok=True, loader=_texts)
    assert ok[0].status is Status.OK
    assert "loaded prompts:/main.prompts.writer/7" in ok[0].detail

    def deny(uri: str) -> _Version:
        raise PermissionError("PERMISSION_DENIED")

    failed = check_prompt_pins(tmp_path, online=True, auth_ok=True, loader=deny)
    assert failed[0].status is Status.FAIL
    assert "PERMISSION_DENIED" in failed[0].detail
    assert "prompts:/main.prompts.writer/7" in failed[0].detail
    assert failed[0].fix is not None
    assert "main.prompts" in failed[0].fix


def test_trace_tags_follow_the_loaded_pin(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch

    from apx_agent._resolved_versions import stamp_resolved_versions

    _write(
        tmp_path,
        'b = "main.prompts.b" # prompts:/main.prompts.b/2\n'
        'a = "main.prompts.a" # prompts:/main.prompts.a/1\n',
    )
    apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)
    span = MagicMock()  # a nested span: parent_id is set, so no upstream link
    with patch("apx_agent._mlflow_tracing.set_trace_tags") as tags:
        stamp_resolved_versions(span)
    tags.assert_called_once_with({
        "apx.prompt.key": "a,b",
        "apx.prompt.uri": "prompts:/main.prompts.a/1,prompts:/main.prompts.b/2",
        "apx.prompt.version": "1,2",
    })
    span.set_attribute.assert_any_call("apx.prompt.uri", "prompts:/main.prompts.a/1,prompts:/main.prompts.b/2")


def test_agent_span_stamps_prompt_tags(tmp_path: Path) -> None:
    pytest.importorskip("mlflow")
    from unittest.mock import MagicMock, patch

    from apx_agent._mlflow_tracing import safe_span

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    apply_pinned_prompts(LlmAgent(instructions="local"), tmp_path, loader=_texts)
    mock_span = MagicMock()
    context = MagicMock()
    context.__enter__ = MagicMock(return_value=mock_span)
    context.__exit__ = MagicMock(return_value=None)
    with patch("mlflow.start_span", return_value=context), patch("apx_agent._mlflow_tracing.set_trace_tags") as tags:
        with safe_span("turn", span_type="AGENT"):
            pass
    assert any(call.args[0].get("apx.prompt.version") == "7" for call in tags.call_args_list)


def test_evaluate_tags_the_run_with_the_loaded_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mlflow")
    from unittest.mock import MagicMock, patch

    from apx_agent._eval import evaluate

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("apx_agent._prompt_pins._default_loader", _texts)
    agent = LlmAgent(instructions="local")
    fake_eval = MagicMock(return_value="ok")
    with patch("apx_agent._eval.compile_to_chat_agent", return_value=MagicMock()), \
         patch("mlflow.genai.evaluate", fake_eval), \
         patch("mlflow.active_run", return_value=None), \
         patch("mlflow.start_run") as started, \
         patch("apx_agent._eval.tag_run") as tag_run, \
         patch("mlflow.end_run") as ended:
        assert evaluate(agent, model="m", evalset=[{"request": "hi"}], scorers=[]) == "ok"
    assert agent._instructions == "text for prompts:/main.prompts.writer/7"
    started.assert_called_once()
    run_id, versions = tag_run.call_args.args
    assert run_id is started.return_value.info.run_id
    assert [(version.kind, version.key, version.uri, version.version) for version in versions] == [
        ("prompt", "writer", "prompts:/main.prompts.writer/7", "7"),
    ]
    ended.assert_called_once()
    fake_eval.assert_called_once()


def test_bump_rewrites_only_the_version_and_upstream_still_loads_the_name(tmp_path: Path) -> None:
    from databricks_agentkit.runtime.prompt_registry import schema_of

    from apx_agent._agent_toml import load_agent_toml

    _write(tmp_path, "")
    result = subprocess.run(
        [sys.executable, "-m", "databricks_agentbricks.cli.app", "experimental", "prompts", "bind",
         "main.prompts.writer", "--source", str(tmp_path)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    path = tmp_path / "agent.toml"
    text = path.read_text(encoding="utf-8")
    needle = 'writer = "main.prompts.writer"'
    assert needle in text
    path.write_text(text.replace(needle, needle + " # prompts:/main.prompts.writer/7", 1), encoding="utf-8")
    updated = bump_prompt_pin(tmp_path, "writer", 8)
    assert updated.uri == "prompts:/main.prompts.writer/8"
    verify(Artifact(str(path), min_bytes=80, must_contain="prompts:/main.prompts.writer/8"))
    project = load_agent_toml(tmp_path)
    assert project is not None
    assert project.prompts["writer"] == "main.prompts.writer"
    assert schema_of(project.prompts["writer"]) == "main.prompts"


def test_bump_refuses_an_alias_or_a_name_only_binding(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer@production\n')
    with pytest.raises(PromptPinError, match="does not follow aliases"):
        bump_prompt_pin(tmp_path, "writer", 4)


def test_open_prompt_pin_pr_bumps_before_gh(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    seen: list[list[str]] = []

    def runner(command: list[str], cwd: Path) -> str:
        assert cwd == tmp_path
        assert "prompts:/main.prompts.writer/8" in (cwd / "agent.toml").read_text(encoding="utf-8")
        seen.append(command)
        if command[0] == "gh":
            return "https://example.invalid/pull/8\n"
        return ""

    url = open_prompt_pin_pr(tmp_path, "writer", 8, runner=runner)
    assert url == "https://example.invalid/pull/8"
    assert seen[0][:2] == ["git", "-C"]
    assert seen[1][:3] == ["git", "-C", str(tmp_path)]
    assert "agent.toml" in seen[1]
    assert seen[2][3] == "commit"
    assert seen[3][0] == "gh"
    assert any("prompts:/main.prompts.writer/8" in part for part in seen[3])
    assert any("prompts:/main.prompts.writer/7" in part for part in seen[3])


def test_instruction_pin_follows_the_startup_rule(tmp_path: Path) -> None:
    """The pin the optimizer promotes is the one ``apply_pinned_prompts`` chose as instructions."""
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    agent = LlmAgent(instructions="local")
    apply_pinned_prompts(agent, tmp_path, loader=_texts)
    pin = instruction_pin(agent)
    assert pin is not None
    assert (pin.key, pin.name, pin.version) == ("writer", "main.prompts.writer", 7)

    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )
    agent = LlmAgent(instructions="local")
    apply_pinned_prompts(agent, tmp_path, loader=_texts)
    pin = instruction_pin(agent)
    assert pin is not None and pin.key == "instructions"

    _write(tmp_path, 'note = "main.prompts.note" # prompts:/main.prompts.note/2\n')
    agent = LlmAgent(instructions="local", prompt_variables={"note": {"name": "Ada"}})
    apply_pinned_prompts(agent, tmp_path, loader=lambda uri: _Version("Hello {{ name }}", 2))
    pin = instruction_pin(agent)
    assert pin is not None and pin.filled == "Hello Ada"  # a filled template supplies instructions

    agent = LlmAgent(instructions="local")
    assert instruction_pin(agent) is None  # nothing applied


def test_promote_registers_the_winner_and_opens_the_pr(tmp_path: Path) -> None:
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    registered: list[tuple[str, str]] = []

    def register(name: str, template: str) -> _Version:
        registered.append((name, template))
        return _Version(template, 8)

    seen: list[list[str]] = []

    def runner(command: list[str], cwd: Path) -> str:
        assert cwd == tmp_path
        assert "prompts:/main.prompts.writer/8" in (cwd / "agent.toml").read_text(encoding="utf-8")
        seen.append(command)
        if command[0] == "gh":
            return "https://example.invalid/pull/8\n"
        return ""

    url = promote_instruction_pin(tmp_path, "writer", "WINNER TEXT", register=register, runner=runner)
    assert url == "https://example.invalid/pull/8"
    assert registered == [("main.prompts.writer", "WINNER TEXT")]  # the bound name, the winner text only
    assert seen[-1][0] == "gh"
    verify(Artifact(str(path), min_bytes=80, must_contain="prompts:/main.prompts.writer/8"))


def test_promote_registration_failure_leaves_the_manifest(tmp_path: Path) -> None:
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    original = path.read_text(encoding="utf-8")

    def register(name: str, template: str) -> _Version:
        raise RuntimeError("registry down")

    def runner(command: list[str], cwd: Path) -> str:
        raise AssertionError("git/gh must not run when registration failed")

    with pytest.raises(RuntimeError, match="registry down"):
        promote_instruction_pin(tmp_path, "writer", "WINNER TEXT", register=register, runner=runner)
    assert path.read_text(encoding="utf-8") == original


def test_promote_refuses_an_alias_binding(tmp_path: Path) -> None:
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer@production\n')
    original = path.read_text(encoding="utf-8")

    def register(name: str, template: str) -> _Version:
        raise AssertionError("an alias must never reach the registry")

    def runner(command: list[str], cwd: Path) -> str:
        raise AssertionError("an alias must never reach git/gh")

    with pytest.raises(PromptPinError, match="does not follow aliases"):
        promote_instruction_pin(tmp_path, "writer", "WINNER TEXT", register=register, runner=runner)
    assert path.read_text(encoding="utf-8") == original


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def _git_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    # Repo-local identity: CI runners have no global user.name/user.email, and
    # open_prompt_pin_pr's later commit runs without any -c flags.
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@t")
    _git(root, "add", "agent.toml")
    _git(root, "commit", "-m", "init")


def test_open_prompt_pin_pr_gh_failure_restores_the_tree(tmp_path: Path) -> None:
    """#1312: a failed ``gh pr create`` after the commit leaves the original branch and manifest."""
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    original = path.read_text(encoding="utf-8")
    _git_repo(tmp_path)

    def runner(command: list[str], cwd: Path) -> str:
        if command[0] == "gh":
            raise RuntimeError("gh not authenticated")
        return subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True).stdout

    with pytest.raises(PromptPinError, match="pin-writer-v8") as raised:
        open_prompt_pin_pr(tmp_path, "writer", 8, runner=runner)
    assert "gh not authenticated" in str(raised.value)
    assert _git(tmp_path, "branch", "--show-current").strip() == "main"
    assert path.read_text(encoding="utf-8") == original
    # The commit is not lost: the branch remains and the error named it.
    assert "pin-writer-v8" in _git(tmp_path, "branch", "--list")
    assert "prompts:/main.prompts.writer/8" in _git(tmp_path, "show", "pin-writer-v8:agent.toml")


def test_open_prompt_pin_pr_branch_conflict_restores_the_manifest(tmp_path: Path) -> None:
    """A failed ``git checkout -b`` (branch exists) undoes the uncommitted bump; no git restore runs."""
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    original = path.read_text(encoding="utf-8")
    _git_repo(tmp_path)
    _git(tmp_path, "branch", "pin-writer-v8")
    with pytest.raises(PromptPinError, match="no branch was created"):
        open_prompt_pin_pr(tmp_path, "writer", 8)
    assert _git(tmp_path, "branch", "--show-current").strip() == "main"
    assert path.read_text(encoding="utf-8") == original
    assert "prompts:/main.prompts.writer/8" not in _git(tmp_path, "show", "main:agent.toml")


def test_open_prompt_pin_pr_commit_failure_removes_the_temporary_branch(tmp_path: Path) -> None:
    """Between branch and commit the restore rewrites the file, switches back, and drops the branch."""
    path = _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    original = path.read_text(encoding="utf-8")
    seen: list[list[str]] = []

    def runner(command: list[str], cwd: Path) -> str:
        seen.append(command)
        if command[0] == "git" and "commit" in command:
            raise RuntimeError("nothing staged")
        return ""

    with pytest.raises(PromptPinError, match="temporary branch was removed"):
        open_prompt_pin_pr(tmp_path, "writer", 8, runner=runner)
    assert path.read_text(encoding="utf-8") == original
    assert seen[3:] == [
        ["git", "-C", str(tmp_path), "checkout", "-"],
        ["git", "-C", str(tmp_path), "branch", "-d", "pin-writer-v8"],
    ]


def test_comment_name_must_match_the_binding(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.other/7\n')
    binding = read_prompt_bindings(tmp_path)[0]
    assert binding.error is not None
    assert "main.prompts.other" in binding.error


# --- App-principal prompt grants (#1311) -------------------------------------

_ALL_HELD = {"main.prompts": {"USE_SCHEMA", "EXECUTE", "CREATE_FUNCTION", "MANAGE"}}


def _grants_ws(*, sp: str | None = "sp-1", held: dict | None = None, error: Exception | None = None,
               app_error: Exception | None = None):
    """Fake workspace: the app has service principal ``sp``; ``held`` maps schema to privileges."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    ws = MagicMock()
    if app_error is not None:
        ws.apps.get.side_effect = app_error
    else:
        ws.apps.get.return_value = SimpleNamespace(service_principal_client_id=sp)

    def get_effective(securable: str, name: str, principal: str | None = None, **kwargs: Any):
        if error is not None:
            raise error
        values = (held if held is not None else {}).get(name, set())
        return SimpleNamespace(privilege_assignments=[
            SimpleNamespace(privileges=[SimpleNamespace(privilege=SimpleNamespace(value=value)) for value in sorted(values)])
        ] if values else [])

    ws.grants.get_effective.side_effect = get_effective
    return ws


def test_doctor_prompt_grants_fail_when_the_app_principal_lacks_privileges(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    ws = _grants_ws(held={"main.prompts": {"USE_SCHEMA"}})
    rows = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof", ws=ws)
    assert [row.name for row in rows] == ["Prompt grants (main.prompts)"]
    row = rows[0]
    assert row.status is Status.FAIL
    assert "app SP sp-1 is missing CREATE FUNCTION, EXECUTE, MANAGE on prompt schema main.prompts" in row.detail
    assert row.fix is not None
    assert "GRANT CREATE FUNCTION, EXECUTE, MANAGE ON SCHEMA main.prompts TO `sp-1`" in row.fix
    ws.apps.get.assert_called_once_with("proof")


def test_doctor_prompt_grants_ok_when_held_and_all_privileges_counts(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    rows = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof",
                               ws=_grants_ws(held=_ALL_HELD))
    assert rows[0].status is Status.OK
    assert "holds the prompt privileges on main.prompts" in rows[0].detail
    everything = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof",
                                     ws=_grants_ws(held={"main.prompts": {"ALL_PRIVILEGES"}}))
    assert everything[0].status is Status.OK


def test_doctor_prompt_grants_warn_when_grants_cannot_be_listed(tmp_path: Path) -> None:
    from databricks.sdk.errors import PermissionDenied

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    rows = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof",
                               ws=_grants_ws(error=PermissionDenied("needs MANAGE")))
    assert rows[0].status is Status.WARN
    assert "could not list" in rows[0].detail
    api_error = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof",
                                    ws=_grants_ws(error=RuntimeError("boom")))
    assert api_error[0].status is Status.WARN


def test_doctor_prompt_grants_skip_offline_and_without_auth(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    ws = _grants_ws()
    offline = check_prompt_grants(tmp_path, online=False, auth_ok=True, app_name="proof", ws=ws)
    assert offline[0].status is Status.SKIP and "grants not contacted" in offline[0].detail
    no_auth = check_prompt_grants(tmp_path, online=True, auth_ok=False, app_name="proof", ws=ws)
    assert no_auth[0].status is Status.SKIP and "auth is not configured" in no_auth[0].detail
    ws.apps.get.assert_not_called()
    ws.grants.get_effective.assert_not_called()


def test_doctor_prompt_grants_skip_without_a_service_principal(tmp_path: Path) -> None:
    from databricks.sdk.errors import NotFound

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    no_sp = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof", ws=_grants_ws(sp=None))
    assert no_sp[0].status is Status.SKIP and "no service principal yet" in no_sp[0].detail
    no_app = check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof",
                                 ws=_grants_ws(app_error=NotFound("gone")))
    assert no_app[0].status is Status.SKIP and "no service principal yet" in no_app[0].detail


def test_doctor_prompt_grants_resolve_the_app_name_from_the_config(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "proof"\n')
    ws = _grants_ws(held=_ALL_HELD)
    rows = check_prompt_grants(tmp_path, online=True, auth_ok=True, ws=ws)
    ws.apps.get.assert_called_once_with("proof")
    assert rows[0].status is Status.OK


def test_doctor_prompt_grants_no_bindings_no_rows(tmp_path: Path) -> None:
    assert check_prompt_grants(tmp_path, online=True, auth_ok=True, app_name="proof", ws=_grants_ws()) == []


def test_run_checks_report_prompt_grants_offline(tmp_path: Path) -> None:
    from apx_agent._doctor import run_checks

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    checks = [check for _, group in run_checks(tmp_path, online=False) for check in group]
    assert any(
        check.name == "Prompt grants (main.prompts)" and check.status is Status.SKIP for check in checks
    )


def test_deploy_preflight_runs_the_pin_and_grant_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1311: check_agent_prerequisites with a project root adds both prompt rows (#1245 pins, #1311 grants)."""
    from apx_agent import AgentConfig
    from apx_agent._doctor import check_agent_prerequisites

    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')
    monkeypatch.setattr("apx_agent._prompt_pins._default_loader", _texts)
    config = AgentConfig(name="proof", target="durable_agent_server")
    ws = _grants_ws(held=_ALL_HELD)
    online = {row.name: row for row in check_agent_prerequisites(config, online=True, ws=ws, project_root=tmp_path)}
    assert online["Prompt registry (writer)"].status is Status.OK
    assert online["Prompt grants (main.prompts)"].status is Status.OK
    offline = {row.name: row for row in check_agent_prerequisites(config, online=False, project_root=tmp_path)}
    assert offline["Prompt registry (writer)"].status is Status.SKIP
    assert offline["Prompt grants (main.prompts)"].status is Status.SKIP
    assert "registry not contacted" in offline["Prompt registry (writer)"].detail


def test_deploy_preflight_fails_on_a_bad_or_unreachable_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import AgentConfig
    from apx_agent._doctor import check_agent_prerequisites

    _write(tmp_path, 'writer = "prompts:/main.prompts.writer/7"\n')
    config = AgentConfig(name="proof", target="durable_agent_server")
    rows = check_agent_prerequisites(config, online=False, project_root=tmp_path)
    bad = next(row for row in rows if row.name == "Prompt registry (writer)")
    assert bad.status is Status.FAIL and "schema_of" in bad.detail
    _write(tmp_path, 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n')

    def deny(uri: str) -> _Version:
        raise PermissionError("PERMISSION_DENIED")

    monkeypatch.setattr("apx_agent._prompt_pins._default_loader", deny)
    rows = check_agent_prerequisites(config, online=True, ws=_grants_ws(held=_ALL_HELD), project_root=tmp_path)
    unreachable = next(row for row in rows if row.name == "Prompt registry (writer)")
    assert unreachable.status is Status.FAIL and "PERMISSION_DENIED" in unreachable.detail


def test_deploy_preflight_without_bindings_adds_no_prompt_rows(tmp_path: Path) -> None:
    from apx_agent import AgentConfig
    from apx_agent._doctor import check_agent_prerequisites

    config = AgentConfig(name="proof", target="durable_agent_server")
    names = [row.name for row in check_agent_prerequisites(config, online=True, ws=_grants_ws(), project_root=tmp_path)]
    assert names == ["AgentKit SDK"]


# --- Filling {{ }} template placeholders from prompt_variables (#1350) --------

_TEMPLATE_PIN = 'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'


def _template_loader(template: str):
    def load(uri: str) -> _Version:
        return _Version(template, int(uri.rsplit("/", 1)[-1]))

    return load


def test_filled_template_becomes_the_instructions(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal", "task": "summary"}})
    loaded = apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write a {{tone}} {{ task }}."))
    assert agent._instructions == "Write a formal summary."
    prompt = loaded[0]
    assert prompt.template == "Write a {{tone}} {{ task }}."  # the raw text is kept
    assert prompt.filled == "Write a formal summary."
    assert (prompt.uri, prompt.version) == ("prompts:/main.prompts.writer/7", 7)  # the unfilled pin
    assert prompt.template_variables == ("tone", "task")
    pin = instruction_pin(agent)
    assert pin is not None and pin.filled == "Write a formal summary."


def test_fill_only_double_braces_once_and_literally(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    template = "Write {{ tone }}. JSON: {json_example}. Again {{tone}}."
    agent = LlmAgent(
        instructions="local",
        prompt_variables={"writer": {"tone": "a {{ json_example }} \\d $1"}},
    )
    loaded = apply_pinned_prompts(agent, tmp_path, loader=_template_loader(template))
    prompt = loaded[0]
    assert prompt.template_variables == ("tone",)
    assert prompt.lookalikes == ("json_example",)
    assert prompt.variables == ("tone", "json_example")  # unchanged combined view
    filled = prompt.filled
    assert filled is not None
    # single-brace text is untouched; the value's own {{ }} is not re-expanded;
    # backslashes and regex tokens in the value stay literal; each occurrence fills
    assert filled == "Write a {{ json_example }} \\d $1. JSON: {json_example}. Again a {{ json_example }} \\d $1."


def test_scalar_values_fill_as_text(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(
        instructions="local",
        prompt_variables={"writer": {"count": 3, "ratio": 1.5, "flag": True}},
    )
    loaded = apply_pinned_prompts(agent, tmp_path, loader=_template_loader("{{count}} {{ratio}} {{flag}}"))
    assert loaded[0].filled == "3 1.5 True"


def test_constructor_checks_the_prompt_variables_shape() -> None:
    with pytest.raises(TypeError, match="binding key"):
        LlmAgent(instructions="x", prompt_variables={"writer": "formal"})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="str, int, float, or bool"):
        LlmAgent(instructions="x", prompt_variables={"writer": {"tone": ["formal"]}})  # type: ignore[dict-item]
    assert LlmAgent(instructions="x", prompt_variables={})._prompt_variables is None
    assert LlmAgent(instructions="x")._prompt_variables is None


def test_missing_value_fails_naming_the_placeholder(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write a {{tone}} {{task}}."))
    assert "no value for placeholder(s) task" in str(raised.value)
    assert "prompts:/main.prompts.writer/7" in str(raised.value)


def test_extra_variable_fails_naming_it(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal", "mood": "sunny"}})
    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write a {{tone}}."))
    assert "mood" in str(raised.value)
    assert "are not placeholders of prompts:/main.prompts.writer/7" in str(raised.value)


def test_prompt_variables_key_without_a_pin_fails(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"ghost": {"tone": "formal"}})
    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=_texts)
    assert "ghost" in str(raised.value)
    assert "no pinned prompt has that key" in str(raised.value)


def test_prompt_variables_without_any_binding_fail(tmp_path: Path) -> None:
    _write(tmp_path, 'writer = "main.prompts.writer"\n')  # name-only: nothing is pinned
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    with pytest.raises(PromptPinError, match="no pinned prompt has that key"):
        apply_pinned_prompts(agent, tmp_path, loader=_texts)


def test_prompt_variables_for_a_plain_pin_fail(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=_texts)  # plain text, no placeholders
    assert "has no {{ }} placeholders" in str(raised.value)
    assert "tone" in str(raised.value)


def test_non_scalar_value_fails_at_fill_time(tmp_path: Path) -> None:
    """A value set directly on the agent (past the constructor check) is refused by the fill."""
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local")
    agent._prompt_variables = {"writer": {"tone": None}}  # type: ignore[dict-item]
    with pytest.raises(PromptPinError, match="must be a str, int, float, or bool"):
        apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write {{tone}}."))


def test_unfilled_template_selected_as_instructions_fails(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)  # a single template pin is the instructions candidate
    agent = LlmAgent(instructions="local")
    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write a {{tone}} {{task}}."))
    assert "tone, task" in str(raised.value)
    assert "supplies the instructions" in str(raised.value)
    assert agent._instructions == "local"


def test_unfilled_template_keyed_instructions_fails_with_other_pins(tmp_path: Path) -> None:
    _write(
        tmp_path,
        'note = "main.prompts.note" # prompts:/main.prompts.note/2\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )
    agent = LlmAgent(instructions="local")

    def load(uri: str) -> _Version:
        version = int(uri.rsplit("/", 1)[-1])
        return _Version("System {{ tone }}" if version == 3 else "plain", version)

    with pytest.raises(PromptPinError) as raised:
        apply_pinned_prompts(agent, tmp_path, loader=load)
    assert "tone" in str(raised.value)
    assert "instructions" in str(raised.value)


def test_unfilled_unselected_template_stays_named(tmp_path: Path) -> None:
    """#1351 behavior: a template that is not the instructions source loads unfilled."""
    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )
    agent = LlmAgent(instructions="local")

    def load(uri: str) -> _Version:
        version = int(uri.rsplit("/", 1)[-1])
        return _Version("Hello {{ name }}" if version == 7 else "system text", version)

    loaded = apply_pinned_prompts(agent, tmp_path, loader=load)
    assert agent._instructions == "system text"
    by_key = {prompt.key: prompt for prompt in loaded}
    assert by_key["writer"].filled is None
    assert by_key["writer"].template_variables == ("name",)


def test_instructions_keyed_template_wins(tmp_path: Path) -> None:
    _write(
        tmp_path,
        'note = "main.prompts.note" # prompts:/main.prompts.note/2\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )
    agent = LlmAgent(instructions="local", prompt_variables={"instructions": {"tone": "formal"}})

    def load(uri: str) -> _Version:
        version = int(uri.rsplit("/", 1)[-1])
        return _Version("System {{ tone }}" if version == 3 else "plain", version)

    apply_pinned_prompts(agent, tmp_path, loader=load)
    assert agent._instructions == "System formal"


def test_filled_template_keeps_the_unfilled_pin_on_traces(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch

    from apx_agent._resolved_versions import stamp_resolved_versions

    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write {{tone}}."))
    span = MagicMock()
    with patch("apx_agent._mlflow_tracing.set_trace_tags") as tags:
        stamp_resolved_versions(span)
    tags.assert_called_once_with({
        "apx.prompt.key": "writer",
        "apx.prompt.uri": "prompts:/main.prompts.writer/7",
        "apx.prompt.version": "7",
    })


def test_promote_refuses_a_template_pin_before_any_side_effect(tmp_path: Path) -> None:
    path = _write(tmp_path, _TEMPLATE_PIN)
    original = path.read_text(encoding="utf-8")
    agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    apply_pinned_prompts(agent, tmp_path, loader=_template_loader("Write {{tone}}."))
    pin = instruction_pin(agent)
    assert pin is not None and pin.template_variables == ("tone",)

    def register(name: str, template: str) -> _Version:
        raise AssertionError("a template pin must never reach the registry")

    def runner(command: list[str], cwd: Path) -> str:
        raise AssertionError("a template pin must never reach git/gh")

    with pytest.raises(PromptPinError) as raised:
        promote_instruction_pin(tmp_path, "writer", "WINNER TEXT", register=register, runner=runner, pin=pin)
    assert "strip its placeholder(s): tone" in str(raised.value)
    assert path.read_text(encoding="utf-8") == original


def test_promote_with_a_plain_pin_still_registers(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    agent = LlmAgent(instructions="local")
    apply_pinned_prompts(agent, tmp_path, loader=_texts)
    pin = instruction_pin(agent)
    registered: list[tuple[str, str]] = []

    def register(name: str, template: str) -> _Version:
        registered.append((name, template))
        return _Version(template, 8)

    def runner(command: list[str], cwd: Path) -> str:
        if command[0] == "gh":
            return "https://example.invalid/pull/8\n"
        return ""

    url = promote_instruction_pin(tmp_path, "writer", "WINNER TEXT", register=register, runner=runner, pin=pin)
    assert url == "https://example.invalid/pull/8"
    assert registered == [("main.prompts.writer", "WINNER TEXT")]


# --- Doctor rows for template variables (#1350) -------------------------------


def test_doctor_online_filled_template_is_ok(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_template_loader("Write {{tone}}."),
        prompt_variables={"writer": {"tone": "formal"}},
    )
    assert rows[0].status is Status.OK
    assert "filled from prompt_variables" in rows[0].detail
    assert "applied as instructions" in rows[0].detail


def test_doctor_online_missing_value_fails_naming_the_placeholder(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_template_loader("Write a {{tone}} {{task}}."),
        prompt_variables={"writer": {"tone": "formal"}},
    )
    assert rows[0].status is Status.FAIL
    assert "no value for placeholder(s) task" in rows[0].detail
    assert rows[0].fix is not None


def test_doctor_online_extra_variable_fails(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_template_loader("Write {{tone}}."),
        prompt_variables={"writer": {"tone": "formal", "mood": "sunny"}},
    )
    assert rows[0].status is Status.FAIL
    assert "mood" in rows[0].detail
    assert "are not placeholders" in rows[0].detail


def test_doctor_online_orphan_prompt_variables_key_fails(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_texts,
        prompt_variables={"ghost": {"tone": "formal"}},
    )
    orphan = next(row for row in rows if row.name == "Prompt registry (prompt_variables)")
    assert orphan.status is Status.FAIL
    assert "ghost" in orphan.detail
    assert "writer" not in orphan.detail


def test_doctor_online_values_for_a_plain_pin_fail(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_texts,
        prompt_variables={"writer": {"tone": "formal"}},
    )
    assert rows[0].status is Status.FAIL
    assert "no {{ }} placeholders" in rows[0].detail


def test_doctor_online_unfilled_selected_template_fails(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)  # single template pin: the instructions candidate
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_template_loader("Write a {{tone}} {{task}}."),
        prompt_variables={},
    )
    assert rows[0].status is Status.FAIL
    assert "tone, task" in rows[0].detail
    assert "supplies the instructions" in rows[0].detail


def test_doctor_online_unselected_template_stays_unfilled(tmp_path: Path) -> None:
    _write(
        tmp_path,
        'writer = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'
        'instructions = "main.prompts.system" # prompts:/main.prompts.system/3\n',
    )

    def load(uri: str) -> _Version:
        version = int(uri.rsplit("/", 1)[-1])
        return _Version("Hello {{ name }}" if version == 7 else "system text", version)

    rows = check_prompt_pins(tmp_path, online=True, auth_ok=True, loader=load, prompt_variables={})
    by_name = {row.name: row for row in rows}
    assert by_name["Prompt registry (writer)"].status is Status.OK
    assert "not the instructions pin, so it stays unfilled" in by_name["Prompt registry (writer)"].detail
    assert by_name["Prompt registry (instructions)"].status is Status.OK


def test_doctor_warns_on_single_brace_lookalikes(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(
        tmp_path, online=True, auth_ok=True, loader=_template_loader("Reply with {json_example}."),
        prompt_variables={},
    )
    assert rows[0].status is Status.WARN
    assert "json_example" in rows[0].detail
    assert "looks like a placeholder" in rows[0].detail


def test_doctor_template_values_unverified_without_the_agent(tmp_path: Path) -> None:
    """Deploy preflight never instantiates the agent, so the values cannot be checked there."""
    _write(tmp_path, _TEMPLATE_PIN)
    rows = check_prompt_pins(tmp_path, online=True, auth_ok=True, loader=_template_loader("Write {{tone}}."))
    assert rows[0].status is Status.WARN
    assert "unverified" in rows[0].detail


def test_doctor_offline_template_skips_without_loading(tmp_path: Path) -> None:
    _write(tmp_path, _TEMPLATE_PIN)

    def deny(uri: str) -> _Version:
        raise AssertionError(uri)

    rows = check_prompt_pins(
        tmp_path, online=False, auth_ok=True, loader=deny,
        prompt_variables={"writer": {"tone": "formal"}},
    )
    assert rows[0].status is Status.SKIP
    assert "registry not contacted" in rows[0].detail


def test_run_checks_passes_the_agent_prompt_variables_to_the_pin_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Doctor hands the loaded agent's declared values to the pin check."""
    import sys
    from types import ModuleType

    import apx_agent._prompt_pins as pins_module
    from apx_agent._doctor import run_checks

    _write(tmp_path, _TEMPLATE_PIN)
    (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "proof"\n')
    module = ModuleType("agent")
    module.agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
    monkeypatch.setitem(sys.modules, "agent", module)
    seen: dict[str, Any] = {}
    real = pins_module.check_prompt_pins

    def spy(project_root: Path, *, online: bool, auth_ok: bool, loader: Any = None, prompt_variables: Any = None) -> Any:
        seen["prompt_variables"] = prompt_variables
        return real(project_root, online=online, auth_ok=auth_ok, loader=loader, prompt_variables=prompt_variables)

    monkeypatch.setattr("apx_agent._prompt_pins.check_prompt_pins", spy)
    run_checks(tmp_path, online=False)
    assert seen["prompt_variables"] == {"writer": {"tone": "formal"}}
