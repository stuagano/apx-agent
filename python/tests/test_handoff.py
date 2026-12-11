"""Hand off to a Databricks supervisor: plan and generate (#1325).

All workspace clients are injected fakes; no live workspace. The
supervisor-agents SDK surface is the installed one (it has the GenieSpace
tool type) except in the missing-type test, which swaps in a fake module.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from apx_agent import _handoff
from apx_agent._genie_access import ProjectPlan, SpaceBinding, SpaceReport
from apx_agent._handoff import (
    GenerateResult,
    HandoffPlan,
    build_handoff_plan,
    generate_handoff,
    sync_genie_tools,
)
from apx_agent._resources import ResourceSpec
from apx_agent.cli import main

SPACE = "01ef0123456789abcdef0123456789ab"
SPACE2 = "02ef0123456789abcdef0123456789ab"
BARE = 'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n'
GENIE_APP = f'\n[[tools]]\nid = "sales"\nauth = "app"\n[tools.source]\nkind = "genie_agent"\nspace_id = "{SPACE}"\n'
GENIE_ONE = '\n[[tools]]\nid = "one"\nauth = "user"\n[tools.source]\nkind = "genie_one"\n'


def _space(
    *,
    space_id: str = SPACE,
    title: str | None = "Sales",
    description: str | None = "Questions about sales orders and revenue.",
    serialized: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        space_id=space_id,
        title=title,
        description=description,
        warehouse_id="wh-1",
        serialized_space=serialized,
    )


def _ws(spaces: dict[str, Any], *, existing_tools: list[Any] | None = None,
        user: str | None = "me@example.com") -> MagicMock:
    ws = MagicMock()
    ws.genie.get_space.side_effect = lambda space_id, **kwargs: spaces[space_id]
    ws.current_user.me.return_value = SimpleNamespace(user_name=user)
    ws.supervisor_agents.list_tools.side_effect = (
        lambda parent: iter(list(existing_tools) if existing_tools else [])
    )
    ws.supervisor_agents.get_supervisor_agent.return_value = SimpleNamespace(
        supervisor_agent_id="sup-1", display_name="Sales supervisor", endpoint_name="sup-endpoint",
    )
    return ws


@pytest.fixture
def clean_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every space passes the #1316 checks unless a test overrides this."""
    monkeypatch.setattr(
        "apx_agent._genie_access.inspect_space",
        lambda ws, binding, principal: SpaceReport(binding, principal),
    )


def _toml_project(tmp_path: Path, *tool_blocks: str) -> Path:
    (tmp_path / "agent.toml").write_text(BARE + "".join(tool_blocks))
    return tmp_path


# ---------------------------------------------------------------------------
# The plan: inventory, titles, descriptions, proposals, genie one, unresolved
# ---------------------------------------------------------------------------


