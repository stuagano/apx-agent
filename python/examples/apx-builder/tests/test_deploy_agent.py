from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from databricks.sdk.errors import NotFound

from tools.deploy_agent import deploy_agent

_REGISTRY_TABLE = "c.apx.agent_registry"


@pytest.fixture(autouse=True)
def registry_calls(monkeypatch):
    """Fake the registry helpers; return the recorded promote_agent_to_prod calls."""
    calls = []
    monkeypatch.setattr(
        "apx_agent._registry.resolve_registry_tables",
        lambda ws: SimpleNamespace(agents=_REGISTRY_TABLE),
    )
    monkeypatch.setattr(
        "apx_agent.promote_agent_to_prod",
        lambda **kwargs: calls.append(kwargs) or "agent-id",
    )
    return calls


def test_creates_app_when_it_does_not_exist():
    ws = MagicMock()
    ws.apps.get.side_effect = NotFound("not found")

    deploy_agent("mcp-my-agent", "/Users/test/apx-builder/mcp-my-agent", ws)

    ws.apps.create.assert_called_once_with(
        name="mcp-my-agent",
        description="Agent built by apx-builder",
    )


def test_skips_create_when_app_already_exists():
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock()

    deploy_agent("mcp-my-agent", "/Users/test/apx-builder/mcp-my-agent", ws)

    ws.apps.create.assert_not_called()


def test_always_calls_deploy_with_correct_path():
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock()
    workspace_path = "/Users/test@example.com/apx-builder/mcp-my-agent"

    deploy_agent("mcp-my-agent", workspace_path, ws)

    ws.apps.deploy.assert_called_once()
    kwargs = ws.apps.deploy.call_args[1]
    assert kwargs["app_name"] == "mcp-my-agent"
    assert kwargs["source_code_path"] == workspace_path


def test_returns_app_name():
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock()

    result = deploy_agent("mcp-my-agent", "/some/path", ws)

    assert result == "mcp-my-agent"


def test_rejects_unsafe_app_name(registry_calls):
    ws = MagicMock()
    with pytest.raises(ValueError, match="app_name"):
        deploy_agent('evil";rm -rf', "/Users/test/apx-builder/x", ws)
    ws.apps.get.assert_not_called()
    assert registry_calls == []


def test_registers_the_deployed_agent_after_a_successful_deploy(registry_calls):
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock(url="https://app.example.com")

    deploy_agent("mcp-my-agent", "/some/path", ws)

    assert registry_calls == [
        {
            "name": "mcp-my-agent",
            "description": "Agent built by apx-builder",
            "endpoint_url": "https://app.example.com",
            "registry_table": _REGISTRY_TABLE,
            "ws": ws,
        }
    ]


def test_promoted_row_records_none_when_the_app_url_cannot_be_read(registry_calls):
    ws = MagicMock()
    # First get() is the exists check; the post-deploy get() fails.
    ws.apps.get.side_effect = [MagicMock(), RuntimeError("apps API unavailable")]

    result = deploy_agent("mcp-my-agent", "/some/path", ws)

    assert result == "mcp-my-agent"  # the deploy is still reported as succeeded
    assert registry_calls[0]["endpoint_url"] is None


def test_failed_deploy_writes_no_prod_row(registry_calls):
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock()
    ws.apps.deploy.side_effect = RuntimeError("deployment failed")

    with pytest.raises(RuntimeError, match="deployment failed"):
        deploy_agent("mcp-my-agent", "/some/path", ws)

    assert registry_calls == []


def test_registry_failure_is_reported_without_hiding_the_deploy(monkeypatch, registry_calls):
    monkeypatch.setattr(
        "apx_agent.promote_agent_to_prod",
        MagicMock(side_effect=RuntimeError("PERMISSION_DENIED on c.apx.agent_registry")),
    )
    ws = MagicMock()
    ws.apps.get.return_value = MagicMock()

    result = deploy_agent("mcp-my-agent", "/some/path", ws)

    ws.apps.deploy.assert_called_once()
    assert result.startswith("mcp-my-agent")
    assert "warning" in result
    assert "PERMISSION_DENIED" in result
