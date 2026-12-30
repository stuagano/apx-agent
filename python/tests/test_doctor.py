"""Tests for _doctor.py — the apx environment diagnostic layer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import apx_agent._doctor as doctor
from apx_agent._doctor import Check, Status, run_checks
from ctk import Artifact, verify


def test_agent_prerequisites_read_real_sdk_responses_only(monkeypatch):
    from apx_agent import AgentConfig
    from databricks.sdk.service.apps import Space

    config = AgentConfig(name="native", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "agent-memory"},
                         session={"type": "managed", "store_name": "agent-sessions"},
                         deploy={"space": "agent-space"})
    ws = MagicMock()
    ws.apps.get_space.return_value = Space(name="agent-space")
    calls = []

    def read(method, path, **kwargs):
        calls.append((method, path))
        assert method == "GET"
        return {"name": path.removeprefix("/api/2.0/agents/"), "display_name": path.rsplit("/", 1)[-1]}

    ws.api_client.do.side_effect = read
    checks = doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="agent-sessions")
    assert all(check.status is Status.OK for check in checks)
    assert calls == [("GET", "/api/2.0/agents/memory-stores"),
                     ("GET", "/api/2.0/agents/session-stores"),
                     ("GET", "/api/2.0/agents/memory-stores/agent-memory"),
                     ("GET", "/api/2.0/agents/session-stores/agent-sessions")]
    ws.apps.get_space.assert_called_once_with("agent-space")
    assert checks[1].name == "Memory store capacity" and "0 of 50" in checks[1].detail
    assert checks[2].name == "Session stores" and "0 session stores in this workspace" in checks[2].detail
    assert all("write access is not proven" in c.detail for c in checks[3:])
    ws.reset_mock()
    offline = doctor.check_agent_prerequisites(config, online=False, ws=ws, session_store="agent-sessions")
    assert [c.status for c in offline] == [Status.OK, Status.SKIP, Status.SKIP, Status.SKIP]
    ws.api_client.do.assert_not_called()
    ws.apps.get_space.assert_not_called()


@pytest.mark.parametrize("code,detail", [
    ("FEATURE_DISABLED", "disabled or unavailable"),
    ("NOT_IMPLEMENTED", "disabled or unavailable"),
    ("UNIMPLEMENTED", "disabled or unavailable"),
    ("PERMISSION_DENIED", "Access denied"),
    ("RESOURCE_DOES_NOT_EXIST", "not found"),
    ("UNAVAILABLE", "probe failed"),
])
def test_agent_prerequisites_classify_failures_without_exposing_errors(code, detail):
    from apx_agent import AgentConfig
    from databricks.sdk.errors import DatabricksError

    ws = MagicMock()
    ws.api_client.do.side_effect = DatabricksError("sensitive-response-must-not-leak", error_code=code)
    config = AgentConfig(name="agent", memory={"type": "managed", "store_name": "agent-memory"})
    checks = doctor.check_agent_prerequisites(config, online=True, ws=ws)
    assert checks[-1].status is Status.FAIL
    assert detail in checks[-1].detail
    assert "sensitive-response" not in repr(checks)


def test_agent_prerequisites_missing_sdk_fails_offline(monkeypatch):
    import databricks_agentkit
    from apx_agent import AgentConfig

    monkeypatch.delattr(databricks_agentkit, "AgentKitClient")
    checks = doctor.check_agent_prerequisites(AgentConfig(name="native", target="durable_agent_server"), online=False)
    assert checks[0].status is Status.FAIL
    assert "apx-agent[agentbricks]" in checks[0].fix


def test_offline_prerequisites_show_automatic_store_names():
    from apx_agent import AgentConfig

    config = AgentConfig(name="orders", target="durable_agent_server",
                         memory={"type": "managed"}, session={"type": "managed"})
    checks = doctor.check_agent_prerequisites(config, online=False, session_store="apx-orders-sessions")
    assert checks[1].status is Status.SKIP and "apx-orders-memory" in checks[1].detail
    assert checks[2].status is Status.SKIP and "apx-orders-sessions" in checks[2].detail
    # #1047: config.session alone is a guess, not a binding; without session_store there is no probe.
    assert [c.name for c in doctor.check_agent_prerequisites(config, online=False)] == ["AgentKit SDK", "Managed memory"]


@pytest.mark.parametrize("code", ["NOT_FOUND", "RESOURCE_DOES_NOT_EXIST", "PERMISSION_DENIED", "UNAUTHENTICATED", "FEATURE_DISABLED", "UNAVAILABLE"])
def test_native_provisioning_defers_only_missing_stores(code):
    from apx_agent import AgentConfig
    from databricks.sdk.errors import DatabricksError

    config = AgentConfig(name="native", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "new-memory"},
                         session={"type": "managed", "store_name": "new-sessions"},
                         deploy={"space": "existing-space"})
    ws = MagicMock()
    failure = DatabricksError("sensitive-response-must-not-leak", error_code=code)
    ws.api_client.do.side_effect = failure
    ws.apps.get_space.side_effect = failure
    checks = doctor.check_agent_prerequisites(config, online=True, ws=ws, provision_stores=True, session_store="new-sessions")
    expected = Status.WARN if code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"} else Status.FAIL
    # Both store lists fail on the same error and stay WARNs; neither blocks provisioning.
    assert [check.status for check in checks] == [Status.OK, Status.WARN, Status.WARN, expected, expected, Status.FAIL]
    assert "sensitive-response" not in repr(checks)
    # #1292: any workspace user can list stores, so the hint names auth / preview / API, not admin.
    assert "capacity is unverified" in checks[1].detail
    list_fix = checks[1].fix
    assert list_fix is not None
    assert all(word in list_fix for word in ("authentication", "preview", "API"))
    assert "admin" not in list_fix
    # #1293: the session-store count is informational; a list error warns and never fails.
    assert checks[2].name == "Session stores" and "count is unverified" in checks[2].detail
    session_fix = checks[2].fix
    assert session_fix is not None
    assert all(word in session_fix for word in ("authentication", "permissions", "API"))
    if expected is Status.WARN:
        assert all("Agent Bricks" in check.fix and "not provisioned yet; deployment will create it" in check.detail
                   for check in checks[3:5])
    assert all(call.args[0] == "GET" for call in ws.api_client.do.call_args_list)
    strict = doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="new-sessions")
    assert all(check.status is Status.FAIL for check in strict[3:])


def test_native_provisioning_missing_store_reports_pending_provisioning():
    """#1332: a missing store the deployment will create warns calmly, not 'feature enablement is unverified'."""
    from apx_agent import AgentConfig
    from databricks.sdk.errors import DatabricksError

    config = AgentConfig(name="native", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "new-memory"},
                         session={"type": "managed", "store_name": "new-sessions"})
    ws = MagicMock()
    ws.api_client.do.side_effect = DatabricksError("sensitive-response-must-not-leak", error_code="RESOURCE_DOES_NOT_EXIST")
    checks = doctor.check_agent_prerequisites(config, online=True, ws=ws, provision_stores=True, session_store="new-sessions")
    by_name = {check.name: check for check in checks}
    for label in ("Managed memory", "Managed sessions"):
        check = by_name[label]
        assert check.status is Status.WARN
        assert "not provisioned yet; deployment will create it" in check.detail
        assert "unverified" not in check.detail
        assert "sensitive-response" not in repr(check)


def test_missing_store_without_provisioning_keeps_unverified_wording():
    """#1332: without provision_stores the not-found wording and FAIL status are unchanged."""
    from apx_agent import AgentConfig
    from databricks.sdk.errors import DatabricksError

    config = AgentConfig(name="native", target="durable_agent_server",
                         session={"type": "managed", "store_name": "new-sessions"})
    ws = MagicMock()
    ws.api_client.do.side_effect = DatabricksError("sensitive-response-must-not-leak", error_code="RESOURCE_DOES_NOT_EXIST")
    checks = doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="new-sessions")
    check = next(c for c in checks if c.name == "Managed sessions")
    assert check.status is Status.FAIL
    assert "feature enablement is unverified" in check.detail
    assert "sensitive-response" not in repr(check)


@pytest.mark.parametrize("count,declared_exists,expected", [
    (44, False, Status.OK),
    (45, False, Status.WARN),
    (49, False, Status.WARN),
    (50, True, Status.WARN),
    (50, False, Status.FAIL),
])
def test_memory_store_capacity_warns_near_and_at_workspace_cap(count, declared_exists, expected):
    from apx_agent import AgentConfig

    names = [f"memory-stores/store-{i}" for i in range(count)]
    if declared_exists:
        names[0] = "memory-stores/agent-memory"
    pages = [names[i:i + 20] for i in range(0, max(count, 1), 20)]
    requests = []

    def read(method, path, query=None, **kwargs):
        if path == "/api/2.0/agents/memory-stores":
            token = (query or {}).get("page_token")
            index = int(token) if token else 0
            requests.append(index)
            page = {"managed_memory_stores": [{"name": n, "display_name": n} for n in pages[index]]}
            if index + 1 < len(pages):
                page["next_page_token"] = str(index + 1)
            return page
        return {"name": path.removeprefix("/api/2.0/agents/"), "display_name": "agent-memory"}

    ws = MagicMock()
    ws.api_client.do.side_effect = read
    config = AgentConfig(name="agent", memory={"type": "managed", "store_name": "agent-memory"})
    checks = {c.name: c for c in doctor.check_agent_prerequisites(config, online=True, ws=ws)}
    capacity = checks["Memory store capacity"]
    assert requests == list(range(len(pages)))  # every page is counted
    assert capacity.status is expected
    assert f"{count} of 50" in capacity.detail
    if expected is not Status.OK:
        assert "Databricks representative" in capacity.fix
        assert "https://docs.databricks.com/aws/en/agents/agent-memory/managed-memory" in capacity.fix
    if expected is Status.FAIL:
        assert "'agent-memory' cannot be created" in capacity.detail


def test_memory_store_capacity_skips_offline_and_without_managed_memory():
    from apx_agent import AgentConfig

    ws = MagicMock()
    managed = AgentConfig(name="agent", memory={"type": "managed", "store_name": "agent-memory"})
    durable = AgentConfig(name="agent", target="durable_agent_server")
    for config, online in [(managed, False), (durable, True)]:
        checks = doctor.check_agent_prerequisites(config, online=online, ws=ws)
        assert "Memory store capacity" not in [c.name for c in checks]
    ws.api_client.do.assert_not_called()


def _paged_session_stores(ws, count, page_size=10):
    names = [f"session-stores/store-{i}" for i in range(count)]
    pages = [names[i:i + page_size] for i in range(0, max(count, 1), page_size)]
    requests = []

    def read(method, path, query=None, **kwargs):
        if path == "/api/2.0/agents/session-stores":
            token = (query or {}).get("page_token")
            index = int(token) if token else 0
            requests.append(index)
            page = {"session_stores": [{"name": n} for n in pages[index]]}
            if index + 1 < len(pages):
                page["next_page_token"] = str(index + 1)
            return page
        return {"name": path.removeprefix("/api/2.0/agents/"), "display_name": "agent-sessions"}

    ws.api_client.do.side_effect = read
    return requests, pages


def test_session_store_count_reports_paged_total():
    from apx_agent import AgentConfig

    ws = MagicMock()
    requests, pages = _paged_session_stores(ws, 25)
    config = AgentConfig(name="agent", target="durable_agent_server")
    checks = {c.name: c for c in doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="agent-sessions")}
    row = checks["Session stores"]
    assert requests == list(range(len(pages)))  # every page is counted
    assert row.status is Status.OK
    assert "25 session stores in this workspace" in row.detail
    assert "no service-level session-store limit is published" in row.detail
    assert "https://docs.databricks.com/aws/en/oltp/projects/manage-projects" in row.detail


