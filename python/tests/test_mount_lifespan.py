"""mount_mcp_endpoints must start and stop under any host lifespan."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apx_agent import LlmAgent, mount_mcp_endpoints
from apx_agent._wiring import _close_mcp_lifecycle, mount_durable_protocol


def _host(kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FastAPI:
    if kind == "fastapi":
        return FastAPI()
    from databricks_agentkit.runtime.app import DurableAgentServer

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = DurableAgentServer()
    app.invoke(lambda value, context: {})
    return app


@pytest.mark.parametrize("kind", ["durable", "fastapi"])
def test_mount_lifecycle_runs_under_any_lifespan(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    events: list[str] = []

    class Lifecycle:
        async def __aenter__(self) -> None:
            events.append("enter")

        async def __aexit__(self, *exc: BaseException | None) -> None:
            events.append("exit")

    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._wiring.setup_agent", AsyncMock(return_value="ctx"))
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", AsyncMock(return_value=Lifecycle()))
    app = _host(kind, monkeypatch, tmp_path)
    mount_mcp_endpoints(app, LlmAgent(name="mounted"))
    with TestClient(app):
        assert events == ["enter"]
    assert events == ["enter", "exit"]


class _Lifecycle:
    """Records __aexit__ calls; optionally raises on exit."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[tuple[BaseException | None, ...]] = []
        self._exc = exc

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: BaseException | None) -> None:
        self.calls.append(exc)
        if self._exc is not None:
            raise self._exc


async def test_close_mcp_lifecycle_without_one_is_a_noop() -> None:
    app = FastAPI()
    await _close_mcp_lifecycle(app, "_apx_mount_state", "mount_mcp_endpoints")
    with pytest.raises(AttributeError):
        app.state._apx_mount_state


async def test_close_mcp_lifecycle_exits_with_none_triple() -> None:
    app = FastAPI()
    lifecycle = _Lifecycle()
    app.state._apx_mount_state = lifecycle
    await _close_mcp_lifecycle(app, "_apx_mount_state", "mount_mcp_endpoints")
    assert lifecycle.calls == [(None, None, None)]


@pytest.mark.parametrize("mount", ["mount_mcp_endpoints", "mount_durable_protocol"])
async def test_close_mcp_lifecycle_swallows_and_warns_with_mount_prefix(
    mount: str, caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    lifecycle = _Lifecycle(RuntimeError("boom"))
    app.state._apx_mount_state = lifecycle
    with caplog.at_level(logging.WARNING, logger="apx_agent._wiring"):
        await _close_mcp_lifecycle(app, "_apx_mount_state", mount)
    assert lifecycle.calls == [(None, None, None)]
    assert [r.getMessage() for r in caplog.records] == [
        f"{mount}: clean shutdown failed: boom",
    ]


@pytest.mark.parametrize(
    ("mount_fn", "state_key"),
    [
        (mount_mcp_endpoints, "_apx_mount_state"),
        (mount_durable_protocol, "_apx_durable_protocol_state"),
    ],
)
def test_mount_shutdown_closes_its_own_state_key(
    monkeypatch: pytest.MonkeyPatch,
    mount_fn: Callable[..., None],
    state_key: str,
) -> None:
    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._wiring.setup_agent", AsyncMock(return_value="ctx"))
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", AsyncMock(return_value=_Lifecycle()))
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with TestClient(app):
        lifecycle = getattr(app.state, state_key)
        assert lifecycle is not None
        assert lifecycle.calls == []
    assert lifecycle.calls == [(None, None, None)]
