"""Preview environments, stage 3 (#1319): Genie space copies and promote on merge."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner
from databricks.sdk.errors import NotFound

from apx_agent import _preview as pv
from apx_agent import _preview_genie as pgenie
from apx_agent import _genie_space_as_code as gs
from apx_agent.cli import main
from apx_agent.genie import GENIE_SPACE_OVERRIDES_ENV

HOST = "https://example-workspace.cloud.databricks.com"
MAIN_ID = "01ef0123456789abcdef0123456789ab"
COPY_ID = "02ef0123456789abcdef0123456789ab"


@pytest.fixture(autouse=True)
def _clean_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI/TTY guards must see a local shell: no CI markers, no head-ref leak."""
    for var in ("CI", "GITHUB_ACTIONS", "GITHUB_HEAD_REF"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# project fixtures
# ---------------------------------------------------------------------------

_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"

[tool.apx.preview]
genie_spaces = ["genie/sales.yml"]
"""

_PLAIN_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"
"""

_AGENT_PY = (
    "from apx_agent import LlmAgent, platform_tools\n"
    'agent = LlmAgent(name="proof", instructions="Be helpful.",\n'
    '                 tools=[*platform_tools("pricing", "user_pricing")])\n'
)

_AGENT_TOML = """\
schema_version = 1

[agent]
framework = "langgraph"
server = "agentbricks"

[session_store]
name = "apx-proof-sessions"

[auth.user]
required = true
additional_api_scopes = ["ai-gateway"]

[[tools]]
id = "pricing"
auth = "app"
[tools.source]
kind = "genie_agent"
space_id = "01ef0123456789abcdef0123456789ab"

[[tools]]
id = "user_pricing"
auth = "user"
[tools.source]
kind = "genie_agent"
space_id = "01ef0123456789abcdef0123456789ab"
"""

_PROMPT_PIN = (
    "\n[experimental.prompts]\n"
    'instructions = "main.prompts.writer" # prompts:/main.prompts.writer/3\n'
)


def _space() -> dict[str, Any]:
    return {"version": 2, "data_sources": {"tables": [{"identifier": "sales.analytics.orders"}]}}


def _config(**overrides: Any) -> gs.GenieSpaceConfig:
    values: dict[str, Any] = {
        "title": "Sales",
        "warehouse_id": "wh-1",
        "serialized_space": _space(),
        "deployments": {HOST: MAIN_ID},
    }
    values.update(overrides)
    return gs.GenieSpaceConfig(**values)


def _project(
    tmp_path: Path,
    *,
    prompt_pin: bool = False,
    recorded: bool = True,
    agent_toml: bool = True,
) -> Path:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT)
    (tmp_path / "agent.py").write_text(_AGENT_PY)
    genie_dir = tmp_path / "genie"
    genie_dir.mkdir()
    config = _config() if recorded else _config(deployments={})
    gs.dump_config(config, genie_dir / "sales.yml")
    if agent_toml:
        body = _AGENT_TOML + (_PROMPT_PIN if prompt_pin else "")
        (tmp_path / "agent.toml").write_text(body)
    return tmp_path


def _ctx(cwd: Path, *, slug: str = "feature-x") -> pv.PreviewContext:
    return pv.PreviewContext(
        base_app_name="proof", app_name="proof-feature-x", slug=slug,
        branch="feature/x", pr=None, bundle_target="dev", profile="ci",
        cwd=cwd, branch_ttl_seconds=86400,
    )


_PROVIDER = pgenie.GENIE_COPY_PROVIDER


def _live(space_id: str, title: str, *, warehouse: str = "wh-1", space: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        space_id=space_id, title=title, description="d",
        warehouse_id=warehouse, serialized_space=json.dumps(space if space is not None else _space()),
    )


class _FakeWs(NamedTuple):
    """The fake workspace plus its backing state — one opaque harness value."""

    ws: Any
    state: dict[str, Any]