def test_plan_reads_title_and_description_from_agent_toml(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    ws = _ws({SPACE: _space()})
    plan = build_handoff_plan(root, ws=ws)
    assert len(plan.tools) == 1
    tool = plan.tools[0]
    assert tool.space_id == SPACE
    assert tool.title == "Sales"
    assert tool.description == "Questions about sales orders and revenue."
    assert tool.proposed is False
    assert tool.tool_id == "genie_sales"
    assert 'agent.toml tool' in tool.origin
    assert plan.genie_one == () and plan.unresolved == ()


def test_plan_covers_every_declaration_style(tmp_path: Path, clean_access: None) -> None:
    """agent.toml, the Python factories / DataAgent / YAML (plan specs) all land in one plan."""
    root = _toml_project(tmp_path, GENIE_APP)
    factory_spec = ResourceSpec("genie_space", SPACE2)
    ws = _ws({SPACE: _space(), SPACE2: _space(space_id=SPACE2, title="Orders")})
    plan = build_handoff_plan(root, ws=ws, user_specs=[factory_spec])
    by_space = {tool.space_id: tool for tool in plan.tools}
    assert set(by_space) == {SPACE, SPACE2}
    assert by_space[SPACE].tool_id == "genie_sales"
    assert by_space[SPACE2].tool_id == "genie_orders"


def test_plan_dedupes_a_space_declared_for_both_identities(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    ws = _ws({SPACE: _space()})
    plan = build_handoff_plan(
        root, ws=ws, service_specs=[ResourceSpec("genie_space", SPACE)],
    )
    assert len(plan.tools) == 1


def test_empty_description_is_flagged_with_a_proposal(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    ws = _ws({SPACE: _space(description=None)})
    plan = build_handoff_plan(root, ws=ws)
    tool = plan.tools[0]
    assert tool.proposed is True
    assert "Sales" in tool.description


def test_proposal_uses_the_spaces_own_text(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    serialized = (
        '{"version": 2, "instructions": {"text_instructions": '
        '[{"content": "Use the orders tables; revenue is net of returns."}]}}'
    )
    ws = _ws({SPACE: _space(description="", serialized=serialized)})
    plan = build_handoff_plan(root, ws=ws)
    tool = plan.tools[0]
    assert tool.proposed is True
    assert "revenue is net of returns" in tool.description


def test_genie_one_is_listed_as_not_handoffable(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_ONE)
    plan = build_handoff_plan(root, ws=_ws({}))
    assert plan.tools == ()
    assert len(plan.genie_one) == 1
    assert "one" in plan.genie_one[0]


def test_unresolved_space_ids_are_listed(tmp_path: Path, clean_access: None,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APX_UNSET_SPACE", raising=False)
    root = _toml_project(tmp_path)
    plan = build_handoff_plan(
        root, ws=_ws({}), user_specs=[ResourceSpec("genie_space", "$APX_UNSET_SPACE")],
    )
    assert plan.tools == ()
    assert len(plan.unresolved) == 1
    assert "not statically resolvable" in plan.unresolved[0]


def test_unreadable_space_is_listed_not_tooled(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    ws = MagicMock()
    ws.genie.get_space.side_effect = RuntimeError("boom")
    ws.current_user.me.return_value = SimpleNamespace(user_name="me@example.com")
    plan = build_handoff_plan(root, ws=ws)
    assert plan.tools == ()
    assert plan.spaces[0].error is not None
    assert plan.findings[0].status == "unknown"


def test_plan_records_access_findings_for_the_invoking_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def report(ws: Any, binding: SpaceBinding, principal: str) -> SpaceReport:
        found = SpaceReport(binding, principal)
        found.missing.append("CAN RUN on the space")
        return found

    monkeypatch.setattr("apx_agent._genie_access.inspect_space", report)
    root = _toml_project(tmp_path, GENIE_APP)
    plan = build_handoff_plan(root, ws=_ws({SPACE: _space()}))
    assert plan.principal == "me@example.com"
    assert plan.findings[0].status == "fail"
    assert "CAN RUN on the space" in plan.findings[0].detail


def test_plan_creates_nothing(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    ws = _ws({SPACE: _space()})
    build_handoff_plan(root, ws=ws)
    ws.supervisor_agents.create_supervisor_agent.assert_not_called()
    ws.supervisor_agents.create_tool.assert_not_called()
    ws.supervisor_agents.update_tool.assert_not_called()


def test_default_instructions_route_on_the_tool_descriptions(tmp_path: Path, clean_access: None) -> None:
    root = _toml_project(tmp_path, GENIE_APP)
    plan = build_handoff_plan(root, ws=_ws({SPACE: _space()}), name="Sales supervisor")
    assert plan.supervisor_name == "Sales supervisor"
    assert "genie_sales" in plan.supervisor_instructions
    assert "Questions about sales orders" in plan.supervisor_instructions


# ---------------------------------------------------------------------------
# generate: create / update / unchanged / conflict — never delete
# ---------------------------------------------------------------------------


def _plan_with_tools(*tools: _handoff.HandoffToolPlan) -> HandoffPlan:
    return HandoffPlan(
        supervisor_name="Sales supervisor",
        supervisor_description="desc",
        supervisor_instructions="route",
        tools=tuple(tools),
        spaces=(),
        findings=(),
        genie_one=(),
        unresolved=(),
        principal=None,
    )


def _tool(space_id: str = SPACE, title: str = "Sales",
          description: str = "Questions about sales orders.") -> _handoff.HandoffToolPlan:
    return _handoff.HandoffToolPlan(
        tool_id="genie_sales", space_id=space_id, title=title,
        description=description, proposed=False, origin="test",
    )


def test_generate_creates_supervisor_and_one_tool_per_space() -> None:
    ws = _ws({})
    ws.supervisor_agents.create_supervisor_agent.return_value = SimpleNamespace(
        supervisor_agent_id="sup-new"
    )
    plan = _plan_with_tools(_tool())
    result = generate_handoff(plan, ws=ws)
    assert result.supervisor_created is True
    assert result.supervisor_id == "sup-new"
    ws.supervisor_agents.create_supervisor_agent.assert_called_once()
    created = ws.supervisor_agents.create_tool.call_args
    assert created.kwargs["parent"] == "supervisor-agents/sup-new"
    assert created.kwargs["tool_id"] == "genie_sales"
    tool = created.kwargs["tool"]
    assert tool.tool_type == "genie_space"
    assert tool.genie_space.id == SPACE
    assert tool.description == "Questions about sales orders."
    assert [outcome.action for outcome in result.outcomes] == ["created"]


def test_generate_reuses_an_existing_supervisor() -> None:
    ws = _ws({})
    plan = _plan_with_tools(_tool())
    result = generate_handoff(plan, ws=ws, supervisor_id="sup-1")
    assert result.supervisor_created is False
    assert result.supervisor_id == "sup-1"
    ws.supervisor_agents.create_supervisor_agent.assert_not_called()
    ws.supervisor_agents.get_supervisor_agent.assert_called_once_with(
        name="supervisor-agents/sup-1"
    )


def test_generate_fails_clearly_when_the_saved_supervisor_is_gone() -> None:
    ws = _ws({})
    ws.supervisor_agents.get_supervisor_agent.side_effect = RuntimeError("not found")
    with pytest.raises(_handoff.HandoffError, match="could not be read"):
        generate_handoff(_plan_with_tools(_tool()), ws=ws, supervisor_id="sup-gone")
    ws.supervisor_agents.create_tool.assert_not_called()


def test_sync_is_idempotent_on_rerun() -> None:
    existing = SimpleNamespace(tool_id="genie_sales", description="Questions about sales orders.",
                               genie_space=SimpleNamespace(id=SPACE))
    ws = _ws({}, existing_tools=[existing])
    outcomes = sync_genie_tools(ws, "sup-1", (_tool(),))
    assert [outcome.action for outcome in outcomes] == ["unchanged"]
    ws.supervisor_agents.create_tool.assert_not_called()
    ws.supervisor_agents.update_tool.assert_not_called()


def test_sync_updates_a_changed_description() -> None:
    existing = SimpleNamespace(tool_id="genie_sales", description="old description",
                               genie_space=SimpleNamespace(id=SPACE))
    ws = _ws({}, existing_tools=[existing])
    outcomes = sync_genie_tools(ws, "sup-1", (_tool(),))
    assert [outcome.action for outcome in outcomes] == ["updated"]
    call = ws.supervisor_agents.update_tool.call_args
    assert call.kwargs["name"] == "supervisor-agents/sup-1/tools/genie_sales"
    assert call.kwargs["tool"].description == "Questions about sales orders."


def test_sync_reports_a_conflicting_tool_id_and_never_deletes() -> None:
    existing = SimpleNamespace(tool_id="genie_sales", description="whatever",
                               genie_space=SimpleNamespace(id=SPACE2))
    ws = _ws({}, existing_tools=[existing])
    outcomes = sync_genie_tools(ws, "sup-1", (_tool(),))
    assert [outcome.action for outcome in outcomes] == ["conflict"]
    assert outcomes[0].detail is not None
    assert "never deleted" in outcomes[0].detail
    ws.supervisor_agents.create_tool.assert_not_called()
    ws.supervisor_agents.update_tool.assert_not_called()
    ws.supervisor_agents.delete_tool.assert_not_called()


def test_genie_space_publisher_missing_sdk_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """An SDK without the GenieSpace type fails with the friendly upgrade message."""
    fake_module = SimpleNamespace(Tool=MagicMock, SupervisorAgent=MagicMock)
    monkeypatch.setitem(sys.modules, "databricks.sdk.service.supervisoragents", fake_module)
    import databricks.sdk.service as service

    monkeypatch.setattr(service, "supervisoragents", fake_module, raising=False)
    from apx_agent._publish import publish_genie_space_to_supervisor

    with pytest.raises(ImportError, match="GenieSpace"):
        publish_genie_space_to_supervisor(
            supervisor_agent_id="sup-1", space_id=SPACE,
            description="desc", ws=MagicMock(),
        )


def test_genie_space_publisher_builds_the_tool() -> None:
    from apx_agent._publish import publish_genie_space_to_supervisor

    ws = MagicMock()
    publish_genie_space_to_supervisor(
        supervisor_agent_id="sup-1", space_id=SPACE, description="desc", tool_id="genie_sales", ws=ws,
    )
    call = ws.supervisor_agents.create_tool.call_args
    assert call.kwargs["parent"] == "supervisor-agents/sup-1"
    assert call.kwargs["tool_id"] == "genie_sales"
    assert call.kwargs["tool"].tool_type == "genie_space"
    assert call.kwargs["tool"].genie_space.id == SPACE


# ---------------------------------------------------------------------------
# CLI: handoff plan / generate
# ---------------------------------------------------------------------------


def _cli_harness(monkeypatch: pytest.MonkeyPatch, ws: MagicMock,
                 name: str = "proof", user_resources: tuple = ()) -> None:
    from apx_agent import cli

    monkeypatch.setattr(cli, "_require_sdk", lambda profile: ws)
    monkeypatch.setattr(
        "apx_agent._genie_access.load_project_plan",
        lambda cwd, client: ProjectPlan(
            None,
            SimpleNamespace(user_resources=user_resources, service_resources=()),
            SimpleNamespace(name=name),
        ),
    )
    monkeypatch.setattr(
        "apx_agent._genie_access.inspect_space",
        lambda client, binding, principal: SpaceReport(binding, principal),
    )


def test_cli_plan_prints_supervisor_tools_and_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _ws({SPACE: _space(description=None)})
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "plan"])
    assert result.exit_code == 0, result.output
    assert "proof supervisor" in result.output
    assert "genie_sales" in result.output
    assert "PROPOSED" in result.output
    assert f"Access findings for me@example.com" in result.output
    assert "nothing is created" in result.output
    ws.supervisor_agents.create_supervisor_agent.assert_not_called()
    ws.supervisor_agents.create_tool.assert_not_called()


def test_cli_plan_lists_genie_one_and_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("APX_UNSET_SPACE", raising=False)
    ws = _ws({})
    _cli_harness(
        monkeypatch, ws,
        user_resources=(ResourceSpec("genie_space", "$APX_UNSET_SPACE"),),
    )
    _toml_project(tmp_path, GENIE_ONE)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "plan"])
    assert result.exit_code == 0, result.output
    assert "not hand-off-able as a space tool" in result.output
    assert "Unresolved" in result.output


def test_cli_generate_without_create_is_a_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _ws({SPACE: _space()})
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "generate"])
    assert result.exit_code == 0, result.output
    assert "Dry run: pass --create" in result.output
    ws.supervisor_agents.create_supervisor_agent.assert_not_called()
    ws.supervisor_agents.create_tool.assert_not_called()


def test_cli_generate_create_creates_and_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _ws({SPACE: _space()})
    ws.supervisor_agents.create_supervisor_agent.return_value = SimpleNamespace(
        supervisor_agent_id="sup-new"
    )
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "generate", "--create"])
    assert result.exit_code == 0, result.output
    assert "Supervisor created: sup-new" in result.output
    assert "+ created: genie_sales" in result.output
    saved = (tmp_path / "pyproject.toml").read_text()
    assert 'supervisor_id = "sup-new"' in saved
    assert "[tool.apx.deploy]" in saved


