"""Genie access checks for the runtime identity (#1315): injected clients, no live workspace."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from databricks.sdk.errors import NotFound, PermissionDenied

from apx_agent._doctor import Status
from apx_agent._genie_access import (
    GenieGrantPlan,
    ProjectPlan,
    apply_grant_plan,
    check_genie_access,
    last_grant_plan,
)
from apx_agent._models import AgentConfig
from apx_agent._resources import ResourceSpec

SPACE = "01ef0123456789abcdef0123456789ab"
BARE = 'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n'
GENIE_APP = f'\n[[tools]]\nid = "pricing"\nauth = "app"\n[tools.source]\nkind = "genie_agent"\nspace_id = "{SPACE}"\n'
GENIE_USER = GENIE_APP.replace('auth = "app"', 'auth = "user"')
GENIE_NO_AUTH = GENIE_APP.replace('auth = "app"\n', "")
GENIE_ONE = '\n[[tools]]\nid = "one"\nauth = "user"\n[tools.source]\nkind = "genie_one"\n'

ALL_HELD = {
    "cat": {"USE_CATALOG"},
    "cat.sch": {"USE_SCHEMA"},
    "cat.sch.tbl": {"SELECT"},
    "cat.sch.docs": {"READ_VOLUME"},
}


def _space(
    *,
    warehouse_id: str | None = "wh-1",
    tables: tuple[str, ...] = ("cat.sch.tbl",),
    volumes: tuple[str, ...] = (),
    metric_views: tuple[str, ...] = (),
    serialized: bool = True,
) -> SimpleNamespace:
    sources: dict[str, Any] = {}
    if tables:
        sources["tables"] = [{"identifier": name} for name in tables]
    if metric_views:
        sources["metric_views"] = [{"identifier": name} for name in metric_views]
    if volumes:
        sources["volumes"] = [{"path": "/Volumes/" + name.replace(".", "/")} for name in volumes]
    return SimpleNamespace(
        space_id=SPACE,
        title="space",
        warehouse_id=warehouse_id,
        serialized_space=json.dumps({"version": 2, "data_sources": sources}) if serialized else None,
    )


def _acl(*grants: tuple[str, str, str]) -> SimpleNamespace:
    """ACL from (field, name, level) triples, e.g. ("user_name", "me@example.com", "CAN_RUN")."""
    entries = [
        SimpleNamespace(
            user_name=name if field == "user_name" else None,
            group_name=name if field == "group_name" else None,
            service_principal_name=name if field == "service_principal_name" else None,
            all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value=level))],
        )
        for field, name, level in grants
    ]
    return SimpleNamespace(access_control_list=entries)


def _ws(
    *,
    space: Any = None,
    space_error: Exception | None = None,
    space_acl: SimpleNamespace | None = None,
    space_acl_error: Exception | None = None,
    warehouse_acl: SimpleNamespace | None = None,
    warehouse_acl_error: Exception | None = None,
    held: dict[str, set[str]] | None = None,
    grants_error: Exception | None = None,
    sp: str | None = "sp-1",
    app_error: Exception | None = None,
    user: str | None = "me@example.com",
) -> MagicMock:
    ws = MagicMock()
    if space_error is not None:
        ws.genie.get_space.side_effect = space_error
    else:
        ws.genie.get_space.return_value = space if space is not None else _space()
    if space_acl_error is not None:
        ws.permissions.get.side_effect = space_acl_error
    else:
        ws.permissions.get.return_value = space_acl if space_acl is not None else _acl()
    if warehouse_acl_error is not None:
        ws.warehouses.get_permissions.side_effect = warehouse_acl_error
    else:
        ws.warehouses.get_permissions.return_value = warehouse_acl if warehouse_acl is not None else _acl()
    held = held if held is not None else dict(ALL_HELD)

    def get_effective(securable: str, name: str, principal: str | None = None, **kwargs: Any) -> Any:
        if grants_error is not None:
            raise grants_error
        values = held.get(name, set())
        return SimpleNamespace(
            privilege_assignments=[
                SimpleNamespace(
                    privileges=[
                        SimpleNamespace(privilege=SimpleNamespace(value=value)) for value in sorted(values)
                    ]
                )
            ]
            if values
            else []
        )

    ws.grants.get_effective.side_effect = get_effective
    if app_error is not None:
        ws.apps.get.side_effect = app_error
    else:
        ws.apps.get.return_value = SimpleNamespace(service_principal_client_id=sp)
    ws.current_user.me.return_value = SimpleNamespace(user_name=user)
    return ws


def _full_access_ws(*, identity: str = "app", held: dict[str, set[str]] | None = None) -> MagicMock:
    """Everything held for the app SP (or, with identity="user", for the doctor user)."""
    principal = "sp-1" if identity == "app" else "me@example.com"
    field = "service_principal_name" if identity == "app" else "user_name"
    return _ws(
        space_acl=_acl((field, principal, "CAN_RUN")),
        warehouse_acl=_acl((field, principal, "CAN_USE")),
        held=held,
    )


def _project(tmp_path: Path, body: str) -> Path:
    (tmp_path / "agent.toml").write_text(body)
    return tmp_path


def _app_check(tmp_path: Path, ws: MagicMock, body: str = GENIE_APP):
    return check_genie_access(
        _project(tmp_path, BARE + body), online=True, auth_ok=True, ws=ws, app_name="proof"
    )


def _user_check(ws: MagicMock, *specs: ResourceSpec):
    return check_genie_access(None, online=True, auth_ok=True, ws=ws, user_specs=list(specs))


# ---------------------------------------------------------------------------
# Missing privileges FAIL
# ---------------------------------------------------------------------------


def test_missing_space_run_fails(tmp_path: Path) -> None:
    ws = _ws(space_acl=_acl(), warehouse_acl=_acl(("service_principal_name", "sp-1", "CAN_USE")))
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "CAN RUN on the space" in row.detail
    assert "sp-1" in row.detail
    assert row.fix is not None
    assert "Redeploy to grant" in row.fix


def test_missing_warehouse_use_fails(tmp_path: Path) -> None:
    ws = _ws(space_acl=_acl(("service_principal_name", "sp-1", "CAN_RUN")), warehouse_acl=_acl())
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "CAN USE on warehouse wh-1" in row.detail


def test_stronger_levels_count_as_run_and_use(tmp_path: Path) -> None:
    ws = _ws(
        space_acl=_acl(("service_principal_name", "sp-1", "CAN_MANAGE")),
        warehouse_acl=_acl(("service_principal_name", "sp-1", "CAN_MANAGE")),
    )
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.OK


def test_users_group_counts(tmp_path: Path) -> None:
    ws = _ws(
        space_acl=_acl(("group_name", "users", "CAN_RUN")),
        warehouse_acl=_acl(("group_name", "users", "CAN_USE")),
    )
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.OK


def test_missing_table_select_fails_and_prints_statements(tmp_path: Path) -> None:
    ws = _full_access_ws(held={"cat": {"USE_CATALOG"}, "cat.sch": {"USE_SCHEMA"}})
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "SELECT on table cat.sch.tbl" in row.detail
    assert row.fix is not None
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `sp-1`" in row.fix
    assert "never granted by deploy" in row.fix
    ws.grants.update.assert_not_called()  # printed, never granted


def test_missing_catalog_and_schema_use_printed_once(tmp_path: Path) -> None:
    ws = _full_access_ws(held={})
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert row.fix is not None
    fix = row.fix
    assert fix.count("GRANT USE CATALOG ON CATALOG `cat` TO `sp-1`") == 1
    assert fix.count("GRANT USE SCHEMA ON SCHEMA `cat`.`sch` TO `sp-1`") == 1
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `sp-1`" in fix


def test_missing_volume_read_fails_for_space_attached_volume(tmp_path: Path) -> None:
    """A volume attached to the space is checked even when the tool does not declare it."""
    ws = _full_access_ws(
        held={"cat": {"USE_CATALOG"}, "cat.sch": {"USE_SCHEMA"}, "cat.sch.tbl": {"SELECT"}}
    )
    ws.genie.get_space.return_value = _space(volumes=("cat.sch.docs",))
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "READ VOLUME on volume cat.sch.docs" in row.detail
    assert row.fix is not None
    fix = row.fix
    assert "GRANT READ VOLUME ON VOLUME `cat`.`sch`.`docs` TO `sp-1`" in fix
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `sp-1`" not in fix  # table access is held
    ws.grants.update.assert_not_called()


def test_tool_declared_volume_checked_as_uc_volume_resource(tmp_path: Path) -> None:
    """A volume on the tool but not the space is still checked, as today."""
    ws = _full_access_ws(identity="user")
    rows = _user_check(
        ws, ResourceSpec("genie_space", SPACE), ResourceSpec("uc_volume", "cat.sch.extra")
    )
    volume_row = next(row for row in rows if row.name == "Genie volume access (cat.sch.extra)")
    assert volume_row.status is Status.FAIL
    assert "READ VOLUME on volume cat.sch.extra" in volume_row.detail
    assert volume_row.fix is not None
    assert "GRANT READ VOLUME ON VOLUME `cat`.`sch`.`extra` TO `me@example.com`" in volume_row.fix


def test_metric_views_print_select_statements(tmp_path: Path) -> None:
    ws = _full_access_ws()
    ws.genie.get_space.return_value = _space(metric_views=("cat.sch.kpis",))
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "SELECT on table cat.sch.kpis" in row.detail
    assert row.fix is not None
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`kpis` TO `sp-1`" in row.fix


def test_inherited_select_counts(tmp_path: Path) -> None:
    """get_effective reports an inherited SELECT on the table, as UC does."""
    ws = _full_access_ws(
        held={"cat": {"USE_CATALOG"}, "cat.sch": {"USE_SCHEMA", "SELECT"}, "cat.sch.tbl": {"SELECT"}}
    )
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.OK


def test_space_missing_fails(tmp_path: Path) -> None:
    ws = _ws(space_error=NotFound("no space"))
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.FAIL
    assert "does not exist" in row.detail


def test_all_held_is_ok_for_the_app_identity(tmp_path: Path) -> None:
    [row] = _app_check(tmp_path, _full_access_ws())
    assert row.status is Status.OK
    assert "CAN RUN" in row.detail and "CAN USE" in row.detail
    plan = last_grant_plan()
    assert plan is not None and plan.statements == ()


# ---------------------------------------------------------------------------
# WARN / SKIP semantics
# ---------------------------------------------------------------------------


def test_grants_listing_failure_warns(tmp_path: Path) -> None:
    ws = _full_access_ws()
    ws.grants.get_effective.side_effect = PermissionDenied("no MANAGE")
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.WARN
    assert "unverified" in row.detail


def test_unreadable_space_warns(tmp_path: Path) -> None:
    ws = _ws(space_error=PermissionDenied("cannot read the space"))
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.WARN
    assert "could not read space" in row.detail


def test_missing_serialized_space_warns_but_checks_platform_access(tmp_path: Path) -> None:
    ws = _full_access_ws()
    ws.genie.get_space.return_value = _space(serialized=False)
    [row] = _app_check(tmp_path, ws)
    assert row.status is Status.WARN
    assert "serialized_space" in row.detail
    assert "missing" not in row.detail  # CAN RUN and CAN USE were verified


def test_offline_and_no_auth_skip(tmp_path: Path) -> None:
    root = _project(tmp_path, BARE + GENIE_APP)
    offline = check_genie_access(root, online=False, auth_ok=True, app_name="proof")
    no_auth = check_genie_access(root, online=True, auth_ok=False, app_name="proof")
    assert [row.status for row in offline] == [Status.SKIP]
    assert [row.status for row in no_auth] == [Status.SKIP]
    assert "run doctor online" in offline[0].detail
    assert "fix Databricks auth first" in no_auth[0].detail
    assert last_grant_plan() is None


def test_app_missing_or_principalless_skips(tmp_path: Path) -> None:
    missing = _app_check(tmp_path, _ws(app_error=NotFound("no app")))
    assert missing[0].status is Status.SKIP
    assert "deploy the app first" in missing[0].detail
    no_sp = _app_check(tmp_path, _ws(sp=None))
    assert no_sp[0].status is Status.SKIP
    assert "no service principal" in no_sp[0].detail


def test_genie_one_is_inventoried_and_skipped(tmp_path: Path) -> None:
    rows = _app_check(tmp_path, _full_access_ws(), body=GENIE_ONE)
    assert len(rows) == 1
    assert rows[0].status is Status.SKIP
    assert "workspace-wide" in rows[0].detail


def test_genie_one_factory_tool_is_inventoried_and_skipped() -> None:
    from apx_agent import Agent, genie_one_tool

    agent = Agent(name="a", tools=[genie_one_tool()])
    rows = check_genie_access(None, online=False, auth_ok=False, agent=agent)
    assert len(rows) == 1
    assert rows[0].status is Status.SKIP
    assert "workspace-wide" in rows[0].detail


def test_unresolvable_space_id_is_skipped() -> None:
    rows = _user_check(MagicMock(), ResourceSpec("genie_space", "$APX_TEST_UNSET_SPACE_ID"))
    assert len(rows) == 1
    assert rows[0].status is Status.SKIP
    assert "not statically resolvable" in rows[0].detail


# ---------------------------------------------------------------------------
# Identity selection
# ---------------------------------------------------------------------------


def test_user_binding_checks_the_doctor_identity_and_warns_about_end_users(tmp_path: Path) -> None:
    ws = _full_access_ws(identity="user")
    [row] = _app_check(tmp_path, ws, body=GENIE_USER)
    assert row.status is Status.WARN
    assert "me@example.com" in row.detail
    assert "every end user" in row.detail
    ws.apps.get.assert_not_called()  # the app principal is not the runtime identity here


def test_factory_tools_check_the_doctor_identity() -> None:
    ws = _full_access_ws(identity="user")
    [row] = _user_check(ws, ResourceSpec("genie_space", SPACE))
    assert row.status is Status.WARN
    assert "every end user" in row.detail
    ws.genie.get_space.assert_called_once_with(SPACE, include_serialized_space=True)


def test_factory_missing_privileges_fail_against_the_doctor_identity() -> None:
    ws = _ws(
        space_acl=_acl(),
        warehouse_acl=_acl(("user_name", "me@example.com", "CAN_USE")),
    )
    [row] = _user_check(ws, ResourceSpec("genie_space", SPACE))
    assert row.status is Status.FAIL
    assert "me@example.com is missing: CAN RUN on the space" in row.detail
    assert row.fix is not None
    assert "Ask the space and warehouse owners" in row.fix


def test_toml_binding_without_auth_means_app_identity(tmp_path: Path) -> None:
    [row] = _app_check(tmp_path, _full_access_ws(), body=GENIE_NO_AUTH)
    assert row.status is Status.OK
    assert "app SP sp-1" in row.detail


def test_declared_but_unreferenced_toml_binding_is_checked(tmp_path: Path) -> None:
    """No platform_tools() reference and no plan specs: agent.toml alone drives the row."""
    ws = _full_access_ws()
    rows = check_genie_access(
        _project(tmp_path, BARE + GENIE_APP), online=True, auth_ok=True, ws=ws, app_name="proof"
    )
    assert len(rows) == 1
    assert rows[0].status is Status.OK
    ws.genie.get_space.assert_called_once_with(SPACE, include_serialized_space=True)


def test_same_space_checked_for_both_identities(tmp_path: Path) -> None:
    ws = _ws(
        space_acl=_acl(
            ("service_principal_name", "sp-1", "CAN_RUN"), ("user_name", "me@example.com", "CAN_RUN")
        ),
        warehouse_acl=_acl(
            ("service_principal_name", "sp-1", "CAN_USE"), ("user_name", "me@example.com", "CAN_USE")
        ),
    )
    rows = check_genie_access(
        _project(tmp_path, BARE + GENIE_APP),
        online=True,
        auth_ok=True,
        ws=ws,
        app_name="proof",
        user_specs=[ResourceSpec("genie_space", SPACE)],
    )
    assert len(rows) == 2
    assert {row.status for row in rows} == {Status.OK, Status.WARN}  # app OK; user WARNs about end users


# ---------------------------------------------------------------------------
# Apply path
# ---------------------------------------------------------------------------


def test_apply_grant_plan_runs_each_statement_and_reports_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    def run_sql(ws: Any, sql: str, *, warehouse_id: str | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        ran.append(sql)
        if "READ VOLUME" in sql:
            raise PermissionDenied("no MANAGE on volume")
        return []

    monkeypatch.setattr("apx_agent._sql.run_sql", run_sql)
    plan = GenieGrantPlan(
        (
            "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `me@example.com`",
            "GRANT READ VOLUME ON VOLUME `cat`.`sch`.`docs` TO `me@example.com`",
            "GRANT USE SCHEMA ON SCHEMA `cat`.`sch` TO `me@example.com`",
        ),
        "wh-1",
    )
    outcomes = apply_grant_plan(MagicMock(), plan)
    assert ran == list(plan.statements)  # a failure on one statement did not hide the others
    assert [outcome.ok for outcome in outcomes] == [True, False, True]
    assert outcomes[1].detail.startswith("PermissionDenied")
    assert outcomes[0].detail == "granted"


def test_check_records_the_grant_plan_for_the_apply_prompt(tmp_path: Path) -> None:
    ws = _full_access_ws(held={})
    _app_check(tmp_path, ws)
    plan = last_grant_plan()
    assert plan is not None
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `sp-1`" in plan.statements
    assert plan.warehouse_id == "wh-1"


# ---------------------------------------------------------------------------
# Deploy preflight (check_agent_prerequisites wiring)
# ---------------------------------------------------------------------------


def _plain_config() -> AgentConfig:
    return AgentConfig.model_validate({"name": "proof", "target": "responses_agent"})


def test_preflight_runs_the_genie_check_without_durable_or_memory(tmp_path: Path) -> None:
    """The rows appear even for a project the AgentKit prerequisites skip."""
    from apx_agent._doctor import check_agent_prerequisites

    root = _project(tmp_path, BARE + GENIE_APP)
    rows = check_agent_prerequisites(
        _plain_config(), online=True, ws=_full_access_ws(), project_root=root
    )
    genie = [row for row in rows if row.name.startswith("Genie access")]
    assert len(genie) == 1
    assert genie[0].status is Status.OK


def test_preflight_fails_on_missing_privileges(tmp_path: Path) -> None:
    from apx_agent._doctor import check_agent_prerequisites

    root = _project(tmp_path, BARE + GENIE_APP)
    ws = _ws(space_acl=_acl(), warehouse_acl=_acl(), held={})
    rows = check_agent_prerequisites(_plain_config(), online=True, ws=ws, project_root=root)
    genie = [row for row in rows if row.name.startswith("Genie access")]
    assert len(genie) == 1
    assert genie[0].status is Status.FAIL
    assert genie[0].fix is not None
    assert "GRANT SELECT ON TABLE" in genie[0].fix  # statements printed, never applied


def test_preflight_offline_skips_the_genie_rows(tmp_path: Path) -> None:
    from apx_agent._doctor import check_agent_prerequisites

    root = _project(tmp_path, BARE + GENIE_APP)
    rows = check_agent_prerequisites(_plain_config(), online=False, project_root=root)
    genie = [row for row in rows if row.name.startswith("Genie access")]
    assert len(genie) == 1
    assert genie[0].status is Status.SKIP  # never a preflight failure offline


def test_preflight_adds_no_rows_without_genie_spaces(tmp_path: Path) -> None:
    from apx_agent._doctor import check_agent_prerequisites

    root = _project(tmp_path, BARE)
    rows = check_agent_prerequisites(
        _plain_config(), online=True, ws=_full_access_ws(), project_root=root
    )
    assert [row for row in rows if "Genie" in row.name] == []


def test_preflight_without_project_root_has_no_genie_rows() -> None:
    from apx_agent._doctor import check_agent_prerequisites

    rows = check_agent_prerequisites(_plain_config(), online=True, ws=_full_access_ws())
    assert [row for row in rows if "Genie" in row.name] == []


# ---------------------------------------------------------------------------
# CLI: doctor TTY prompt and `resources genie-grants`
# ---------------------------------------------------------------------------


from apx_agent._genie_access import GrantOutcome  # noqa: E402

_PLAN = GenieGrantPlan(("GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `me@example.com`",), "wh-1")


def _doctor_harness(monkeypatch: pytest.MonkeyPatch, applied: list[Any]) -> None:
    from apx_agent import cli

    # Hermetic against the runner env: _maybe_apply_genie_grants never prompts
    # when CI is set, and CI=true is ambient on GitHub Actions.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(cli._doctor_mod, "run_checks", lambda *a, **k: [])
    monkeypatch.setattr("apx_agent._genie_access.last_grant_plan", lambda: _PLAN)
    monkeypatch.setattr(
        "apx_agent._genie_access.apply_grant_plan",
        lambda ws, plan: applied.append((ws, plan)) or [
            GrantOutcome(statement, True, "granted") for statement in plan.statements
        ],
    )
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: MagicMock())


def test_doctor_tty_prompt_applies_on_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    applied: list[Any] = []
    _doctor_harness(monkeypatch, applied)
    monkeypatch.setattr(cli, "_stdio_is_interactive", lambda: True)
    result = CliRunner().invoke(cli.main, ["doctor"], input="y\n")
    assert result.exit_code == 0
    assert "Apply these grants now? [y/N]:" in result.output
    assert len(applied) == 1 and applied[0][1] is _PLAN
    assert "granted: GRANT SELECT ON TABLE" in result.output


def test_doctor_tty_prompt_no_applies_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    applied: list[Any] = []
    _doctor_harness(monkeypatch, applied)
    monkeypatch.setattr(cli, "_stdio_is_interactive", lambda: True)
    result = CliRunner().invoke(cli.main, ["doctor"], input="n\n")
    assert result.exit_code == 0
    assert applied == []


def test_doctor_never_prompts_when_not_interactive_or_json(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    applied: list[Any] = []
    _doctor_harness(monkeypatch, applied)
    monkeypatch.setattr(cli, "_stdio_is_interactive", lambda: False)
    result = CliRunner().invoke(cli.main, ["doctor"], input="y\n")
    assert result.exit_code == 0
    assert "Apply these grants now?" not in result.output
    result = CliRunner().invoke(cli.main, ["doctor", "--json"], input="y\n")
    assert result.exit_code == 0
    assert "Apply these grants now?" not in result.output
    assert applied == []


def test_doctor_never_prompts_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    applied: list[Any] = []
    _doctor_harness(monkeypatch, applied)
    monkeypatch.setattr(cli, "_stdio_is_interactive", lambda: True)
    monkeypatch.setenv("CI", "true")
    result = CliRunner().invoke(cli.main, ["doctor"], input="y\n")
    assert result.exit_code == 0
    assert "Apply these grants now?" not in result.output
    assert applied == []


def _grants_cli_harness(monkeypatch: pytest.MonkeyPatch, sdk: MagicMock, applied: list[Any]) -> None:
    from apx_agent import cli

    monkeypatch.setattr(cli, "_require_sdk", lambda profile: sdk)
    monkeypatch.setattr(
        "apx_agent._genie_access.load_project_plan",
        lambda cwd, ws: ProjectPlan(None, SimpleNamespace(user_resources=(), service_resources=()), SimpleNamespace(name="proof")),
    )
    monkeypatch.setattr("apx_agent._genie_access.check_genie_access", lambda *a, **k: [])
    monkeypatch.setattr("apx_agent._genie_access.last_grant_plan", lambda: _PLAN)
    monkeypatch.setattr(
        "apx_agent._genie_access.apply_grant_plan",
        lambda ws, plan: applied.append((ws, plan)) or [
            GrantOutcome(statement, True, "granted") for statement in plan.statements
        ],
    )


def test_resources_genie_grants_dry_run_prints_without_applying(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    sdk, applied = MagicMock(), []
    _grants_cli_harness(monkeypatch, sdk, applied)
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
        result = runner.invoke(cli.main, ["resources", "genie-grants"])
    assert result.exit_code == 0
    assert "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `me@example.com`" in result.output
    assert "dry run" in result.output
    assert applied == []


def test_resources_genie_grants_apply_runs_as_the_invoking_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent import cli

    sdk, applied = MagicMock(), []
    _grants_cli_harness(monkeypatch, sdk, applied)
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("pyproject.toml").write_text("[tool.apx.deploy]\nname='proof'\n")
        result = runner.invoke(cli.main, ["resources", "genie-grants", "--apply"])
    assert result.exit_code == 0
    assert applied == [(sdk, _PLAN)]  # the _require_sdk client: the invoking user
    assert "granted: GRANT SELECT ON TABLE" in result.output


# --- Shared project-plan loading (apx-4oqo) ---------------------------------


@pytest.fixture
def isolate_agent_import(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep the tmp project's agent.py out of other tests' import caches."""
    import sys

    monkeypatch.delitem(sys.modules, "agent", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    yield
    sys.modules.pop("agent", None)


def _plan_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='x'\n")
    (tmp_path / "agent.py").write_text(
        "from apx_agent import LlmAgent\n"
        "agent = LlmAgent(name='x', target='responses_agent', tools=[])\n"
    )
    return tmp_path


def test_load_project_plan_builds_agent_plan_and_config(tmp_path: Path, isolate_agent_import: Any) -> None:
    from apx_agent._genie_access import load_project_plan

    loaded = load_project_plan(_plan_project(tmp_path), MagicMock())
    assert isinstance(loaded, ProjectPlan)
    assert loaded.agent is not None
    assert loaded.cfg is not None and loaded.cfg.name == "x"
    assert not loaded.plan.user_resources


def test_load_project_plan_rejects_legacy_tool_config(tmp_path: Path) -> None:
    from apx_agent._genie_access import load_project_plan
    from apx_agent._tool_config import ToolConfigError

    (tmp_path / "pyproject.toml").write_text("[[tool.apx.tools]]\ntype='genie'\nspace_id='old-space'\n")
    with pytest.raises(ToolConfigError, match="no longer supported"):
        load_project_plan(tmp_path, MagicMock())


def test_load_project_plan_propagates_config_load_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._genie_access import load_project_plan

    _plan_project(tmp_path)
    monkeypatch.setenv("APX_AGENT_NAME", " ")  # a blank override makes the config load raise
    with pytest.raises(ValueError, match="APX_AGENT_NAME"):
        load_project_plan(tmp_path, MagicMock())


def test_load_project_plan_propagates_compile_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolate_agent_import: Any,
) -> None:
    from apx_agent._genie_access import load_project_plan

    _plan_project(tmp_path)

    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("apx_agent._apps_authorization.compile_authorization_plan", boom)
    with pytest.raises(RuntimeError, match="boom"):
        load_project_plan(tmp_path, MagicMock())
