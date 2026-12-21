"""Shared fixtures for apx-agent tests."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import MagicMock

import pytest
from fastapi import Depends
from pydantic import BaseModel

from apx_agent import LlmAgent, AgentConfig, AgentContext

# Same-package sibling (tests/ is a package); see _ci_teardown_watchdog.py.
from ._ci_teardown_watchdog import arm_progress_watchdog


os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")
# Unset, MLflow defaults to sqlite:///<cwd>/mlflow.db, re-resolved on every
# call. Tests that chdir into tmp_path then race any concurrent MLflow call on
# that fresh DB's alembic migration (`_alembic_tmp_experiments already
# exists`). A per-process file store has no migration and follows no cwd.
os.environ.setdefault("MLFLOW_TRACKING_URI", Path(tempfile.mkdtemp(prefix="apx-mlflow-")).as_uri())
# create_app autolog leaves leftover threads that kill 3.11 xdist workers.
os.environ.setdefault("APX_AGENT_MLFLOW_AUTOLOG", "0")
# Many tests set DATABRICKS_APP_NAME; never send dbdemos usage events from tests.
os.environ["DBDEMOS_TRACKER_DISABLED"] = "1"

# CI freeze watchdog for the test (3.13) teardown freeze (#1695, bead
# apx-es1g). Every test report re-arms a quiet-time watchdog (see
# _ci_teardown_watchdog.py): pytest-timeout bounds any single test at ~90s, so
# a >120s gap with no report — a frozen test, session teardown, or the xdist
# shutdown handshake — dumps every thread's stack and SIGKILLs the whole
# process group, failing the job in ~2 minutes with the stack instead of
# sitting until the 20-minute job timeout. Armed in the controller only: a
# worker that merely finished its share early must not fire anything. Local
# runs are unaffected (CI is unset).
if os.environ.get("CI") and not os.environ.get("PYTEST_XDIST_WORKER"):

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(report: pytest.TestReport) -> None:
        arm_progress_watchdog()


# ---------------------------------------------------------------------------
# Fake dependency for simulating Dependencies.Client / UserClient
# ---------------------------------------------------------------------------


class FakeWorkspace:
    """Stub for databricks.sdk.WorkspaceClient."""
    pass


FakeWorkspaceDep = Annotated[FakeWorkspace, Depends(lambda: FakeWorkspace())]


# ---------------------------------------------------------------------------
# Tool fixtures
# ---------------------------------------------------------------------------


def get_weather(city: str, country_code: str = "US") -> str:
    """Get current weather for a city."""
    return f"72°F in {city}, {country_code}"


def query_genie(question: str, space_id: str, ws: FakeWorkspaceDep) -> str:  # type: ignore[valid-type]
    """Answer a question using a Genie Space."""
    return "some answer"


def no_args(ws: FakeWorkspaceDep) -> list[str]:  # type: ignore[valid-type]
    """List things."""
    return []


class StructuredOutput(BaseModel):
    answer: str
    confidence: float = 1.0


def structured_tool(x: int) -> StructuredOutput:
    """Returns structured output."""
    return StructuredOutput(answer=str(x))


async def async_tool(query: str) -> str:
    """An async tool function."""
    return f"result for {query}"


@pytest.fixture
def sample_tools():
    """Return a list of sample tool functions."""
    return [get_weather, query_genie, no_args, structured_tool, async_tool]


@pytest.fixture
def basic_agent():
    """Return an LlmAgent with get_weather and query_genie tools."""
    return LlmAgent(tools=[get_weather, query_genie])


@pytest.fixture
def agent_config():
    """Return a basic AgentConfig."""
    return AgentConfig(
        name="test-agent",
        description="A test agent",
        model="databricks-meta-llama-3-3-70b-instruct",
        instructions="You are a helpful test agent.",
        max_iterations=5,
    )


@pytest.fixture
def agent_context(basic_agent, agent_config):
    """Return an AgentContext wired up with basic_agent and config."""
    from apx_agent._models import A2ASkill, AgentCard

    tools = basic_agent.collect_tools()
    card = AgentCard(
        name=agent_config.name,
        description=agent_config.description,
        skills=[
            A2ASkill(
                id=t.name, name=t.name, description=t.description,
                inputSchema=t.input_schema, outputSchema=t.output_schema,
            )
            for t in tools
        ],
    )
    return AgentContext(config=agent_config, tools=tools, card=card, agent=basic_agent)


@pytest.fixture
def mock_workspace_client():
    """Return a mocked WorkspaceClient."""
    ws = MagicMock()
    ws.config.host = "https://test-workspace.databricks.com"
    ws.config.authenticate.return_value = {"Authorization": "Bearer fake-token"}
    return ws


@pytest.fixture
def dev_ui_app():
    """A FastAPI app mounting the /_apx/* dev UI, for reskin/route tests."""
    from fastapi import FastAPI

    from apx_agent import AgentConfig, AgentContext
    from apx_agent._dev import build_dev_ui_router
    from apx_agent._models import AgentCard

    config = AgentConfig(name="devui-test", model="claude-fake")
    card = AgentCard(name="devui-test", description="", skills=[])
    ctx = AgentContext(config=config, tools=[], card=card, agent=None)  # type: ignore[arg-type]
    a = FastAPI()
    a.state.agent_context = ctx
    # create_app() always populates app.state.workspace_client; the fixture must
    # too, or _ws_prefer_obo's non-Apps fallthrough raises AttributeError on
    # credential-free runners (CI) instead of exercising the route.
    a.state.workspace_client = MagicMock()
    a.include_router(build_dev_ui_router())
    return a


def make_llm_response(content: str = "Hello!", tool_calls: list | None = None) -> dict:
    """Build a fake LLM response payload."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    finish_reason = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish_reason = "tool_calls"
    return {
        "choices": [
            {
                "message": message,
                "finish_reason": finish_reason,
            }
        ]
    }


def make_tool_call(name: str, arguments: dict | None = None, call_id: str = "call_1") -> dict:
    """Build a fake tool_call entry."""
    import json
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {}),
        },
    }


@pytest.fixture(autouse=True)
def _isolate_project_agent_module():
    """A project's agent.py is imported as the top-level module ``agent``; never let one
    test's agent leak into the next (3b-3b: generated agents declare target/model, so a
    stale one now conflicts with the next project's TOML)."""
    sys.modules.pop("agent", None)
    yield
    sys.modules.pop("agent", None)


@pytest.fixture(autouse=True)
def _no_live_agent_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deploy tests never reach a real registry; dedicated tests call the real helpers."""
    from apx_agent import cli
    from apx_agent._registry import RegistryTables

    monkeypatch.setattr(cli, "_resolve_deploy_registry",
                        lambda profile, cfg: RegistryTables("c.apx.agent_registry", "c.apx.agent_tools"))
    monkeypatch.setattr(cli, "_deploy_registry_step", lambda **k: None)


@pytest.fixture(autouse=True)
def _no_mlflow_experiment_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1190: ``mlflow.set_experiment`` (and apx's dev tracing handler) write
    ``MLFLOW_EXPERIMENT_ID`` into ``os.environ``. Every test starts without it, and
    monkeypatch puts back the pre-test value afterwards, so a leaked id never changes
    a later test on the same xdist worker, even one leaked at import or by a
    module-scoped fixture."""
    monkeypatch.delenv("MLFLOW_EXPERIMENT_ID", raising=False)


@pytest.fixture(autouse=True)
def _no_leaked_genie_session(monkeypatch: pytest.MonkeyPatch):
    """#1254: a sync test that binds a trace session (``set_trace_session`` / an AGENT
    span) leaves it in the context, and the Genie tools then continue a conversation
    from an earlier test's mock. Every test starts with no session and empty Genie
    conversation registries."""
    from apx_agent import genie
    from apx_agent._mlflow_tracing import _ACTIVE_SESSION

    monkeypatch.setattr(genie, "_CONVERSATIONS", genie.GenieConversations())
    monkeypatch.setattr(genie, "_AGENT_CONVERSATIONS", genie.GenieConversations())
    token = _ACTIVE_SESSION.set("")
    yield
    _ACTIVE_SESSION.reset(token)