def test_session_store_count_skips_offline_and_without_declared_session_store():
    from apx_agent import AgentConfig

    ws = MagicMock()
    durable = AgentConfig(name="agent", target="durable_agent_server")
    for online, session_store in [(False, "agent-sessions"), (True, None)]:
        checks = doctor.check_agent_prerequisites(durable, online=online, ws=ws, session_store=session_store)
        assert "Session stores" not in [c.name for c in checks]
    ws.api_client.do.assert_not_called()


@pytest.mark.parametrize("kind", ["permission", "generic"])
def test_session_store_count_list_error_warns(kind):
    from apx_agent import AgentConfig
    from databricks.sdk.errors import DatabricksError

    failure = (DatabricksError("sensitive-response-must-not-leak", error_code="PERMISSION_DENIED")
               if kind == "permission" else RuntimeError("connection reset"))

    def read(method, path, **kwargs):
        if path == "/api/2.0/agents/session-stores":
            raise failure
        return {"name": path.removeprefix("/api/2.0/agents/"), "display_name": "agent-sessions"}

    ws = MagicMock()
    ws.api_client.do.side_effect = read
    config = AgentConfig(name="agent", target="durable_agent_server")
    checks = {c.name: c for c in doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="agent-sessions")}
    row = checks["Session stores"]
    assert row.status is Status.WARN
    assert "count is unverified" in row.detail
    assert row.fix is not None
    assert all(word in row.fix for word in ("authentication", "permissions", "API"))
    assert "sensitive-response" not in repr(row)


def test_session_store_count_high_count_stays_ok():
    # No service-level session-store limit is published, so the row never
    # escalates on the count — even well above the memory-store cap of 50.
    from apx_agent import AgentConfig

    ws = MagicMock()
    requests, pages = _paged_session_stores(ws, 120, page_size=60)
    config = AgentConfig(name="agent", target="durable_agent_server")
    checks = {c.name: c for c in doctor.check_agent_prerequisites(config, online=True, ws=ws, session_store="agent-sessions")}
    row = checks["Session stores"]
    assert requests == list(range(len(pages)))
    assert row.status is Status.OK
    assert "120 session stores in this workspace" in row.detail


def test_offline_doctor_includes_unverified_agent_features(tmp_path, monkeypatch):
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    generate_project(AgentConfig(name="native", target="durable_agent_server",
                                memory={"type": "managed", "store_name": "agent-memory"}), tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "check_databricks_auth", lambda: Check("Databricks auth", Status.OK, "test"))
    client = MagicMock(side_effect=AssertionError("offline doctor must not make a workspace client"))
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", client)
    checks = {c.name: c for _, group in doctor.run_checks(tmp_path, online=False) for c in group}
    assert checks["Managed memory"].status is Status.SKIP
    assert "unverified" in checks["Managed memory"].detail
    assert checks["Agent image dependencies"].status is Status.WARN
    client.assert_not_called()



def test_doctor_checks_settings_agent_py_declares_non_literally(tmp_path, monkeypatch):
    # #1049: the static agent.py read sees only literals; deploy merges the imported agent's
    # settings (_merged_config), so doctor must too or it skips a store deploy will probe.
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    generate_project(AgentConfig(name="native", target="durable_agent_server"), tmp_path)
    (tmp_path / "agent.py").write_text(
        "from apx_agent import LlmAgent\nMEM = {'type': 'managed', 'store_name': 'agent-memory'}\n"
        "agent = LlmAgent(name='native', tools=[], memory=MEM, target='durable_agent_server')\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "check_databricks_auth", lambda: Check("Databricks auth", Status.OK, "test"))
    checks = {c.name: c for _, group in doctor.run_checks(tmp_path, online=False) for c in group}
    assert "agent-memory" in checks["Managed memory"].detail

@pytest.mark.parametrize("dependency,version,expected", [
    ("apx-agent[langgraph]", "0.9.0", Status.FAIL),
    ("apx-agent[eval,agentbricks]", "0.9.0", Status.OK),
    ("apx-agent[langgraph,agentbricks]", "0.8.0", Status.FAIL),
    ("apx-agent[langgraph,agentbricks]", "0.9.0", Status.OK),
    ("apx-agent[langgraph,agentbricks]", None, Status.WARN),
])
def test_agent_image_checks_declaration_and_lock(tmp_path, dependency, version, expected):
    from apx_agent import AgentConfig

    config = AgentConfig(name="native", target="durable_agent_server")
    (tmp_path / "pyproject.toml").write_text(f'[project]\ndependencies = ["{dependency}"]\n')
    if version is not None:
        (tmp_path / "uv.lock").write_text(f'[[package]]\nname = "databricks-agentbricks"\nversion = "{version}"\n')
    result = doctor.check_agent_image(tmp_path, config)
    assert result.status is expected


def _space_rows(
    tmp_path, monkeypatch, *, online: bool, setting=None, dependency: str = "apx-agent[agentbricks]",
    region: tuple[str, str] | Exception = ("aws", "us-east-1"), host: str = "https://dbc-1.cloud.databricks.com",
):
    from apx_agent import AgentConfig
    from databricks.sdk.service.catalog import GetMetastoreSummaryResponse
    from databricks.sdk.service.settings import BooleanMessage, LlmProxyPartnerPoweredWorkspace

    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "native"\ndependencies = ["{dependency}"]\n')
    ws = MagicMock()
    ws.config.host = host
    read = ws.settings.llm_proxy_partner_powered_workspace.get
    if isinstance(setting, Exception):
        read.side_effect = setting
    else:
        read.return_value = LlmProxyPartnerPoweredWorkspace(boolean_val=BooleanMessage(value=setting))
    if isinstance(region, Exception):
        ws.metastores.summary.side_effect = region
    else:
        ws.metastores.summary.return_value = GetMetastoreSummaryResponse(cloud=region[0], region=region[1])
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: ws)
    config = AgentConfig(name="native", target="durable_agent_server", deploy={"space": "agent-space"})
    rows = {c.name: c for c in doctor.check_space_prerequisites(tmp_path, config, online=online)}
    assert read.call_count == (1 if online else 0)
    return rows


def test_doctor_space_rows_report_what_can_and_cannot_be_read(tmp_path, monkeypatch):
    """#1069: workspace partner AI is read; the account setting and Cross-Geo are named as manual checks."""
    rows = _space_rows(tmp_path, monkeypatch, online=True, setting=True)
    assert [(name, row.status) for name, row in rows.items()] == [
        ("Partner-powered AI (workspace)", Status.OK),
        ("App Space region", Status.OK),
        ("App Space role", Status.SKIP),
        ("Partner-powered AI (account)", Status.SKIP),
        ("Cross-Geo processing", Status.SKIP),
        ("Space package proxy", Status.OK),
    ]
    assert "not checked automatically" in rows["Partner-powered AI (account)"].detail
    assert "databricks-ai/partner-powered" in rows["Partner-powered AI (account)"].fix
    assert "not checked automatically" in rows["Cross-Geo processing"].detail
    assert rows["Cross-Geo processing"].fix.endswith("databricks-geos#cross-geo-processing")
    assert rows["App Space role"].detail == "the agent did not import; its user-identity tools and hops were not inspected"
    offline = _space_rows(tmp_path, monkeypatch, online=False)
    assert offline["Partner-powered AI (workspace)"].status is Status.SKIP
    assert offline["App Space region"].status is Status.SKIP
    assert offline["App Space role"].status is Status.SKIP


@pytest.mark.parametrize("setting,status", [(False, Status.FAIL), (None, Status.WARN)])
def test_doctor_space_partner_ai_off_or_unset(tmp_path, monkeypatch, setting, status):
    assert _space_rows(tmp_path, monkeypatch, online=True, setting=setting)["Partner-powered AI (workspace)"].status is status


def test_doctor_space_partner_ai_permission_error_is_a_warning(tmp_path, monkeypatch):
    from databricks.sdk.errors import PermissionDenied

    row = _space_rows(tmp_path, monkeypatch, online=True, setting=PermissionDenied("admins only"))["Partner-powered AI (workspace)"]
    assert row.status is Status.WARN
    assert "PermissionDenied" in row.detail


@pytest.mark.parametrize(("cloud", "region", "status", "needle"), [
    ("aws", "us-west-2", Status.OK, "aws us-west-2 is a supported App Space region"),
    ("azure", "westeurope", Status.OK, "azure westeurope is a supported App Space region"),
    ("aws", "us-gov-west-1", Status.FAIL, "GovCloud region 'us-gov-west-1' is not supported for App Space"),
    ("aws", "ca-central-1", Status.FAIL, "region 'ca-central-1' on 'aws' is not a supported App Space region"),
    ("gcp", "us-central1", Status.FAIL, "GCP region 'us-central1' is not supported for App Space"),
    ("azure", "chinaeast2", Status.FAIL, "Azure China (Mooncake) region 'chinaeast2' is not supported for App Space"),
])
def test_doctor_space_region_fails_closed(tmp_path, monkeypatch, cloud, region, status, needle):
    """#1069: an allowed region passes; GovCloud and any other region fail closed, naming why."""
    row = _space_rows(tmp_path, monkeypatch, online=True, region=(cloud, region))["App Space region"]
    assert row.status is status
    assert row.detail == needle
    if status is Status.FAIL:
        assert "GovCloud, GCP, and Azure China" in row.fix


def test_doctor_space_region_govcloud_host_fails_without_the_summary(tmp_path, monkeypatch):
    """A GovCloud host fails closed even when the region read itself errors."""
    from databricks.sdk.errors import PermissionDenied

    row = _space_rows(tmp_path, monkeypatch, online=True, host="https://dbc-1.cloud.databricks.us",
                      region=PermissionDenied("no metastore"))["App Space region"]
    assert row.status is Status.FAIL
    assert row.detail == "GovCloud host 'dbc-1.cloud.databricks.us' is not supported for App Space"


def _space_role_row(monkeypatch, read, *, user_tool: bool):
    """#1070: doctor's App Space role row for a real agent, with ``get_space`` returning or raising ``read``."""
    from apx_agent import Agent, AgentConfig, tool

    @tool(execution="user")
    def lookup() -> str:
        return "ok"

    @tool(execution="service")
    def background() -> str:
        return "ok"

    ws = MagicMock()
    if isinstance(read, Exception):
        ws.apps.get_space.side_effect = read
    else:
        ws.apps.get_space.return_value = read
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: ws)
    agent = Agent(tools=[background, lookup] if user_tool else [background],
                  sub_agents=["https://peer.cloud.databricksapps.com"] if user_tool else [])
    config = AgentConfig(name="native", target="durable_agent_server", deploy={"space": "agent-space"})
    rows = {c.name: c for c in doctor.check_space_prerequisites(Path("/nonexistent"), config, online=True, agent=agent)}
    ws.apps.get_space.assert_called_once_with("agent-space")
    return rows["App Space role"]


def test_doctor_space_role_refuses_user_tools_and_hops(monkeypatch):
    from databricks.sdk.service.apps import Space

    row = _space_role_row(monkeypatch, Space(name="agent-space", assume_group_id="analysts"), user_tool=True)
    assert row.status is Status.FAIL
    assert row.detail == ("'agent-space' requires the role of group 'analysts', so these would run with the role's "
                          "permissions, not the calling user's (OBO):\n"
                          "  - tool 'lookup'\n"
                          "  - sub-agent 'https://peer.cloud.databricksapps.com'")


@pytest.mark.parametrize("group,user_tool", [("analysts", False), (None, True)])
def test_doctor_space_role_passes_without_a_conflict(monkeypatch, group, user_tool):
    from databricks.sdk.service.apps import Space

    assert _space_role_row(monkeypatch, Space(name="agent-space", assume_group_id=group), user_tool=user_tool).status is Status.OK