def test_cli_generate_create_reuses_saved_supervisor_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = SimpleNamespace(tool_id="genie_sales",
                               description="Questions about sales orders and revenue.",
                               genie_space=SimpleNamespace(id=SPACE))
    ws = _ws({SPACE: _space()}, existing_tools=[existing])
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text(
        "[tool.apx.deploy]\nname='proof'\nsupervisor_id='sup-1'\n"
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "generate", "--create"])
    assert result.exit_code == 0, result.output
    assert "Reusing supervisor sup-1" in result.output
    assert "= unchanged: genie_sales" in result.output
    ws.supervisor_agents.create_supervisor_agent.assert_not_called()
    ws.supervisor_agents.create_tool.assert_not_called()


def test_cli_generate_keep_agent_adds_the_app_as_sub_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _ws({SPACE: _space()})
    ws.supervisor_agents.create_supervisor_agent.return_value = SimpleNamespace(
        supervisor_agent_id="sup-new"
    )
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["handoff", "generate", "--create", "--keep-agent"])
    assert result.exit_code == 0, result.output
    assert "Keeping the current agent reachable" in result.output
    app_calls = [
        call for call in ws.supervisor_agents.create_tool.call_args_list
        if call.kwargs["tool"].tool_type == "app"
    ]
    assert len(app_calls) == 1
    assert app_calls[0].kwargs["tool"].app.name == "proof"


def test_cli_generate_surfaces_missing_sdk_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _ws({SPACE: _space()})
    ws.supervisor_agents.create_supervisor_agent.return_value = SimpleNamespace(
        supervisor_agent_id="sup-new"
    )
    _cli_harness(monkeypatch, ws)
    _toml_project(tmp_path, GENIE_APP)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "apx_agent._publish.publish_genie_space_to_supervisor",
        lambda **kwargs: (_ for _ in ()).throw(ImportError("no GenieSpace type — upgrade databricks-sdk")),
    )
    result = CliRunner().invoke(main, ["handoff", "generate", "--create"])
    assert result.exit_code == 1
    assert "upgrade databricks-sdk" in result.output
    assert "Traceback" not in result.output