def _fake_ws(*, with_main: bool = True) -> _FakeWs:
    """A stateful fake workspace: genie, apps, permissions — injected, no live calls."""
    state: dict[str, Any] = {"spaces": {}, "app": None}
    if with_main:
        state["spaces"][MAIN_ID] = _live(MAIN_ID, "Sales")
    ws = MagicMock(name="ws")
    ws.config.host = HOST + "/"

    def get_space(space_id: str, include_serialized_space: bool = False) -> Any:
        if space_id not in state["spaces"]:
            raise NotFound(f"no space {space_id}")
        return state["spaces"][space_id]

    def list_spaces(page_token: Any = None) -> Any:
        return SimpleNamespace(
            spaces=[SimpleNamespace(space_id=s.space_id, title=s.title) for s in state["spaces"].values()],
            next_page_token=None,
        )

    def create_space(**kwargs: Any) -> Any:
        space = SimpleNamespace(
            space_id=COPY_ID, title=kwargs["title"], description=kwargs.get("description"),
            warehouse_id=kwargs["warehouse_id"], serialized_space=kwargs["serialized_space"],
        )
        state["spaces"][COPY_ID] = space
        return space

    def trash_space(space_id: str) -> None:
        if space_id not in state["spaces"]:
            raise NotFound(f"no space {space_id}")
        del state["spaces"][space_id]

    def get_app(name: str) -> Any:
        if state["app"] is None:
            raise NotFound(name)
        return state["app"]

    ws.genie.get_space.side_effect = get_space
    ws.genie.list_spaces.side_effect = list_spaces
    ws.genie.create_space.side_effect = create_space
    ws.genie.trash_space.side_effect = trash_space
    ws.apps.get.side_effect = get_app
    ws.permissions.get.return_value = SimpleNamespace(access_control_list=[])
    return _FakeWs(ws, state)


def _no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "databricks.sdk.WorkspaceClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built during --dry-run")),
    )


# ---------------------------------------------------------------------------
# declared files
# ---------------------------------------------------------------------------


def test_provider_registry_order_prepares_uc_before_genie() -> None:
    names = [provider.name for provider in pv.PREVIEW_RESOURCE_PROVIDERS]
    assert names == ["lakebase-branch", "uc-clones", "genie-spaces"]


def test_resolve_files_reads_the_preview_table(tmp_path: Path) -> None:
    _project(tmp_path)
    assert pgenie.resolve_genie_space_files(tmp_path) == [tmp_path / "genie" / "sales.yml"]
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    assert pgenie.resolve_genie_space_files(tmp_path) == []


def test_resolve_files_rejects_a_non_list_and_a_missing_file(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\ngenie_spaces = "genie/sales.yml"\n'
    )
    with pytest.raises(click.ClickException, match="must be a list"):
        pgenie.resolve_genie_space_files(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\ngenie_spaces = ["genie/nope.yml"]\n'
    )
    with pytest.raises(click.ClickException, match="does not exist"):
        pgenie.resolve_genie_space_files(tmp_path)


# ---------------------------------------------------------------------------
# plan lines (side-effect free)
# ---------------------------------------------------------------------------