def test_doctor_space_role_plan_error_keeps_the_partner_ai_row(monkeypatch):
    """A plan that does not compile fails the role row only; the partner-AI result survives."""
    from apx_agent import Agent, AgentConfig, require_user_api_scopes, tool
    from databricks.sdk.service.settings import BooleanMessage, LlmProxyPartnerPoweredWorkspace

    @tool(execution="service")
    def background() -> str:
        return "ok"

    require_user_api_scopes(background, ["sql"])
    ws = MagicMock()
    ws.settings.llm_proxy_partner_powered_workspace.get.return_value = LlmProxyPartnerPoweredWorkspace(
        boolean_val=BooleanMessage(value=False))
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: ws)
    config = AgentConfig(name="native", target="durable_agent_server", deploy={"space": "agent-space"})
    rows = {c.name: c for c in doctor.check_space_prerequisites(
        Path("/nonexistent"), config, online=True, agent=Agent(tools=[background]))}
    assert rows["Partner-powered AI (workspace)"].status is Status.FAIL
    assert rows["App Space role"].status is Status.FAIL
    assert rows["App Space role"].detail.startswith("the authorization plan did not compile: Tool 'background'")
    ws.apps.get_space.assert_not_called()


def test_doctor_space_role_unreadable_is_a_warning(monkeypatch):
    from databricks.sdk.errors import PermissionDenied

    row = _space_role_row(monkeypatch, PermissionDenied("space admins only"), user_tool=True)
    assert row.status is Status.WARN
    assert row.detail == "could not read 'agent-space' (PermissionDenied); whether it requires a role is unverified"


_APX_GIT = "apx-agent[agentbricks] @ git+https://github.com/stuagano/apx-agent.git@abc#subdirectory=python"


def test_doctor_space_package_proxy_names_each_bypass(tmp_path, monkeypatch):
    """Deploy rewrites only the apx-agent git dependency (#1069); every other bypass is still named."""
    other = "helper @ git+https://github.com/example/helper.git@main"
    (tmp_path / "requirements.txt").write_text("--index-url https://pkgs.example.com/simple\n")
    row = _space_rows(tmp_path, monkeypatch, online=False, dependency=f'{_APX_GIT}", "{other}')["Space package proxy"]
    assert row.status is Status.FAIL
    assert row.detail == ("install inputs bypass the managed package proxies:\n"
                          f"  - pyproject.toml [project].dependencies: {other}\n"
                          "  - requirements.txt:1: --index-url https://pkgs.example.com/simple")


def test_doctor_space_package_proxy_passes_a_default_scaffold(tmp_path, monkeypatch):
    """#1069: deploy builds the apx-agent git dependency into a wheel and regenerates uv.lock, so neither FAILs."""
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "apx-agent"\n'
                                      'source = { git = "https://github.com/stuagano/apx-agent.git?subdirectory=python&rev=abc" }\n')
    row = _space_rows(tmp_path, monkeypatch, online=False, dependency=_APX_GIT)["Space package proxy"]
    assert row.status is Status.OK
    assert row.detail == "install inputs resolve through PyPI; no VCS, direct-URL or custom-index entries"


def test_doctor_run_checks_includes_space_rows(tmp_path, monkeypatch):
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    generate_project(AgentConfig(name="native", target="durable_agent_server", deploy={"space": "agent-space"}), tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "check_databricks_auth", lambda: Check("Databricks auth", Status.OK, "test"))
    checks = {c.name: c for _, group in doctor.run_checks(tmp_path, online=False) for c in group}
    assert checks["Space package proxy"].status is Status.OK
    assert checks["App Space region"].status is Status.SKIP
    assert checks["Cross-Geo processing"].status is Status.SKIP


def test_check_is_frozen_dataclass():
    c = Check(name="X", status=Status.OK, detail="fine", fix=None)
    assert c.name == "X"
    assert c.status is Status.OK
    assert c.fix is None


def test_run_checks_returns_ordered_groups(tmp_path: Path):
    groups = run_checks(tmp_path, online=False)
    names = [g for g, _ in groups]
    assert names == ["Environment", "Authentication", "Project"]
    for _group, checks in groups:
        assert all(isinstance(c, Check) for c in checks)


def test_python_version_ok(monkeypatch):
    monkeypatch.setattr(doctor.sys, "version_info", (3, 12, 2, "final", 0))
    c = doctor.check_python_version()
    assert c.status is doctor.Status.OK
    assert "3.12.2" in c.detail


def test_python_version_too_old(monkeypatch):
    monkeypatch.setattr(doctor.sys, "version_info", (3, 10, 9, "final", 0))
    c = doctor.check_python_version()
    assert c.status is doctor.Status.FAIL
    assert "3.11" in c.fix


def test_uv_present(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/uv")
    c = doctor.check_uv()
    assert c.status is doctor.Status.OK


def test_uv_missing_is_warn(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    c = doctor.check_uv()
    assert c.status is doctor.Status.WARN
    assert c.fix is not None


def _clear_index_env(monkeypatch):
    for var in doctor._INDEX_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


_TEST_PROXY_HOST = "pypi-proxy.example.databricks.com"


def test_pypi_index_ok_clean_env(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.OK
    assert c.fix is None


def test_pypi_index_poisoned_lock_is_fail(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    (tmp_path / "uv.lock").write_text(
        f'source = {{ registry = "https://{_TEST_PROXY_HOST}/simple" }}\n'
    )
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.FAIL
    assert "uv.lock" in c.detail
    assert c.fix is not None


def test_pypi_index_env_var_is_warn(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    monkeypatch.setenv("UV_INDEX_URL", f"https://{_TEST_PROXY_HOST}/simple")
    c = doctor.check_pypi_index(tmp_path)  # no lock present
    assert c.status is doctor.Status.WARN
    assert "UV_INDEX_URL" in c.detail
    assert "UV_INDEX_URL" in c.fix


def test_pypi_index_unknown_nonpublic_env_var_is_warn(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://mirror.example.invalid/simple")
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.WARN
    assert "UV_DEFAULT_INDEX" in c.detail
    assert "mirror.example.invalid" not in c.detail


def test_pypi_index_public_env_var_is_ok(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    monkeypatch.setenv("PIP_INDEX_URL", "https://pypi.org/simple")
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.OK


def test_pypi_index_poisoned_lock_outranks_env(monkeypatch, tmp_path: Path):
    _clear_index_env(monkeypatch)
    monkeypatch.setenv("UV_INDEX_URL", f"https://{_TEST_PROXY_HOST}/simple")
    (tmp_path / "uv.lock").write_text(
        f'source = {{ registry = "https://{_TEST_PROXY_HOST}/simple" }}\n'
    )
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.FAIL  # the on-disk lock is the blocking case


def test_pypi_index_unknown_mirror_is_warn(monkeypatch, tmp_path: Path):
    """#416: a non-public host other than the known Databricks proxy
    (Artifactory, a corp mirror) has no rewrite rule in the deploy sanitizer —
    doctor warns and names it, but doesn't hard-fail (it may be reachable)."""
    _clear_index_env(monkeypatch)
    (tmp_path / "uv.lock").write_text(
        'source = { registry = "https://artifactory.corp.example.com/api/pypi/simple" }\n'
    )
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.WARN
    assert "artifactory.corp.example.com" in c.detail
    assert c.fix is not None


def test_pypi_index_public_lock_with_git_source_is_ok(monkeypatch, tmp_path: Path):
    """#416: git+https sources (e.g. apx-agent pinned from GitHub) are not
    package indexes and must not trip the unknown-mirror warning."""
    _clear_index_env(monkeypatch)
    (tmp_path / "uv.lock").write_text(
        'source = { registry = "https://pypi.org/simple" }\n'
        'source = { git = "https://github.com/stuagano/apx-agent.git?rev=abc" }\n'
        'url = "https://files.pythonhosted.org/x/foo-1.0-py3-none-any.whl"\n'
    )
    c = doctor.check_pypi_index(tmp_path)
    assert c.status is doctor.Status.OK


def test_databricks_cli_missing_is_warn(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    c = doctor.check_databricks_cli()
    assert c.status is doctor.Status.WARN
    assert "deploy" in c.detail


def test_uvicorn_present(monkeypatch):
    monkeypatch.setattr(doctor.importlib, "import_module", lambda m: object())
    c = doctor.check_uvicorn()
    assert c.status is doctor.Status.OK


def test_uvicorn_missing_is_warn(monkeypatch):
    def boom(m):
        raise ImportError("no module")

    monkeypatch.setattr(doctor.importlib, "import_module", boom)
    c = doctor.check_uvicorn()
    assert c.status is doctor.Status.WARN
    assert c.fix is not None
    assert "uvicorn[standard]" in c.fix
    assert "apx-agent[apps]" not in c.fix


def test_auth_ok(monkeypatch):
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_CLIENT_ID", raising=False)
    with patch("apx_agent.cli._databrickscfg_profiles", return_value=["DEFAULT"]):
        c = doctor.check_databricks_auth()
    assert c.status is doctor.Status.OK


def test_auth_no_profiles_first_timer(monkeypatch):
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    with patch("apx_agent.cli._databrickscfg_profiles", return_value=[]):
        c = doctor.check_databricks_auth()
    assert c.status is doctor.Status.FAIL
    assert "auth login" in c.fix


def test_auth_ambiguous_profiles(monkeypatch):
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    with patch("apx_agent.cli._databrickscfg_profiles", return_value=["DEFAULT", "prod"]):
        c = doctor.check_databricks_auth()
    assert c.status is doctor.Status.FAIL
    assert "DATABRICKS_CONFIG_PROFILE" in c.fix
    assert "prod" in c.fix


def test_workspace_skipped_when_auth_failed():
    c = doctor.check_databricks_workspace(auth_ok=False)
    assert c.status is doctor.Status.SKIP


def test_workspace_ok():
    me = MagicMock()
    me.user_name = "alice@example.com"
    client = MagicMock()
    client.current_user.me.return_value = me
    client.config.host = "https://x.cloud.databricks.com"
    with patch("databricks.sdk.WorkspaceClient", return_value=client):
        c = doctor.check_databricks_workspace(auth_ok=True)
    assert c.status is doctor.Status.OK
    assert "alice@example.com" in c.detail


def test_workspace_expired_token():
    client = MagicMock()
    client.current_user.me.side_effect = Exception("401 invalid access token")
    with patch("databricks.sdk.WorkspaceClient", return_value=client):
        c = doctor.check_databricks_workspace(auth_ok=True)
    assert c.status is doctor.Status.FAIL
    assert "auth login" in c.fix


def test_workspace_unreachable():
    client = MagicMock()
    client.current_user.me.side_effect = Exception("Name or service not known")
    with patch("databricks.sdk.WorkspaceClient", return_value=client):
        c = doctor.check_databricks_workspace(auth_ok=True)
    assert c.status is doctor.Status.FAIL
    assert "host" in c.fix.lower()


def test_workspace_forbidden():
    client = MagicMock()
    client.current_user.me.side_effect = Exception("403 PERMISSION_DENIED")
    with patch("databricks.sdk.WorkspaceClient", return_value=client):
        c = doctor.check_databricks_workspace(auth_ok=True)
    assert c.status is doctor.Status.FAIL
    assert "permission" in c.detail.lower() or "403" in c.detail


def _make_apps_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.apx.deploy]\nname='x'\n"
    )
    (tmp_path / "agent_server").mkdir()
    (tmp_path / "agent_server" / "start_server.py").write_text("# app\n")
    (tmp_path / "databricks.yml").write_text("bundle:\n  name: x\n")
    return tmp_path


def test_project_layout_missing(tmp_path: Path):
    c = doctor.check_project_layout(tmp_path)
    assert c.status is doctor.Status.SKIP
    assert c.fix is not None and "scaffold" in c.fix


def test_project_layout_apps(tmp_path: Path):
    _make_apps_project(tmp_path)
    c = doctor.check_project_layout(tmp_path)
    assert c.status is doctor.Status.OK


def test_target_apps(tmp_path: Path):
    _make_apps_project(tmp_path)
    c = doctor.check_target(tmp_path)
    assert c.status is doctor.Status.OK
    assert "apps destination" in c.detail
    assert "runtime" not in c.detail


def test_target_reports_declared_runtime(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.apx.deploy]\nname='x'\n"
    )
    (tmp_path / "agent.py").write_text("agent = Agent(name='x', target='durable_agent_server')\n")
    c = doctor.check_target(tmp_path)
    assert c.status is doctor.Status.OK
    assert "apps destination" in c.detail
    assert "runtime durable_agent_server" in c.detail


def test_databricks_yml_present(tmp_path: Path):
    _make_apps_project(tmp_path)
    c = doctor.check_databricks_yml(tmp_path)
    assert c.status is doctor.Status.OK


def test_databricks_yml_missing_in_project(tmp_path: Path):
    # A Bundle project; an omitted target is native and skips this check.
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='x'\n")
    (tmp_path / "agent.py").write_text("agent = Agent(name='x', target='responses_agent')\n")
    c = doctor.check_databricks_yml(tmp_path)
    assert c.status is doctor.Status.WARN
    assert c.fix is not None


def test_databricks_yml_skip_outside_project(tmp_path: Path):
    c = doctor.check_databricks_yml(tmp_path)
    assert c.status is doctor.Status.SKIP


def test_native_project_doctor_does_not_require_a_bundle(tmp_path: Path, monkeypatch):
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    generate_project(AgentConfig(name="direct", target="durable_agent_server"), tmp_path)
    c = doctor.check_databricks_yml(tmp_path)
    assert c.status is doctor.Status.SKIP
    assert "native Agent Bricks" in c.detail
    assert c.fix is None
    assert not (tmp_path / "agent_server").exists()
    assert doctor.check_project_layout(tmp_path).status is doctor.Status.OK
    imports = []
    monkeypatch.setattr(doctor.importlib, "import_module", lambda name: imports.append(name))
    assert doctor.check_extras(tmp_path).status is doctor.Status.OK
    assert imports == ["databricks_agentkit.runtime.app"]


def _make_langgraph_project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='x'\n")
    # app.py without databricks.yml → the flat create_app layout
    (tmp_path / "app.py").write_text("# flat create_app entry point\n")
    return tmp_path


def test_extras_apps_installed(tmp_path, monkeypatch):
    _make_apps_project(tmp_path)
    monkeypatch.setattr(doctor.importlib, "import_module", lambda m: None)
    c = doctor.check_extras(tmp_path)
    assert c.status is doctor.Status.OK
    assert "mlflow" in c.detail.lower() or "eval" in c.detail.lower()


def test_extras_apps_missing(tmp_path, monkeypatch):
    _make_apps_project(tmp_path)

    def boom(m):
        raise ImportError("no module")

    monkeypatch.setattr(doctor.importlib, "import_module", boom)
    c = doctor.check_extras(tmp_path)
    assert c.status is doctor.Status.FAIL
    assert "eval" in c.fix or "mlflow" in c.fix.lower()


def test_extras_langgraph_missing(tmp_path, monkeypatch):
    _make_langgraph_project(tmp_path)

    def boom(m):
        raise ImportError("no module")

    monkeypatch.setattr(doctor.importlib, "import_module", boom)
    c = doctor.check_extras(tmp_path)
    assert c.status is doctor.Status.FAIL
    assert "langgraph" in c.fix


def test_apx_install_found(monkeypatch):
    monkeypatch.setattr(doctor.importlib.metadata, "version", lambda _: "1.2.3")
    c = doctor.check_apx_install()
    assert c.status is doctor.Status.OK
    assert "1.2.3" in c.detail


def test_apx_install_not_found(monkeypatch):
    def boom(_):
        raise doctor.importlib.metadata.PackageNotFoundError("apx-agent")

    monkeypatch.setattr(doctor.importlib.metadata, "version", boom)
    c = doctor.check_apx_install()
    assert c.status is doctor.Status.OK
    assert "editable" in c.detail


class TestCheckDeclaredTools:
    _AUTH_EXTRAS = ("Workspace OAuth scopes", "App service principal", "App ACL")

    def _resource_checks(self, checks: list[doctor.Check]) -> list[doctor.Check]:
        return [c for c in checks if c.name not in self._AUTH_EXTRAS]

    @pytest.fixture(autouse=True)
    def isolate_agent_import(self, monkeypatch):
        import sys

        monkeypatch.delitem(sys.modules, "agent", raising=False)
        monkeypatch.setattr(sys, "path", list(sys.path))
        yield
        sys.modules.pop("agent", None)

    def _project(self, tmp_path: Path, tools: str = "", *, config: str = "", kwargs: str = "") -> Path:
        (tmp_path / "pyproject.toml").write_text(f"[tool.apx.deploy]\nname='x'\n{config}")
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent, ResourceSpec, build_tool\n"
            "from apx_agent.foundation_model import foundation_model_tool\n"
            "from apx_agent.genie import genie_agent_tool, genie_tool\n"
            "from apx_agent.vector_search import vector_search_tool\n"
            "from apx_agent.sql_tools import sql_tool\n"
            "from apx_agent.catalog import uc_function_tool, uc_function_toolkit\n"
            "from apx_agent.document_extract import document_extract_tool\n"
            f"agent = LlmAgent(name='x', target='responses_agent', tools=[{tools}]{kwargs})\n"
        )
        return tmp_path

    def test_empty_python_agent_returns_empty(self, tmp_path):
        self._project(tmp_path)
        with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
            assert self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True)) == []

    def test_not_apx_project_returns_empty(self, tmp_path):
        assert doctor.check_declared_tools(tmp_path, auth_ok=True) == []

    @pytest.mark.parametrize("auth_ok", [True, False])
    def test_legacy_tools_report_migration_without_resource_calls(self, tmp_path, auth_ok):
        self._project(tmp_path, config="\n[[tool.apx.tools]]\ntype='genie'\nspace_id='old-space'\n")
        with patch("apx_agent._defaults._make_workspace_client") as make_ws:
            checks = doctor.check_declared_tools(tmp_path, auth_ok=auth_ok)
        assert len(checks) == 1
        assert checks[0].status is Status.FAIL
        assert "tool.apx.tools" in checks[0].detail
        assert "Python factories" in checks[0].detail  # the rejection names its own next step
        make_ws.assert_not_called()

    def test_config_load_failure_reports_could_not_load(self, tmp_path, monkeypatch):
        self._project(tmp_path)
        monkeypatch.setenv("APX_AGENT_NAME", " ")  # a blank override makes the config load raise
        with patch("apx_agent._defaults._make_workspace_client") as make_ws:
            [check] = doctor.check_declared_tools(tmp_path, auth_ok=True)
        assert check.status is Status.FAIL
        assert check.detail == "Could not load agent config: APX_AGENT_NAME must not be blank"
        assert check.fix == "Fix the agent configuration in pyproject.toml."
        make_ws.assert_not_called()

    def test_inspection_failure_reports_could_not_inspect(self, tmp_path, monkeypatch):
        # Routed through the shared project-plan builder (apx-4oqo): patching it
        # must reach doctor's Declared tools row.
        self._project(tmp_path)

        def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr("apx_agent._genie_access.build_project_plan", boom)
        with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
            [check] = doctor.check_declared_tools(tmp_path, auth_ok=True)
        assert check.status is Status.FAIL
        assert check.detail == "Could not inspect Python agent resources: boom"
        assert check.fix == "Fix the agent module imports, tool declarations, or authorization configuration."

    def test_auth_unavailable_skips_import_and_session_probe(self, tmp_path):
        self._project(tmp_path, "genie_tool('space-1')", kwargs=(
            ", session={'type': 'lakebase', 'warehouse_id': 'session-wh'}"
        ))
        with patch("apx_agent._wiring.resolve_agent") as resolve, \
                patch("apx_agent._defaults._make_workspace_client") as make_ws:
            checks = doctor.check_declared_tools(tmp_path, auth_ok=False)
        assert checks
        assert all(c.status is Status.SKIP for c in checks)
        assert any("Session warehouse" in c.name for c in checks)
        resolve.assert_not_called()
        make_ws.assert_not_called()

    def _genie_full_access(self, ws: MagicMock) -> None:
        """Fake a readable space whose platform access the doctor identity holds (#1315)."""
        from types import SimpleNamespace

        ws.genie.get_space.return_value = SimpleNamespace(
            warehouse_id="wh-1", serialized_space='{"version": 2, "data_sources": {}}'
        )
        entry = SimpleNamespace(
            user_name="me@example.com", group_name=None, service_principal_name=None,
            all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value="CAN_RUN"))],
        )
        ws.permissions.get.return_value = SimpleNamespace(access_control_list=[entry])
        ws.warehouses.get_permissions.return_value = SimpleNamespace(
            access_control_list=[SimpleNamespace(
                user_name="me@example.com", group_name=None, service_principal_name=None,
                all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value="CAN_USE"))],
            )]
        )
        ws.current_user.me.return_value = SimpleNamespace(user_name="me@example.com")

    def test_python_factory_resources_are_probed(self, tmp_path):
        self._project(tmp_path, "genie_tool('space-1'), vector_search_tool('cat.sch.idx'), sql_tool(warehouse_id='wh-abc')")
        ws = MagicMock()
        self._genie_full_access(ws)
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 3
        others = [c for c in checks if not c.name.startswith("Genie access")]
        assert all(c.status is Status.OK for c in others)
        assert all("checking identity" in c.detail for c in others)
        # The Genie row proves runtime access for the doctor identity and warns about end users.
        [genie] = [c for c in checks if c.name.startswith("Genie access")]
        assert genie.status is Status.WARN
        assert "every end user" in genie.detail
        ws.genie.get_space.assert_called_once_with("space-1", include_serialized_space=True)
        ws.vector_search_indexes.get_index.assert_called_once_with(index_name="cat.sch.idx")
        ws.warehouses.get.assert_called_once_with(id="wh-abc")

    def test_sandbox_tool_binding_reports_a_disabled_preview(self, tmp_path):
        from databricks.sdk.errors.base import DatabricksError

        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='x'\n")
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent, sandbox_tool\n"
            "agent = LlmAgent(name='x', target='responses_agent', tools=[sandbox_tool()])\n"
        )
        ws = MagicMock()
        ws.api_client.do.side_effect = DatabricksError("Sandbox is not enabled", error_code="FEATURE_DISABLED")
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert [(c.name, c.status) for c in checks] == [("Service (system.ai.sandbox, auth=user)", Status.FAIL)]
        assert "Previews page" in checks[0].fix

    def test_uc_function_resource_is_probed(self, tmp_path):
        self._project(tmp_path, "uc_function_tool('main.tools.my_fn')")
        ws = MagicMock()
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 1
        assert checks[0].status is Status.OK
        ws.functions.get.assert_called_once_with(name="main.tools.my_fn")

    def test_uc_toolkit_expands_to_function_resources(self, tmp_path):
        from types import SimpleNamespace

        self._project(tmp_path, "*uc_function_toolkit('main.tools')")
        ws = MagicMock()
        ws.functions.list.return_value = [SimpleNamespace(name="my_fn", full_name="main.tools.my_fn", comment="Do work")]
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("databricks.sdk.WorkspaceClient", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 1
        assert checks[0].status is Status.OK
        ws.functions.list.assert_called_once_with(catalog_name="main", schema_name="tools")
        ws.functions.get.assert_any_call(name="main.tools.my_fn")

    def test_document_extract_warehouse_is_probed(self, tmp_path):
        self._project(tmp_path, "document_extract_tool(warehouse_id='wh-doc', volume='main.docs.raw', schema={'type': 'object'})")
        ws = MagicMock()
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 1
        assert checks[0].status is Status.OK
        ws.warehouses.get.assert_called_once_with(id="wh-doc")

    def test_duplicate_resources_are_probed_once(self, tmp_path):
        self._project(tmp_path, "genie_tool('space-1', name='first'), genie_tool('space-1', name='second')")
        ws = MagicMock()
        self._genie_full_access(ws)
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 1
        assert checks[0].status is Status.WARN  # user-identity row: verified for doctor, warns about end users
        ws.genie.get_space.assert_called_once_with("space-1", include_serialized_space=True)

    def test_genie_agent_volumes_are_probed_and_name_the_preview(self, tmp_path):
        self._project(tmp_path, "genie_agent_tool('space-1', volumes=['main.docs.board'])")
        ws = MagicMock()
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        volume = next(c for c in checks if c.name == "UC volume (main.docs.board)")
        assert volume.status is Status.OK
        assert "Analyze Files in Volumes with Genie Agents" in volume.detail
        assert "several minutes" in volume.detail and "volume_index_not_ready" in volume.detail
        ws.volumes.read.assert_called_once_with("main.docs.board")

    def test_genie_agent_volume_not_readable_warns_with_the_privilege(self, tmp_path):
        self._project(tmp_path, "genie_agent_tool('space-1', volumes=['main.docs.board'])")
        ws = MagicMock()
        ws.volumes.read.side_effect = RuntimeError("404 not found")
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        volume = next(c for c in checks if c.name == "UC volume (main.docs.board)")
        assert volume.status is Status.WARN
        assert "READ VOLUME" in volume.fix

    def test_genie_not_found(self, tmp_path):
        from types import SimpleNamespace

        from databricks.sdk.errors import NotFound

        self._project(tmp_path, "genie_tool('bad-space')")
        ws = MagicMock()
        ws.current_user.me.return_value = SimpleNamespace(user_name="me@example.com")
        ws.genie.get_space.side_effect = NotFound("bad-space")
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert checks[0].status is Status.FAIL
        assert "does not exist" in checks[0].detail
        assert "bad-space" in checks[0].detail

    # One row per host-bound kind (#968): (tool expr, row name, ws getter path, expected call kwargs/args).
    _LAKEBASE = "build_tool(lambda q: q, name='lb', description='d', resources=[ResourceSpec('lakebase_instance', 'lb-x')])"
    _SERVING = "build_tool(lambda q: q, name='ep', description='d', resources=[ResourceSpec('serving_endpoint', 'ep-x')])"
    _WORKSPACE_BOUND = {
        "sql_warehouse": ("sql_tool(warehouse_id='wh-x')", "SQL warehouse (wh-x)", "warehouses.get", "wh-x"),
        "serving_endpoint": (_SERVING, "Serving endpoint (ep-x)", "serving_endpoints.get", "ep-x"),
        "lakebase_instance": (_LAKEBASE, "Lakebase (lb-x)", "database.get_database_instance", "lb-x"),
    }

    def _probe(self, tmp_path, kind, *, side_effect=None):
        tools, row, path, ident = self._WORKSPACE_BOUND[kind]
        self._project(tmp_path, tools)
        ws = MagicMock()
        getter = ws
        for attr in path.split("."):
            getter = getattr(getter, attr)
        getter.side_effect = side_effect
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        (check,) = [c for c in checks if c.name == row]
        assert getter.call_count == 1
        assert ident in (*getter.call_args.args, *getter.call_args.kwargs.values())
        return check, ident

    @pytest.mark.parametrize("kind", ["sql_warehouse", "serving_endpoint", "lakebase_instance"])
    def test_workspace_bound_resource_404_names_it_and_obo_scope(self, tmp_path, kind):
        check, ident = self._probe(tmp_path, kind, side_effect=RuntimeError("404 RESOURCE_DOES_NOT_EXIST"))
        # WARN, not FAIL: doctor runs as the local identity, so a 404 can also mean "no access".
        assert check.status is Status.WARN
        assert ident in check.detail
        assert ident in check.fix
        assert "The forwarded OBO token cannot leave the app workspace" in check.detail

    @pytest.mark.parametrize("kind", ["serving_endpoint", "lakebase_instance"])
    def test_workspace_bound_resource_found_is_ok(self, tmp_path, kind):
        check, _ = self._probe(tmp_path, kind)
        assert check.status is Status.OK
        assert check.fix is None
        assert "OBO token" not in check.detail

    def test_session_warehouse_is_still_probed(self, tmp_path):
        self._project(tmp_path, kwargs=(
            ", session={'type': 'lakebase', 'warehouse_id': 'session-wh'}"
        ))
        ws = MagicMock()
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
            checks = self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True))
        assert len(checks) == 1
        assert checks[0].name == "Session warehouse (session-wh)"
        assert checks[0].status is Status.OK
        ws.warehouses.get.assert_called_once_with(id="session-wh")

    def test_sql_no_warehouse_id_has_no_resource(self, tmp_path):
        self._project(tmp_path, "sql_tool()")
        with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
            assert self._resource_checks(doctor.check_declared_tools(tmp_path, auth_ok=True)) == []

    def test_import_error_is_a_failure_not_no_tools(self, tmp_path):
        self._project(tmp_path, "missing_factory()")
        with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
            checks = doctor.check_declared_tools(tmp_path, auth_ok=True)
        assert len(checks) == 1
        assert checks[0].status is Status.FAIL
        assert "missing_factory" in checks[0].detail

    def test_invalid_config_is_a_failure_not_no_tools(self, tmp_path):
        self._project(tmp_path, kwargs=", identity='not-an-identity'")
        # A fake client, so the check reaches the agent import (identity is validated there) without real auth.
        with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
            checks = doctor.check_declared_tools(tmp_path, auth_ok=True)
        assert len(checks) == 1
        assert checks[0].status is Status.FAIL
        assert "identity" in checks[0].detail

    def test_workspace_client_failure_is_reported(self, tmp_path):
        self._project(tmp_path, "genie_tool('space-1')")
        with patch("apx_agent._defaults._make_workspace_client", side_effect=RuntimeError("auth expired")):
            checks = doctor.check_declared_tools(tmp_path, auth_ok=True)
        assert len(checks) == 1
        assert checks[0].status is Status.FAIL
        assert "auth expired" in checks[0].detail