def test_plan_covers_copies_bind_grants_and_prompts(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    plan = _PROVIDER.plan(_ctx(tmp_path))
    assert "Sales [preview feature-x]" in plan
    assert "rewritten to the preview's UC clones when --clone-tables cloned them" in plan
    assert "main's tables otherwise" in plan
    assert "updated in place when the clone map changed" in plan
    assert "deployments" in plan  # the file and its deployments stay unchanged
    assert "reused on re-up" in plan
    assert GENIE_SPACE_OVERRIDES_ENV in plan
    assert "agent.toml" in plan and "restored byte-for-byte" in plan
    assert 'auth = "app"' in plan
    assert "printed, never granted" in plan
    assert "prompts:/main.prompts.writer/3" in plan
    assert "new numbered version" in plan and "never an alias" in plan


def test_plan_without_files_skips_silently(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    assert "no declared Genie space files" in _PROVIDER.plan(_ctx(tmp_path))
    assert "no space copies to delete" in _PROVIDER.down_plan(_ctx(tmp_path))


def test_down_plan_names_the_copy_and_the_marker_guard(tmp_path: Path) -> None:
    _project(tmp_path)
    down_plan = _PROVIDER.down_plan(_ctx(tmp_path))
    assert "delete copy 'Sales [preview feature-x]'" in down_plan
    assert "refuse any space without the [preview] marker" in down_plan


# ---------------------------------------------------------------------------
# prepare: create, reuse, bind
# ---------------------------------------------------------------------------


def test_prepare_creates_one_copy_and_returns_the_bind_env(tmp_path: Path) -> None:
    _project(tmp_path)
    before = (tmp_path / "genie" / "sales.yml").read_bytes()
    ws, _state = _fake_ws()
    env = _PROVIDER.prepare(_ctx(tmp_path), ws)
    create = ws.genie.create_space.call_args.kwargs
    assert create["title"] == "Sales [preview feature-x]"
    assert create["warehouse_id"] == "wh-1"
    assert json.loads(create["serialized_space"]) == _space()  # no clone map: main's identifiers stay
    assert json.loads(env[GENIE_SPACE_OVERRIDES_ENV]) == {MAIN_ID: COPY_ID}
    ws.genie.update_space.assert_not_called()  # main's recorded space is never updated
    assert (tmp_path / "genie" / "sales.yml").read_bytes() == before  # committed YAML unchanged


def test_prepare_reuses_the_copy_on_reup(tmp_path: Path) -> None:
    _project(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    env = _PROVIDER.prepare(_ctx(tmp_path), ws)
    ws.genie.create_space.assert_not_called()
    ws.genie.update_space.assert_not_called()
    assert json.loads(env[GENIE_SPACE_OVERRIDES_ENV]) == {MAIN_ID: COPY_ID}


def test_prepare_without_files_makes_no_genie_calls(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    ws = MagicMock()
    assert _PROVIDER.prepare(_ctx(tmp_path), ws) == {}
    ws.genie.list_spaces.assert_not_called()
    ws.genie.create_space.assert_not_called()


def test_overrides_from_env_pairs_roundtrip() -> None:
    pairs = ("APX_PREVIEW=1", f"{GENIE_SPACE_OVERRIDES_ENV}={json.dumps({MAIN_ID: COPY_ID})}")
    assert pgenie.overrides_from_env_pairs(pairs) == {MAIN_ID: COPY_ID}
    assert pgenie.overrides_from_env_pairs(("A=B",)) == {}
    assert pgenie.overrides_from_env_pairs((f"{GENIE_SPACE_OVERRIDES_ENV}=not-json",)) == {}


# ---------------------------------------------------------------------------
# binding: the staged agent.toml rewrite and the factory override
# ---------------------------------------------------------------------------


def test_staged_space_bindings_rewrites_and_restores(tmp_path: Path) -> None:
    _project(tmp_path)
    path = tmp_path / "agent.toml"
    original = path.read_bytes()
    with pgenie.staged_space_bindings(tmp_path, {MAIN_ID: COPY_ID}):
        staged = path.read_text()
        assert COPY_ID in staged and MAIN_ID not in staged
    assert path.read_bytes() == original


def test_staged_space_bindings_restores_on_error(tmp_path: Path) -> None:
    _project(tmp_path)
    path = tmp_path / "agent.toml"
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="boom"):
        with pgenie.staged_space_bindings(tmp_path, {MAIN_ID: COPY_ID}):
            raise RuntimeError("boom")
    assert path.read_bytes() == original


def test_staged_space_bindings_is_a_noop_without_overrides(tmp_path: Path) -> None:
    _project(tmp_path)
    path = tmp_path / "agent.toml"
    original = path.read_bytes()
    with pgenie.staged_space_bindings(tmp_path, {}):
        assert path.read_bytes() == original
    assert path.read_bytes() == original


def test_apply_space_override_rebinds_only_inside_a_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import genie as genie_mod

    monkeypatch.setenv(GENIE_SPACE_OVERRIDES_ENV, json.dumps({MAIN_ID: COPY_ID}))
    assert genie_mod.apply_space_override(MAIN_ID) == COPY_ID
    assert genie_mod.apply_space_override("03ef0123456789abcdef0123456789ab") == "03ef0123456789abcdef0123456789ab"
    monkeypatch.delenv(GENIE_SPACE_OVERRIDES_ENV)
    assert genie_mod.apply_space_override(MAIN_ID) == MAIN_ID
    monkeypatch.setenv(GENIE_SPACE_OVERRIDES_ENV, "{malformed")
    assert genie_mod.apply_space_override(MAIN_ID) == MAIN_ID


def test_factories_rebind_their_space_resource_inside_a_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import genie as genie_mod
    from apx_agent._resources import get_resources

    monkeypatch.setenv(GENIE_SPACE_OVERRIDES_ENV, json.dumps({MAIN_ID: COPY_ID}))
    for factory in (genie_mod.genie_tool, genie_mod.genie_query_tool, genie_mod.genie_agent_tool):
        tool = factory(MAIN_ID)
        bound = [spec.identifier for spec in get_resources(tool) if spec.kind == "genie_space"]
        assert bound == [COPY_ID], factory.__name__
    monkeypatch.delenv(GENIE_SPACE_OVERRIDES_ENV)
    tool = genie_mod.genie_tool(MAIN_ID)
    assert [spec.identifier for spec in get_resources(tool) if spec.kind == "genie_space"] == [MAIN_ID]


# ---------------------------------------------------------------------------
# up: grants for auth = "app" bindings only
# ---------------------------------------------------------------------------


def _patch_grant_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apx_agent._doctor._can_use_warehouse", lambda ws, wid, principal: False)
    monkeypatch.setattr("apx_agent._registry.held_privileges", lambda *a, **k: set())


def test_up_grants_the_copy_for_app_bindings_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    _project(tmp_path)  # one auth = "app" binding and one auth = "user" binding on MAIN_ID
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    state["app"] = SimpleNamespace(service_principal_client_id="sp-1")
    _patch_grant_reads(monkeypatch)
    _PROVIDER.up(_ctx(tmp_path), ws)
    # CAN RUN granted on the COPY for the app principal — never on main, never for auth = "user"
    assert [call.args[:2] for call in ws.permissions.update.call_args_list] == [("genie", COPY_ID)]
    # CAN USE granted on the copy's warehouse
    assert ws.warehouses.update_permissions.call_args.args[0] == "wh-1"
    # table/volume GRANTs are printed, never executed
    err = capsys.readouterr().err
    assert "previews never grant tables or volumes" in err
    assert "GRANT SELECT ON TABLE `sales`.`analytics`.`orders` TO `sp-1`" in err
    ws.grants.update.assert_not_called()


def test_up_regrants_only_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    _project(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    state["app"] = SimpleNamespace(service_principal_client_id="sp-1")
    # the copy already gives the principal CAN RUN, and the warehouse CAN USE
    entry = SimpleNamespace(
        user_name=None, group_name=None, service_principal_name="sp-1",
        all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value="CAN_RUN"))],
    )
    ws.permissions.get.return_value = SimpleNamespace(access_control_list=[entry])
    monkeypatch.setattr("apx_agent._doctor._can_use_warehouse", lambda ws, wid, principal: True)
    monkeypatch.setattr("apx_agent._registry.held_privileges", lambda *a, **k: {"ALL_PRIVILEGES"})
    _PROVIDER.up(_ctx(tmp_path), ws)
    ws.permissions.update.assert_not_called()
    ws.warehouses.update_permissions.assert_not_called()


def test_up_without_a_principal_fails_loudly(tmp_path: Path) -> None:
    _project(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    state["app"] = SimpleNamespace(service_principal_client_id=None)
    with pytest.raises(click.ClickException, match="has no service principal"):
        _PROVIDER.up(_ctx(tmp_path), ws)


# ---------------------------------------------------------------------------
# down: delete, idempotence, marker guard
# ---------------------------------------------------------------------------


def test_down_deletes_the_copy_and_keeps_main(tmp_path: Path) -> None:
    _project(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    _PROVIDER.down(_ctx(tmp_path), ws)
    assert COPY_ID not in state["spaces"]
    assert MAIN_ID in state["spaces"]


def test_down_tolerates_an_already_deleted_copy(tmp_path: Path) -> None:
    _project(tmp_path)
    ws, _state = _fake_ws()
    _PROVIDER.down(_ctx(tmp_path), ws)
    ws.genie.trash_space.assert_not_called()


def test_down_without_files_is_a_quiet_noop(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    ws = MagicMock()
    _PROVIDER.down(_ctx(tmp_path), ws)
    ws.genie.list_spaces.assert_not_called()
    ws.genie.trash_space.assert_not_called()


# ---------------------------------------------------------------------------
# prompt override: register changed instructions, pin only the preview
# ---------------------------------------------------------------------------


def test_plan_prompt_override_reads_the_instruction_pin(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    plan = pgenie.plan_prompt_override(tmp_path)
    assert plan is not None
    assert (plan.key, plan.name, plan.uri) == ("instructions", "main.prompts.writer", "prompts:/main.prompts.writer/3")
    assert plan.instructions == "Be helpful."
    (tmp_path / "agent.toml").write_text(_AGENT_TOML)  # no [experimental.prompts]
    assert pgenie.plan_prompt_override(tmp_path) is None


def test_prepare_prompt_override_registers_a_new_numbered_version(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    env = pgenie.prepare_prompt_override(
        tmp_path,
        loader=lambda uri: SimpleNamespace(template="Old text.", version=3),
        register=lambda name, template: SimpleNamespace(version=4),
    )
    assert env == {"APX_PROMPT_PINS": json.dumps({"instructions": "prompts:/main.prompts.writer/4"})}
    # the committed pin stands — only the preview deploy is re-pinned
    assert "prompts:/main.prompts.writer/3" in (tmp_path / "agent.toml").read_text()


def test_prepare_prompt_override_noops_when_the_pin_is_current(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)

    def deny_register(name: str, template: str) -> Any:
        raise AssertionError("register ran for an unchanged pin")

    env = pgenie.prepare_prompt_override(
        tmp_path,
        loader=lambda uri: SimpleNamespace(template="Be helpful.", version=3),
        register=deny_register,
    )
    assert env == {}


def test_prepare_prompt_override_skips_a_template_pin(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    env = pgenie.prepare_prompt_override(
        tmp_path,
        loader=lambda uri: SimpleNamespace(template="Hello {{ name }}", version=3),
        register=lambda name, template: SimpleNamespace(version=4),
    )
    assert env == {}


def test_prompt_override_ignores_alias_bindings(tmp_path: Path) -> None:
    _project(tmp_path)
    (tmp_path / "agent.toml").write_text(
        _AGENT_TOML + '\n[experimental.prompts]\ninstructions = "main.prompts.writer" # prompts:/main.prompts.writer@production\n'
    )
    assert pgenie.plan_prompt_override(tmp_path) is None
    assert pgenie.prepare_prompt_override(tmp_path) == {}
    assert pgenie.promote_instruction(tmp_path) is None


# ---------------------------------------------------------------------------
# promote
# ---------------------------------------------------------------------------


def test_promote_spaces_pushes_to_the_recorded_space(tmp_path: Path) -> None:
    _project(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][MAIN_ID] = _live(MAIN_ID, "Sales", space={"version": 2})  # main is behind the branch
    results = pgenie.promote_spaces(tmp_path, ws)
    assert [(path.name, result.action, result.space_id) for path, result in results] == [("sales.yml", "update", MAIN_ID)]
    args, kwargs = ws.genie.update_space.call_args
    assert args == (MAIN_ID,)
    assert set(kwargs) <= {"title", "description", "warehouse_id", "serialized_space"}  # definition only
    assert json.loads(kwargs["serialized_space"]) == _space()
    ws.genie.create_space.assert_not_called()  # never creates
    ws.genie.trash_space.assert_not_called()  # never deletes — no preview data is promoted


def test_promote_spaces_fails_clearly_without_a_recorded_id(tmp_path: Path) -> None:
    _project(tmp_path, recorded=False)
    ws, _state = _fake_ws()
    with pytest.raises(click.ClickException, match="no space id recorded"):
        pgenie.promote_spaces(tmp_path, ws)
    ws.genie.create_space.assert_not_called()


def test_promote_instruction_registers_and_opens_the_pin_pr(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    commands: list[list[str]] = []

    def runner(cmd: list[str], cwd: Path) -> str:
        commands.append(cmd)
        return "https://github.com/example-org/repo/pull/9\n"

    url = pgenie.promote_instruction(
        tmp_path,
        loader=lambda uri: SimpleNamespace(template="Old text.", version=3),
        register=lambda name, template: SimpleNamespace(version=4),
        runner=runner,
    )
    assert url == "https://github.com/example-org/repo/pull/9"
    assert [cmd[0] for cmd in commands] == ["git", "git", "git", "gh"]
    assert commands[-1][:2] == ["gh", "pr"]
    assert not any(cmd[:2] == ["git", "merge"] for cmd in commands)  # never merges
    # the pin bump is a new numbered version of the same prompt — never an alias
    text = (tmp_path / "agent.toml").read_text()
    assert "prompts:/main.prompts.writer/4" in text and "@production" not in text


def test_promote_instruction_noops_when_the_pin_is_current(tmp_path: Path) -> None:
    _project(tmp_path, prompt_pin=True)
    assert (
        pgenie.promote_instruction(tmp_path, loader=lambda uri: SimpleNamespace(template="Be helpful.", version=3))
        is None
    )


def test_promote_instruction_refuses_a_template_pin(tmp_path: Path) -> None:
    """#1350: promotion would register the branch text and strip the placeholders."""
    _project(tmp_path, prompt_pin=True)

    def register(name: str, template: str) -> SimpleNamespace:
        raise AssertionError("a template pin must never reach the registry")

    def runner(cmd: list[str], cwd: Path) -> str:
        raise AssertionError("a template pin must never reach git/gh")

    with pytest.raises(click.ClickException, match="strip"):
        pgenie.promote_instruction(
            tmp_path,
            loader=lambda uri: SimpleNamespace(template="Old {{ tone }} text.", version=3),
            register=register,
            runner=runner,
        )


def test_prepare_prompt_override_treats_single_brace_text_as_plain(tmp_path: Path) -> None:
    """#1350: a {name} lookalike is literal text, so the pin is overridable like any plain prompt."""
    _project(tmp_path, prompt_pin=True)
    registered: list[str] = []
    env = pgenie.prepare_prompt_override(
        tmp_path,
        loader=lambda uri: SimpleNamespace(template="Old text. {json_example}", version=3),
        register=lambda name, template: registered.append(template) or SimpleNamespace(version=4),
    )
    assert registered == ["Be helpful."]
    assert json.loads(env["APX_PROMPT_PINS"]) == {"instructions": "prompts:/main.prompts.writer/4"}


def test_pr_is_merged(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], cwd: Path) -> str:
        calls.append(cmd)
        return "true"

    assert pgenie.pr_is_merged(12, tmp_path, runner=runner) is True
    assert calls == [["gh", "pr", "view", "12", "--json", "merged", "--jq", ".merged"]]
    assert pgenie.pr_is_merged(12, tmp_path, runner=lambda cmd, cwd: "false") is False
    with pytest.raises(click.ClickException, match="refusing to promote"):
        pgenie.pr_is_merged(12, tmp_path, runner=lambda cmd, cwd: (_ for _ in ()).throw(RuntimeError("no gh")))


# ---------------------------------------------------------------------------
# CLI: preview up / down / promote
# ---------------------------------------------------------------------------


def test_up_dry_run_prints_the_genie_plan_and_makes_no_workspace_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, prompt_pin=True)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Sales [preview feature-x]" in result.output
    assert GENIE_SPACE_OVERRIDES_ENV in result.output
    assert 'auth = "app"' in result.output
    assert "printed, never granted" in result.output
    assert "prompts:/main.prompts.writer/3" in result.output


def test_down_dry_run_lists_the_copy_deletes_and_makes_no_workspace_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "delete copy 'Sales [preview feature-x]'" in result.output
    assert "refuse any space without the [preview] marker" in result.output


def test_up_creates_the_copy_stages_and_restores_agent_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws, state = _fake_ws()
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)
    _patch_grant_reads(monkeypatch)
    toml_before = (tmp_path / "agent.toml").read_bytes()
    space_file_before = (tmp_path / "genie" / "sales.yml").read_bytes()
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str:
        captured.update(kwargs)
        captured["_staged_toml"] = (tmp_path / "agent.toml").read_text()
        state["app"] = SimpleNamespace(service_principal_client_id="sp-1")
        return "https://preview.example.com"

    monkeypatch.setattr("apx_agent.cli._deploy_apps", fake_deploy)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    # one copy created, preview-titled, same serialized_space; main never updated
    create = ws.genie.create_space.call_args.kwargs
    assert create["title"] == "Sales [preview feature-x]"
    assert json.loads(create["serialized_space"]) == _space()
    ws.genie.update_space.assert_not_called()
    # the bind env points the preview at the copy, not main
    env = dict(pair.split("=", 1) for pair in captured["env_pairs"])
    assert json.loads(env[GENIE_SPACE_OVERRIDES_ENV]) == {MAIN_ID: COPY_ID}
    # the agent.toml bindings were staged at the copy for the deploy and restored byte-for-byte
    assert COPY_ID in captured["_staged_toml"] and MAIN_ID not in captured["_staged_toml"]
    assert (tmp_path / "agent.toml").read_bytes() == toml_before
    # the committed space file and its deployments are untouched
    assert (tmp_path / "genie" / "sales.yml").read_bytes() == space_file_before
    # grants ran for the app principal on the copy (auth = "app" only)
    assert [call.args[:2] for call in ws.permissions.update.call_args_list] == [("genie", COPY_ID)]


def test_up_registers_and_pins_the_preview_when_instructions_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, prompt_pin=True)
    monkeypatch.chdir(tmp_path)
    ws, state = _fake_ws()
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)
    _patch_grant_reads(monkeypatch)
    monkeypatch.setattr(
        "apx_agent._prompt_pins._default_loader",
        lambda uri: SimpleNamespace(template="Old text.", version=3),
    )
    registered: dict[str, Any] = {}

    def fake_register(name: str, template: str) -> Any:
        registered.update(name=name, template=template)
        return SimpleNamespace(version=4)

    monkeypatch.setattr("apx_agent._prompt_pins._default_register", fake_register)
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str:
        captured.update(kwargs)
        state["app"] = SimpleNamespace(service_principal_client_id="sp-1")
        return "https://preview.example.com"

    monkeypatch.setattr("apx_agent.cli._deploy_apps", fake_deploy)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    # the branch text was registered as a new numbered version and only the preview is pinned to it
    assert registered == {"name": "main.prompts.writer", "template": "Be helpful."}
    env = dict(pair.split("=", 1) for pair in captured["env_pairs"])
    assert json.loads(env["APX_PROMPT_PINS"]) == {"instructions": "prompts:/main.prompts.writer/4"}
    assert "prompts:/main.prompts.writer/3" in (tmp_path / "agent.toml").read_text()


def test_down_deletes_the_copy_even_when_the_app_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][COPY_ID] = _live(COPY_ID, "Sales [preview feature-x]")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    args = ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "nothing to do" in result.output  # the app is already gone
    assert COPY_ID not in state["spaces"]  # ... but the copy is still deleted
    assert MAIN_ID in state["spaces"]
    again = CliRunner().invoke(main, args)
    assert again.exit_code == 0, again.output  # idempotent


def test_promote_dry_run_prints_the_diff_and_pin_bump_without_any_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, prompt_pin=True)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    monkeypatch.setattr(
        "apx_agent._prompt_pins._run_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("git/gh ran during --dry-run")),
    )
    result = CliRunner().invoke(main, ["preview", "promote", "--pr", "12", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "verify PR #12 is merged" in result.output
    assert "sales.yml" in result.output
    assert MAIN_ID in result.output  # the recorded space it would update
    assert "never create, never delete" in result.output
    assert "document that would be pushed" in result.output
    assert '"identifier": "sales.analytics.orders"' in result.output  # the Genie diff
    assert "pin-bump PR" in result.output and "never an alias" in result.output
    assert "never touches preview data" in result.output


def test_promote_merged_pushes_the_recorded_space_and_opens_the_pin_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, prompt_pin=True)
    monkeypatch.chdir(tmp_path)
    ws, state = _fake_ws()
    state["spaces"][MAIN_ID] = _live(MAIN_ID, "Sales", space={"version": 2})  # main is behind
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr(
        "apx_agent._prompt_pins._default_loader",
        lambda uri: SimpleNamespace(template="Old text.", version=3),
    )
    monkeypatch.setattr("apx_agent._prompt_pins._default_register", lambda name, template: SimpleNamespace(version=4))
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], cwd: Path) -> str:
        commands.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return "true"
        if cmd[:3] == ["gh", "pr", "create"]:
            return "https://github.com/example-org/repo/pull/9\n"
        return ""

    monkeypatch.setattr("apx_agent._prompt_pins._run_command", fake_run)
    result = CliRunner().invoke(main, ["preview", "promote", "--pr", "12", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    # main's recorded space updated in place, definition only; never created or deleted
    args, kwargs = ws.genie.update_space.call_args
    assert args == (MAIN_ID,)
    assert set(kwargs) <= {"title", "description", "warehouse_id", "serialized_space"}
    assert json.loads(kwargs["serialized_space"]) == _space()
    ws.genie.create_space.assert_not_called()
    ws.genie.trash_space.assert_not_called()
    # the pin-bump PR was opened through git/gh — opened, never merged
    assert ["gh", "pr", "view", "12", "--json", "merged", "--jq", ".merged"] in commands
    assert any(cmd[:3] == ["gh", "pr", "create"] for cmd in commands)
    assert not any(cmd[:2] == ["git", "merge"] for cmd in commands)
    assert "pin-bump PR: https://github.com/example-org/repo/pull/9" in result.output
    assert "prompts:/main.prompts.writer/4" in (tmp_path / "agent.toml").read_text()


def test_promote_closed_unmerged_is_a_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, prompt_pin=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("apx_agent._prompt_pins._run_command", lambda cmd, cwd: "false")
    _no_workspace(monkeypatch)  # not even the workspace client is built
    result = CliRunner().invoke(main, ["preview", "promote", "--pr", "12", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    assert "closed without merging" in result.output
    assert "nothing to promote" in result.output


def test_promote_fails_clearly_without_a_recorded_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, recorded=False)
    monkeypatch.chdir(tmp_path)
    ws, _state = _fake_ws()
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    result = CliRunner().invoke(main, ["preview", "promote", "--profile", "ci"])
    assert result.exit_code != 0
    assert "no space id recorded" in result.output
    ws.genie.create_space.assert_not_called()