def test_auth_sdk_not_importable(monkeypatch):
    """A broken/minimal install where databricks-sdk can't be imported FAILs
    fast with a clear message, rather than passing through to a deep traceback
    later (intentional hardening — databricks-sdk is a hard dependency)."""
    import sys
    import types

    # A stand-in module without `Config` makes `from databricks.sdk.core import
    # Config` raise ImportError, exercising the SDK-not-importable branch.
    fake = types.ModuleType("databricks.sdk.core")
    monkeypatch.setitem(sys.modules, "databricks.sdk.core", fake)
    c = doctor.check_databricks_auth()
    assert c.status is doctor.Status.FAIL
    assert "databricks-sdk not importable" in c.detail


class TestCheckModelEndpoint:
    def _make_pyproject(self, tmp_path: Path, model: str) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text(
            f"from apx_agent import LlmAgent\nagent = LlmAgent(name='x', model={model!r})\n"
        )

    def test_no_pyproject_returns_none(self, tmp_path: Path):
        assert doctor.check_model_endpoint(tmp_path, auth_ok=True) is None

    def test_auth_not_ok_returns_none(self, tmp_path: Path):
        self._make_pyproject(tmp_path, "databricks-claude-sonnet-4-6")
        assert doctor.check_model_endpoint(tmp_path, auth_ok=False) is None

    def test_no_model_key_returns_none(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text("from apx_agent import LlmAgent\nagent = LlmAgent(name='x')\n")
        assert doctor.check_model_endpoint(tmp_path, auth_ok=True) is None

    def test_foundation_endpoint_is_looked_up_as_system_ai_service(self, tmp_path: Path):
        self._make_pyproject(tmp_path, "databricks-claude-sonnet-4-6")
        ws = MagicMock()
        ws.api_client.do.return_value = {
            "name": "model-services/system.ai.claude-sonnet-4-6"
        }
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_model_endpoint(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.OK
        ws.api_client.do.assert_called_once_with(
            "GET", "/api/2.1/unity-catalog/model-services/system.ai.claude-sonnet-4-6"
        )
        ws.serving_endpoints.get.assert_not_called()

    def test_model_service_found_returns_ok(self, tmp_path: Path):
        self._make_pyproject(tmp_path, "system.ai.claude-sonnet-4-6")
        ws = MagicMock()
        ws.api_client.do.return_value = {
            "name": "model-services/system.ai.claude-sonnet-4-6"
        }
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_model_endpoint(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.OK
        ws.api_client.do.assert_called_once_with(
            "GET", "/api/2.1/unity-catalog/model-services/system.ai.claude-sonnet-4-6"
        )
        ws.serving_endpoints.get.assert_not_called()

    def test_model_service_not_found_returns_fail(self, tmp_path: Path):
        self._make_pyproject(tmp_path, "system.ai.missing-model")
        ws = MagicMock()
        ws.api_client.do.side_effect = Exception("404 Not Found")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_model_endpoint(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.FAIL
        assert "not found" in c.detail
        assert "agent.py" in c.fix

    def test_model_service_other_error_returns_warn(self, tmp_path: Path):
        self._make_pyproject(tmp_path, "system.ai.claude-sonnet-4-6")
        ws = MagicMock()
        ws.api_client.do.side_effect = Exception("connection timeout")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_model_endpoint(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.WARN


class TestCheckGatewayGuardrails:
    def _make_apps_project(self, tmp_path: Path, model: str, extra_kwargs: str = "") -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            f"agent = LlmAgent(name='x', model={model!r}{extra_kwargs})\n"
        )
        (tmp_path / "agent_server").mkdir()
        (tmp_path / "agent_server" / "start_server.py").write_text("app = None\n")

    def test_not_apx_project_returns_none(self, tmp_path: Path):
        assert doctor.check_gateway_guardrails(tmp_path, auth_ok=True) is None

    def test_auth_not_ok_returns_none(self, tmp_path: Path):
        self._make_apps_project(tmp_path, "databricks-claude-sonnet-4-6")
        assert doctor.check_gateway_guardrails(tmp_path, auth_ok=False) is None

    def test_no_model_key_returns_none(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text("from apx_agent import LlmAgent\nagent = LlmAgent(name='x')\n")
        (tmp_path / "agent_server").mkdir()
        (tmp_path / "agent_server" / "start_server.py").write_text("app = None\n")
        assert doctor.check_gateway_guardrails(tmp_path, auth_ok=True) is None

    def test_non_apps_target_returns_none(self, tmp_path: Path):
        self._make_apps_project(tmp_path, "databricks-claude-sonnet-4-6")
        with patch(
            "apx_agent.cli._detect_target",
            return_value=type("T", (), {"target": "model-serving"})(),
        ):
            assert doctor.check_gateway_guardrails(tmp_path, auth_ok=True) is None

    def test_serving_guardrails_do_not_apply(self, tmp_path: Path):
        """A serving-endpoint guardrail must not count as covering the chat model."""
        self._make_apps_project(tmp_path, "databricks-claude-sonnet-4-6")
        with patch("databricks.sdk.WorkspaceClient") as ws_cls:
            c = doctor.check_gateway_guardrails(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.WARN
        assert "do not apply" in c.detail
        assert c.detail.endswith(
            "Unverified: model-services/system.ai.claude-sonnet-4-6"
        )
        assert c.fix is not None
        assert "UI-only" in c.detail
        assert "ASK" in c.detail
        assert "ASK" in c.fix
        assert "Guardrail type External" in c.fix
        assert "cannot pause" in c.fix
        ws_cls.assert_not_called()

    def test_uc_model_service_also_abstains(self, tmp_path: Path):
        self._make_apps_project(tmp_path, "system.ai.claude-sonnet-4-6")
        with patch("databricks.sdk.WorkspaceClient") as ws_cls:
            c = doctor.check_gateway_guardrails(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.WARN
        assert "Unity Catalog AI Gateway" in c.detail
        assert "model-services/system.ai.claude-sonnet-4-6" in c.detail
        assert "Unity Gateway UI" in c.fix
        ws_cls.assert_not_called()

    def test_lists_declared_attachment_targets(self, tmp_path: Path):
        """Every declared attachment target is named for the UI check, once."""
        attachments = [
            {"name": "tools", "target_type": "mcp_service", "target": "mcp-services/main.tools.search"},
            {"name": "tools-again", "target_type": "mcp_service", "target": "mcp-services/main.tools.search"},
        ]
        self._make_apps_project(
            tmp_path, "system.ai.claude-sonnet-4-6",
            f", service_policies={{'attachments': {attachments!r}}}",
        )
        c = doctor.check_gateway_guardrails(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.WARN
        assert c.detail.endswith(
            "Unverified: model-services/system.ai.claude-sonnet-4-6, "
            "mcp_service:mcp-services/main.tools.search"
        )


def test_external_guardrail_doc_records_the_ui_step_and_runtime_verdicts() -> None:
    """The author page is the read-back for a check that cannot call an API."""
    page = Path(__file__).resolve().parents[2] / "docs/safety/unity-gateway-external-guardrails.md"
    anchors = (
        "Guardrail type**, select **External",
        "The Unity AI Gateway refused this model call",
        "The Unity AI Gateway refused this MCP call",
        "holding this MCP call for approval",
        "A model service cannot pause for approval",
        "databricks-sdk` 0.170.0",
        "-32042",
        "UI-only",
    )
    verify(*(
        Artifact(str(page), min_bytes=2000, must_contain=anchor)
        for anchor in anchors
    ))
    def _project(self, tmp_path: Path, catalog: str, schema: str) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text(
            "from apx_agent import DataAgent\n"
            f"agent = DataAgent({catalog!r}, {schema!r}, name='x')\n"
        )

    def test_no_pyproject_returns_none(self, tmp_path: Path):
        assert doctor.check_uc_data_source(tmp_path, auth_ok=True) is None

    def test_auth_not_ok_returns_none(self, tmp_path: Path):
        self._project(tmp_path, "main", "sales")
        assert doctor.check_uc_data_source(tmp_path, auth_ok=False) is None

    def test_no_template_catalog_returns_none(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        assert doctor.check_uc_data_source(tmp_path, auth_ok=True) is None

    def test_schema_found_returns_ok(self, tmp_path: Path):
        self._project(tmp_path, "main", "sales")
        ws = MagicMock()
        ws.schemas.get.return_value = MagicMock()
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_uc_data_source(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.OK
        ws.schemas.get.assert_called_once_with(full_name="main.sales")

    def test_schema_not_found_returns_fail(self, tmp_path: Path):
        self._project(tmp_path, "main", "sales")
        ws = MagicMock()
        ws.schemas.get.side_effect = Exception("404 Not Found")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_uc_data_source(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.FAIL
        assert "not found" in c.detail
        assert "USE SCHEMA" in c.fix

    def test_schema_permission_denied_returns_fail(self, tmp_path: Path):
        self._project(tmp_path, "main", "sales")
        ws = MagicMock()
        ws.schemas.get.side_effect = Exception("403 permission denied")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_uc_data_source(tmp_path, auth_ok=True)
        assert c is not None
        assert c.status is Status.FAIL
        assert "USE SCHEMA" in c.fix


class TestCheckAppsEnabled:
    def test_auth_not_ok_returns_none(self):
        assert doctor.check_apps_enabled(auth_ok=False) is None

    def test_apps_enabled_returns_ok(self):
        ws = MagicMock()
        ws.apps.list.return_value = iter([])
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_apps_enabled(auth_ok=True)
        assert c is not None
        assert c.status is Status.OK

    def test_apps_disabled_returns_warn(self):
        ws = MagicMock()
        ws.apps.list.side_effect = Exception("404 feature not enabled")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_apps_enabled(auth_ok=True)
        assert c is not None
        assert c.status is Status.WARN
        assert "enable Databricks Apps" in c.fix and "model-serving" not in c.fix

    def test_other_error_returns_none(self):
        ws = MagicMock()
        ws.apps.list.side_effect = Exception("network timeout")
        with patch("databricks.sdk.WorkspaceClient", return_value=ws):
            c = doctor.check_apps_enabled(auth_ok=True)
        assert c is None


# ---------------------------------------------------------------------------
# check_deploy_provenance (issue #403)
# ---------------------------------------------------------------------------


class TestCheckDeployProvenance:
    """Drift check: latest deployed version's git provenance vs local HEAD."""

    HEAD = "a" * 40
    OTHER = "0" * 40

    def _project(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.apx.deploy]\nregistered_model = "main.agents.x"\n'
        )

    def _mv(self, version: str, tags: dict):
        from types import SimpleNamespace
        return SimpleNamespace(version=version, tags=tags)

    def _run(self, tmp_path: Path, monkeypatch, *, versions=None, error=None):
        self._project(tmp_path)
        monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: self.HEAD)
        client = MagicMock()
        if error is not None:
            client.search_model_versions.side_effect = error
        else:
            client.search_model_versions.return_value = versions or []
            by_version = {str(v.version): v for v in (versions or [])}
            client.get_model_version.side_effect = (
                lambda name, version: by_version[str(version)]
            )
        with patch("mlflow.tracking.MlflowClient", return_value=client):
            return doctor.check_deploy_provenance(tmp_path, auth_ok=True)

    def test_none_outside_apx_project(self, tmp_path: Path):
        assert doctor.check_deploy_provenance(tmp_path, auth_ok=True) is None

    def test_none_when_auth_unavailable(self, tmp_path: Path):
        self._project(tmp_path)
        assert doctor.check_deploy_provenance(tmp_path, auth_ok=False) is None

    def test_none_when_no_uc_name_resolves(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        assert doctor.check_deploy_provenance(tmp_path, auth_ok=True) is None

    def test_skip_when_not_a_git_repo(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path)
        monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: None)
        c = doctor.check_deploy_provenance(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.SKIP
        assert "not a git repo" in c.detail

    def test_ok_when_latest_deploy_matches_head(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, versions=[
            self._mv("1", {"apx.apps.git_sha": self.OTHER}),
            self._mv("2", {"apx.apps.git_sha": self.HEAD, "apx.git_dirty": "false"}),
        ])
        assert c.status is Status.OK
        assert "version 2 matches local HEAD" in c.detail

    def test_warn_on_drift(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, versions=[
            self._mv("3", {"apx.apps.git_sha": self.OTHER, "apx.git_dirty": "false"}),
        ])
        assert c.status is Status.WARN
        assert "drift" in c.detail
        assert self.OTHER[:12] in c.detail and self.HEAD[:12] in c.detail
        assert c.fix is not None

    def test_warn_on_dirty_tree_deploy(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, versions=[
            self._mv("4", {"apx.apps.git_sha": self.HEAD, "apx.git_dirty": "true"}),
        ])
        assert c.status is Status.WARN
        assert "uncommitted changes" in c.detail

    def test_skip_when_nothing_deployed(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, versions=[])
        assert c.status is Status.SKIP
        assert "no deployed versions" in c.detail

    def test_skip_when_version_predates_provenance(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, versions=[self._mv("5", {})])
        assert c.status is Status.SKIP
        assert "no recorded git provenance" in c.detail

    def test_degrades_to_skip_when_uc_unreachable(self, tmp_path: Path, monkeypatch):
        c = self._run(tmp_path, monkeypatch, error=ConnectionError("offline"))
        assert c.status is Status.SKIP
        assert "could not verify deployed provenance" in c.detail


# ---------------------------------------------------------------------------
# check_sub_agents + probe_sub_agents (issue #445)
# ---------------------------------------------------------------------------


def _sub_probe(url: str, reachable: bool, name: str | None = None, error: str | None = None):
    return doctor.SubAgentProbe(url=url, reachable=reachable, name=name, error=error)


def test_sub_agent_probe_as_dict_optional_keys():
    """JSON shape: name only when reachable, error only when not."""
    ok = _sub_probe("https://a.example.com", True, name="orders-agent").as_dict()
    assert ok == {"url": "https://a.example.com", "reachable": True, "name": "orders-agent"}
    bad = _sub_probe("https://b.example.com", False, error="connection refused").as_dict()
    assert bad == {"url": "https://b.example.com", "reachable": False, "error": "connection refused"}


def test_probe_sub_agents_unset_env_ref_is_unreachable(monkeypatch):
    """$VAR refs resolve like the runtime wiring; unset reports, never raises."""
    monkeypatch.delenv("APX_445_MISSING", raising=False)
    probes = doctor.probe_sub_agents(["$APX_445_MISSING"])
    assert probes == [
        doctor.SubAgentProbe(
            url="$APX_445_MISSING",
            reachable=False,
            error="env ref resolved to empty — variable unset",
        )
    ]


class TestCheckSubAgents:
    """Declared sub-agent card reachability — WARN at worst, absent when undeclared."""

    URLS = '["https://a.example.com", "https://b.example.com"]'

    def _project(self, tmp_path: Path, sub_agents: str) -> None:
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "orchestrator"\n')
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            f"agent = LlmAgent(name='orchestrator', sub_agents={sub_agents})\n"
        )

    def test_none_outside_apx_project(self, tmp_path: Path):
        assert doctor.check_sub_agents(tmp_path) is None

    def test_none_when_no_sub_agents_declared(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        assert doctor.check_sub_agents(tmp_path) is None

    def test_ok_when_all_reachable(self, tmp_path: Path):
        self._project(tmp_path, self.URLS)
        probes = [
            _sub_probe("https://a.example.com", True, name="orders-agent"),
            _sub_probe("https://b.example.com", True, name="billing-agent"),
        ]
        with patch("apx_agent._doctor.probe_sub_agents", return_value=probes) as mock:
            c = doctor.check_sub_agents(tmp_path)
        assert c is not None and c.status is Status.OK
        assert "all 2 reachable" in c.detail
        assert "orders-agent" in c.detail and "billing-agent" in c.detail
        mock.assert_called_once_with(
            ["https://a.example.com", "https://b.example.com"]
        )

    def test_warn_never_fail_lists_unreachable(self, tmp_path: Path):
        """Network flakiness must not redden doctor — a dead peer is a WARN."""
        self._project(tmp_path, self.URLS)
        probes = [
            _sub_probe("https://a.example.com", True, name="orders-agent"),
            _sub_probe(
                "https://b.example.com", False,
                error="HTTP 404 from https://b.example.com/.well-known/agent.json",
            ),
        ]
        with patch("apx_agent._doctor.probe_sub_agents", return_value=probes):
            c = doctor.check_sub_agents(tmp_path)
        assert c is not None and c.status is Status.WARN
        assert "1/2 unreachable" in c.detail
        assert "https://b.example.com: HTTP 404" in c.detail
        assert "https://a.example.com:" not in c.detail  # reachable peer not blamed
        assert c.fix is not None and ".well-known/agent.json" in c.fix

    def test_run_checks_includes_sub_agents_when_declared(self, tmp_path: Path):
        self._project(tmp_path, '["https://a.example.com"]')
        probes = [_sub_probe("https://a.example.com", True, name="orders-agent")]
        with patch("apx_agent._doctor.probe_sub_agents", return_value=probes):
            groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        sub = next((c for c in project if c.name == "Sub-agents"), None)
        assert sub is not None and sub.status is Status.OK

    def test_run_checks_skips_cleanly_when_undeclared(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        assert all(c.name != "Sub-agents" for c in project)


# ---------------------------------------------------------------------------
# check_a2a_trust — per-hop OBO is the A2A boundary (issue #814)
# ---------------------------------------------------------------------------


class TestCheckA2ATrust:
    """App-peer declarations WARN that trust rides on OBO, not SP-to-SP CAN_USE."""

    def _project(self, tmp_path: Path, kwargs: str) -> None:
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "orchestrator"\n')
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            f"agent = LlmAgent(name='orchestrator'{kwargs})\n"
        )

    def test_none_outside_apx_project(self, tmp_path: Path):
        assert doctor.check_a2a_trust(tmp_path) is None

    def test_none_when_no_app_peers(self, tmp_path: Path):
        self._project(tmp_path, ', sub_agents=["https://example.com/agent"]')
        assert doctor.check_a2a_trust(tmp_path) is None

    def test_none_when_nothing_declared(self, tmp_path: Path):
        self._project(tmp_path, "")
        assert doctor.check_a2a_trust(tmp_path) is None

    def test_warn_on_sub_agent_app_peer(self, tmp_path: Path):
        self._project(
            tmp_path,
            ', sub_agents=["https://peer.cloud.databricksapps.com"]',
        )
        c = doctor.check_a2a_trust(tmp_path)
        assert c is not None and c.status is Status.WARN
        assert c.status is not Status.FAIL
        assert "OBO" in c.detail
        assert "CAN_USE" in c.detail
        assert "share one SP" in c.detail
        assert "https://peer.cloud.databricksapps.com" in c.detail
        assert c.fix is not None and "X-Forwarded-Access-Token" in c.fix

    def test_warn_on_named_binding_app_peer(self, tmp_path: Path):
        self._project(
            tmp_path,
            ', bindings={"pricing": "https://pricing.cloud.databricksapps.com/.well-known/agent.json"}',
        )
        c = doctor.check_a2a_trust(tmp_path)
        assert c is not None and c.status is Status.WARN
        assert "https://pricing.cloud.databricksapps.com" in c.detail
        assert "/.well-known/agent.json" not in c.detail

    def test_resolves_env_backed_binding(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("PRICING_APP_URL", "https://pricing.cloud.databricksapps.com")
        self._project(
            tmp_path,
            ', bindings={"pricing": "$PRICING_APP_URL"}',
        )
        c = doctor.check_a2a_trust(tmp_path)
        assert c is not None and c.status is Status.WARN
        assert "https://pricing.cloud.databricksapps.com" in c.detail

    def test_unset_env_ref_is_skipped(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("PRICING_APP_URL", raising=False)
        self._project(
            tmp_path,
            ', bindings={"pricing": "$PRICING_APP_URL"}',
        )
        assert doctor.check_a2a_trust(tmp_path) is None

    def test_run_checks_includes_a2a_trust_when_declared(self, tmp_path: Path):
        self._project(
            tmp_path,
            ', sub_agents=["https://peer.cloud.databricksapps.com"]',
        )
        groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        trust = next((c for c in project if c.name == "A2A trust"), None)
        assert trust is not None and trust.status is Status.WARN

    def test_run_checks_skips_when_no_app_peers(self, tmp_path: Path):
        self._project(tmp_path, "")
        groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        assert all(c.name != "A2A trust" for c in project)


# ---------------------------------------------------------------------------
# check_abac_compute_floor — ABAC runtime floor (serverless / DBR 16.4+)
# ---------------------------------------------------------------------------


class TestCheckAbacComputeFloor:
    def _project(self, tmp_path: Path, kwargs: str = "") -> Path:
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            f"agent = LlmAgent(name='x'{kwargs})\n"
        )
        return tmp_path

    def _data_block(self) -> str:
        return (
            ", data={'governed_tags': [{'name': 'env', 'values': ['dev']}], "
            "'tables': [{'name': 'c.s.t', 'tags': {'env': 'dev'}}]}"
        )

    def test_none_outside_apx_project(self, tmp_path: Path):
        assert doctor.check_abac_compute_floor(tmp_path, auth_ok=True) is None

    def test_none_when_no_data_block(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path)
        monkeypatch.chdir(tmp_path)
        assert doctor.check_abac_compute_floor(tmp_path, auth_ok=True) is None

    def test_skip_when_auth_unavailable(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        c = doctor.check_abac_compute_floor(tmp_path, auth_ok=False)
        assert c is not None and c.status is Status.SKIP
        assert "auth unavailable" in c.detail

    def test_ok_serverless_warehouse(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        from types import SimpleNamespace
        ws = MagicMock()
        ws.warehouses.get.return_value = SimpleNamespace(
            name="wh-serverless",
            enable_serverless_compute=True,
            channel=SimpleNamespace(name="CHANNEL_NAME_CURRENT"),
        )
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("apx_agent._sql.get_warehouse_id", return_value="wh-1"):
            c = doctor.check_abac_compute_floor(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.OK
        assert "serverless" in c.detail

    def test_ok_current_channel(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        from types import SimpleNamespace
        ws = MagicMock()
        ws.warehouses.get.return_value = SimpleNamespace(
            name="wh-pro",
            enable_serverless_compute=False,
            channel=SimpleNamespace(name="CHANNEL_NAME_CURRENT"),
        )
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("apx_agent._sql.get_warehouse_id", return_value="wh-1"):
            c = doctor.check_abac_compute_floor(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.OK
        assert "tracks current DBR" in c.detail

    def test_warn_custom_channel(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        from types import SimpleNamespace
        ws = MagicMock()
        ws.warehouses.get.return_value = SimpleNamespace(
            name="wh-pinned",
            enable_serverless_compute=False,
            channel=SimpleNamespace(name="CHANNEL_NAME_CUSTOM"),
        )
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("apx_agent._sql.get_warehouse_id", return_value="wh-1"):
            c = doctor.check_abac_compute_floor(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.WARN
        assert "below the ABAC floor" in c.detail
        assert c.fix is not None and "serverless" in c.fix

    def test_warn_warehouse_unresolvable(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        ws = MagicMock()
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("apx_agent._sql.get_warehouse_id", side_effect=RuntimeError("no warehouse")):
            c = doctor.check_abac_compute_floor(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.WARN
        assert "could not resolve" in c.detail

    def test_session_warehouse_takes_precedence(self, tmp_path: Path, monkeypatch):
        self._project(
            tmp_path,
            ", target='responses_agent'"  # Lakebase session = compatibility contract
            ", session={'type': 'lakebase', 'warehouse_id': 'sess-wh'}"
            + self._data_block(),
        )
        monkeypatch.chdir(tmp_path)
        from types import SimpleNamespace
        ws = MagicMock()
        ws.warehouses.get.return_value = SimpleNamespace(
            name="sess", enable_serverless_compute=True,
            channel=SimpleNamespace(name="CHANNEL_NAME_CURRENT"),
        )
        with patch("apx_agent._defaults._make_workspace_client", return_value=ws), \
                patch("apx_agent._sql.get_warehouse_id") as mock_discover:
            c = doctor.check_abac_compute_floor(tmp_path, auth_ok=True)
        assert c is not None and c.status is Status.OK
        mock_discover.assert_not_called()
        ws.warehouses.get.assert_called_once_with("sess-wh")

    def test_run_checks_includes_abac_when_declared(self, tmp_path: Path, monkeypatch):
        self._project(tmp_path, self._data_block())
        monkeypatch.chdir(tmp_path)
        # check_databricks_auth() runs even when online=False, and a dev
        # machine with real Databricks auth would take the live path — force
        # auth_ok=False so the check takes the deterministic SKIP branch.
        monkeypatch.setattr(
            doctor,
            "check_databricks_auth",
            lambda: Check("Databricks auth", Status.FAIL, "no auth in test"),
        )
        groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        # auth_ok=False → SKIP, but the check must be present
        abac = next((c for c in project if c.name == "ABAC compute floor"), None)
        assert abac is not None and abac.status is Status.SKIP

    def test_run_checks_excludes_abac_when_undeclared(self, tmp_path: Path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "x"\n')
        monkeypatch.chdir(tmp_path)
        groups = run_checks(tmp_path, online=False)
        project = dict(groups)["Project"]
        assert all(c.name != "ABAC compute floor" for c in project)


def test_apps_m2m_federation_warns_without_secret(monkeypatch):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "abc")
    monkeypatch.delenv("DATABRICKS_CLIENT_SECRET", raising=False)
    check = doctor.check_apps_m2m_federation()
    assert check is not None
    assert check.status is Status.WARN
    assert "federation" in check.detail.lower()
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "present")
    assert doctor.check_apps_m2m_federation() is None


def test_app_service_principal_prints_application_id():
    from types import SimpleNamespace

    ws = MagicMock()
    ws.apps.get.return_value = SimpleNamespace(service_principal_client_id="sp-app-123")
    check = doctor.check_apps_service_principal("my-app", ws)
    assert check.status is Status.OK
    assert "sp-app-123" in check.detail
    assert "secret" not in check.detail.lower()


def test_app_acl_warns_when_only_can_manage():
    from types import SimpleNamespace

    entry = SimpleNamespace(all_permissions=[SimpleNamespace(permission_level="CAN_MANAGE")])
    ws = MagicMock()
    ws.apps.get_permissions.return_value = SimpleNamespace(access_control_list=[entry])
    check = doctor.check_app_acl("my-app", ws)
    assert check.status is Status.WARN
    assert "CAN_USE" in check.detail


def test_workspace_scope_allowlist_fails_on_blocked_scope():
    from types import SimpleNamespace

    from apx_agent._apps_authorization import AuthorizationPlan

    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=["genie"]),
        allowed_apps_user_api_scopes=None,
    )
    plan = AuthorizationPlan(
        operations=(), user_resources=(), service_resources=(),
        user_api_scopes=("sql",), app_dependencies=(),
    )
    check = doctor.check_workspace_scope_allowlist(plan, ws)
    assert check.status is Status.FAIL
    assert "sql" in check.detail


def test_doctor_isolated_checks_share_one_agent_import(tmp_path, monkeypatch):
    # The isolated checks share one import per run; agent.toml adds one deploy-shaped load.
    marker = tmp_path / "imports.log"
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\n\n[tool.apx.deploy]\nname = "p"\n')
    (tmp_path / "agent.py").write_text(
        f"open({str(marker)!r}, 'a').write('x')\n"
        "from apx_agent import LlmAgent\n"
        "agent = LlmAgent(name='p', tools=[], sub_agents=['https://peer.example.com'], memory={'type': 'inmemory'})\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "probe_sub_agents", lambda urls: [])
    doctor.run_checks(tmp_path, online=False)
    assert marker.read_text() == "xx", f"agent.py imported {len(marker.read_text())} times"


def test_declared_tools_agent_table_hint_is_migrate_config_not_tools(tmp_path):
    # The rejection message carries its own next step; a [[tool.apx.tools]] hint misdirects.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\n\n[tool.apx.agent]\nname = "p"\n')
    (tmp_path / "agent.py").write_text("agent = None\n")
    [check] = doctor.check_declared_tools(tmp_path, auth_ok=True, online=True)
    assert check.status is doctor.Status.FAIL
    assert "migrate-config" in check.detail
    assert check.fix is None  # the rejection message names its own next step


# --- UC trace table grants (apx writes traces as the app SP) ---------------

_TRACE_TABLES = ("otel_spans", "otel_logs", "otel_metrics", "otel_annotations")


def _trace_ws(*, destination="main.obs.apx_demo", sp_id="sp-123", held=None, missing=()):
    """Fake workspace. ``held`` maps (table, sp) to privilege names; ``missing`` lists absent tables."""
    from types import SimpleNamespace

    held = held or {}
    tags = [] if destination is None else [
        SimpleNamespace(key="mlflow.experiment.databricksTraceDestinationPath", value=destination),
    ]
    ws = MagicMock()
    ws.experiments.get_experiment.return_value = SimpleNamespace(experiment=SimpleNamespace(tags=tags))
    ws.apps.get.return_value = SimpleNamespace(service_principal_client_id=sp_id)
    ws.tables.exists.side_effect = lambda full_name: SimpleNamespace(
        table_exists=not any(full_name.endswith(m) for m in missing)
    )

    def get_effective(securable_type, full_name, *, principal):
        privs = held.get((full_name, principal), set())
        return SimpleNamespace(privilege_assignments=[SimpleNamespace(
            principal=principal,
            privileges=[SimpleNamespace(privilege=SimpleNamespace(value=p)) for p in privs],
        )])

    ws.grants.get_effective.side_effect = get_effective
    return ws


def _all_granted(sp="sp-123", prefix="main.obs.apx_demo"):
    return {(f"{prefix}_{s}", sp): {"SELECT", "MODIFY"} for s in _TRACE_TABLES}


def test_trace_grants_ok_when_every_table_has_select_and_modify():
    ws = _trace_ws(held=_all_granted())
    check = doctor._trace_table_grant_check("my-app", "exp-1", ws)
    assert check.status is Status.OK
    ws.grants.get_effective.assert_any_call("TABLE", "main.obs.apx_demo_otel_spans", principal="sp-123")


def test_trace_grants_fail_when_modify_missing_and_name_the_fix():
    held = _all_granted()
    held[("main.obs.apx_demo_otel_spans", "sp-123")] = {"SELECT"}
    check = doctor._trace_table_grant_check("my-app", "exp-1", _trace_ws(held=held))
    assert check.status is Status.FAIL
    assert "apx_demo_otel_spans" in check.detail
    assert "MODIFY" in check.detail
    assert "MLFLOW_TRACING_SQL_WAREHOUSE_ID" in check.fix
    assert "GRANT SELECT, MODIFY ON TABLE `main`.`obs`.`apx_demo_otel_spans` TO `sp-123`" in check.fix


def test_trace_grants_all_privileges_alone_is_insufficient():
    held = {(f"main.obs.apx_demo_{s}", "sp-123"): {"ALL_PRIVILEGES"} for s in _TRACE_TABLES}
    check = doctor._trace_table_grant_check("my-app", "exp-1", _trace_ws(held=held))
    assert check.status is Status.FAIL
    assert "SELECT" in check.detail and "MODIFY" in check.detail


def test_trace_grants_warn_when_a_table_does_not_exist_yet():
    check = doctor._trace_table_grant_check(
        "my-app", "exp-1", _trace_ws(held=_all_granted(), missing=("otel_logs",)),
    )
    assert check.status is Status.WARN
    assert "apx_demo_otel_logs" in check.detail
    assert "first trace" in check.fix


def test_trace_grants_skip_without_uc_destination():
    check = doctor._trace_table_grant_check("my-app", "exp-1", _trace_ws(destination=None))
    assert check.status is Status.SKIP
    assert "not bound to a Unity Catalog trace location" in check.detail


def test_trace_grants_schema_only_destination_uses_mlflow_default_prefix():
    # A two-part destination is MLflow's schema-level location: tables use the
    # default ``mlflow_experiment_trace`` prefix, and there's no annotations table.
    fqn = "main.obs.mlflow_experiment_trace"
    held = {(f"{fqn}_{s}", "sp-123"): {"SELECT", "MODIFY"} for s in ("otel_spans", "otel_logs", "otel_metrics")}
    ws = _trace_ws(destination="main.obs", held=held)
    check = doctor._trace_table_grant_check("my-app", "exp-1", ws)
    assert check.status is Status.OK, check.detail
    assert "all 3 trace tables" in check.detail


def test_trace_grants_unreadable_app_is_not_reported_as_undeployed():
    from databricks.sdk.errors import PermissionDenied

    ws = _trace_ws()
    ws.apps.get.side_effect = PermissionDenied("no CAN_VIEW")
    with pytest.raises(PermissionDenied):
        doctor._trace_table_grant_check("my-app", "exp-1", ws)


def test_trace_grants_offline_doctor_never_calls_the_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("MLFLOW_EXPERIMENT_ID", "exp-1")
    (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "b"\n')
    ws_factory = MagicMock()
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", ws_factory)
    check = doctor.check_trace_table_grants(tmp_path, auth_ok=True, online=False)
    assert check.status is Status.SKIP
    assert "--online" in check.detail
    ws_factory.assert_not_called()


def test_trace_grants_lookup_error_is_a_warning_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("MLFLOW_EXPERIMENT_ID", "exp-1")
    (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "b"\n')
    ws = _trace_ws()
    ws.experiments.get_experiment.side_effect = RuntimeError("experiment not found")
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: ws)
    check = doctor.check_trace_table_grants(tmp_path, auth_ok=True, online=True)
    assert check.status is Status.WARN
    assert "experiment not found" in check.detail


class TestCheckGatewayTracing:
    """Unity Gateway tracing baseline (#1483): routing + usage readability."""

    def _make_project(self, tmp_path: Path, model: str = "databricks-claude-sonnet-4-6") -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            f"agent = LlmAgent(name='x', model={model!r})\n"
        )

    def test_not_apx_project_returns_none(self, tmp_path: Path):
        assert doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True) is None

    def test_no_model_returns_none(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = 'x'\n")
        (tmp_path / "agent.py").write_text("from apx_agent import LlmAgent\nagent = LlmAgent(name='x')\n")
        assert doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True) is None

    def test_offline_is_warn(self, tmp_path: Path):
        self._make_project(tmp_path)
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=False)
        assert check.status is Status.WARN
        assert "--online" in check.detail
        assert "Unity Gateway" in check.detail

    def test_no_auth_is_warn(self, tmp_path: Path):
        self._make_project(tmp_path)
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=False, online=True)
        assert check.status is Status.WARN

    def test_readable_usage_is_ok(self, tmp_path, monkeypatch):
        self._make_project(tmp_path)
        monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: MagicMock())
        monkeypatch.setattr("apx_agent._sql.run_sql", lambda *a, **k: [{"request_id": "r"}])
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True)
        assert check.status is Status.OK
        assert "system.ai_gateway.usage" in check.detail

    def test_usage_probe_queries_one_row(self, tmp_path, monkeypatch):
        self._make_project(tmp_path)
        monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: MagicMock())
        seen = {}

        def fake_run_sql(ws, sql, **kwargs):
            seen["sql"] = sql
            seen["warm_up"] = kwargs.get("warm_up")
            return []

        monkeypatch.setattr("apx_agent._sql.run_sql", fake_run_sql)
        doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True)
        assert "system.ai_gateway.usage" in seen["sql"]
        assert seen["warm_up"] is False

    def test_denied_usage_is_fail(self, tmp_path, monkeypatch):
        self._make_project(tmp_path)
        monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: MagicMock())

        def denied(*a, **k):
            raise RuntimeError("PERMISSION_DENIED: user lacks SELECT on system.ai_gateway.usage")

        monkeypatch.setattr("apx_agent._sql.run_sql", denied)
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True)
        assert check.status is Status.FAIL
        assert "GRANT SELECT" in check.fix

    def test_unverifiable_usage_is_warn(self, tmp_path, monkeypatch):
        self._make_project(tmp_path)
        monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda: MagicMock())
        monkeypatch.setattr(
            "apx_agent._sql.run_sql", MagicMock(side_effect=RuntimeError("no warehouse"))
        )
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True)
        assert check.status is Status.WARN
        assert "could not verify" in check.detail

    def test_workspace_client_failure_is_warn(self, tmp_path, monkeypatch):
        self._make_project(tmp_path)
        monkeypatch.setattr(
            "apx_agent._defaults._make_workspace_client",
            MagicMock(side_effect=RuntimeError("no profile")),
        )
        check = doctor.check_gateway_tracing(tmp_path, auth_ok=True, online=True)
        assert check.status is Status.WARN
        assert "workspace client unavailable" in check.detail


class TestCheckMlflowTracingConfig:
    """MLflow detail layer (#1483): installed + experiment bound."""

    def _make_project(self, tmp_path: Path, pyproject: str) -> None:
        (tmp_path / "pyproject.toml").write_text(pyproject)
        (tmp_path / "agent.py").write_text(
            "from apx_agent import LlmAgent\n"
            "agent = LlmAgent(name='x', model='databricks-claude-sonnet-4-6')\n"
        )

    def test_not_apx_project_returns_none(self, tmp_path: Path):
        assert doctor.check_mlflow_tracing_config(tmp_path) is None

    def test_mlflow_missing_is_warn(self, tmp_path, monkeypatch):
        self._make_project(tmp_path, "[tool.apx.deploy]\nname = 'x'\n")
        monkeypatch.setattr("apx_agent._mlflow_tracing.is_mlflow_available", lambda: False)
        check = doctor.check_mlflow_tracing_config(tmp_path)
        assert check.status is Status.WARN
        assert "apx-agent[eval]" in check.fix

    def test_configured_experiment_is_ok(self, tmp_path, monkeypatch):
        self._make_project(
            tmp_path,
            "[tool.apx]\nexperiment = '/Shared/research'\n[tool.apx.deploy]\nname = 'x'\n",
        )
        monkeypatch.setattr("apx_agent._mlflow_tracing.is_mlflow_available", lambda: True)
        monkeypatch.delenv("MLFLOW_EXPERIMENT_ID", raising=False)
        check = doctor.check_mlflow_tracing_config(tmp_path)
        assert check.status is Status.OK
        assert "/Shared/research" in check.detail

    def test_no_experiment_is_warn(self, tmp_path, monkeypatch):
        self._make_project(tmp_path, "[tool.apx.deploy]\nname = 'x'\n")
        monkeypatch.setattr("apx_agent._mlflow_tracing.is_mlflow_available", lambda: True)
        monkeypatch.delenv("MLFLOW_EXPERIMENT_ID", raising=False)
        monkeypatch.chdir(tmp_path)  # _local_experiment_id reads cwd/.env
        check = doctor.check_mlflow_tracing_config(tmp_path)
        assert check.status is Status.WARN
        assert "experiment" in check.fix

    def test_experiment_id_env_is_ok(self, tmp_path, monkeypatch):
        self._make_project(tmp_path, "[tool.apx.deploy]\nname = 'x'\n")
        monkeypatch.setattr("apx_agent._mlflow_tracing.is_mlflow_available", lambda: True)
        monkeypatch.setenv("MLFLOW_EXPERIMENT_ID", "123")
        check = doctor.check_mlflow_tracing_config(tmp_path)
        assert check.status is Status.OK
        assert "123" in check.detail


def test_project_config_abstains_and_passes_through(tmp_path, monkeypatch):
    # #1790: the shared load-or-None preamble behind the config-backed checks.
    assert doctor._project_config(tmp_path) is None  # not an apx project

    def boom(cwd):
        raise RuntimeError("boom")

    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    generate_project(AgentConfig(name="native", target="durable_agent_server"), tmp_path)
    monkeypatch.setattr("apx_agent._doctor_durable.effective_config_isolated", boom)
    assert doctor._project_config(tmp_path) is None  # load failure abstains

    monkeypatch.setattr("apx_agent._doctor_durable.effective_config_isolated", lambda cwd: None)
    assert doctor._project_config(tmp_path) is None  # no config abstains

    sentinel = AgentConfig(name="native", target="durable_agent_server")
    monkeypatch.setattr("apx_agent._doctor_durable.effective_config_isolated", lambda cwd: sentinel)
    assert doctor._project_config(tmp_path) is sentinel
