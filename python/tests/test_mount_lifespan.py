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


_MOUNTS = [
    (mount_mcp_endpoints, "_apx_mount_state"),
    (mount_durable_protocol, "_apx_durable_protocol_state"),
]


class _EnterRaises:
    """Lifecycle whose __aenter__ raises, mirroring a failed startup."""

    async def __aenter__(self) -> None:
        raise RuntimeError("boom")

    async def __aexit__(self, *exc: BaseException | None) -> None:
        return None


@pytest.mark.parametrize(("mount_fn", "state_key"), _MOUNTS)
def test_mount_startup_success_pins_ready_log(
    mount_fn: Callable[..., None],
    state_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mount = "mount_mcp_endpoints" if mount_fn is mount_mcp_endpoints else "mount_durable_protocol"
    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._wiring.setup_agent", AsyncMock(return_value="ctx"))
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", AsyncMock(return_value=_Lifecycle()))
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with caplog.at_level(logging.INFO, logger="apx_agent._wiring"), TestClient(app):
        assert isinstance(getattr(app.state, state_key), _Lifecycle)
        with pytest.raises(AttributeError):
            app.state.mcp_mount_error
    wiring_msgs = [r.getMessage() for r in caplog.records if r.name == "apx_agent._wiring"]
    assert wiring_msgs == [f"{mount}: /mcp ready (HTTP + SSE)"]


@pytest.mark.parametrize(("mount_fn", "state_key"), _MOUNTS)
def test_mount_startup_without_agent_config_returns_before_mcp_setup(
    mount_fn: Callable[..., None],
    state_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mount = "mount_mcp_endpoints" if mount_fn is mount_mcp_endpoints else "mount_durable_protocol"
    monkeypatch.setenv("APX_DEV_UI", "0")
    setup_agent = AsyncMock(return_value=None)
    monkeypatch.setattr("apx_agent._wiring.setup_agent", setup_agent)
    setup_mcp = AsyncMock()
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", setup_mcp)
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with caplog.at_level(logging.INFO, logger="apx_agent._wiring"), TestClient(app):
        with pytest.raises(AttributeError):
            getattr(app.state, state_key)
        with pytest.raises(AttributeError):
            app.state.mcp_mount_error
    setup_mcp.assert_not_called()
    wiring_msgs = [r.getMessage() for r in caplog.records if r.name == "apx_agent._wiring"]
    assert wiring_msgs == [f"{mount}: no agent config — /mcp will 503"]


@pytest.mark.parametrize(("mount_fn", "state_key"), _MOUNTS)
def test_mount_startup_mcp_setup_failure_records_mount_error(
    mount_fn: Callable[..., None],
    state_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mount = "mount_mcp_endpoints" if mount_fn is mount_mcp_endpoints else "mount_durable_protocol"
    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._wiring.setup_agent", AsyncMock(return_value="ctx"))
    monkeypatch.setattr(
        "apx_agent._wiring._setup_mcp", AsyncMock(side_effect=RuntimeError("boom"))
    )
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with caplog.at_level(logging.WARNING, logger="apx_agent._wiring"), TestClient(app):
        with pytest.raises(AttributeError):
            getattr(app.state, state_key)
        assert app.state.mcp_mount_error == "boom"
    wiring_msgs = [r.getMessage() for r in caplog.records if r.name == "apx_agent._wiring"]
    assert wiring_msgs == [f"{mount}: MCP setup failed (boom) — /mcp will 503"]


@pytest.mark.parametrize(("mount_fn", "state_key"), _MOUNTS)
def test_mount_startup_lifecycle_enter_failure_clears_state_key(
    mount_fn: Callable[..., None],
    state_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mount = "mount_mcp_endpoints" if mount_fn is mount_mcp_endpoints else "mount_durable_protocol"
    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._wiring.setup_agent", AsyncMock(return_value="ctx"))
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", AsyncMock(return_value=_EnterRaises()))
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with caplog.at_level(logging.WARNING, logger="apx_agent._wiring"), TestClient(app):
        assert getattr(app.state, state_key) is None
        assert app.state.mcp_mount_error == "boom"
    wiring_msgs = [r.getMessage() for r in caplog.records if r.name == "apx_agent._wiring"]
    assert wiring_msgs == [f"{mount}: failed to enter MCP lifecycle: boom"]


@pytest.mark.parametrize(("mount_fn", "state_key"), _MOUNTS)
def test_mount_startup_preamble_scope(
    mount_fn: Callable[..., None],
    state_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    def _record(name: str) -> Callable[[], None]:
        return lambda: order.append(name)

    monkeypatch.setenv("APX_DEV_UI", "0")
    monkeypatch.setattr("apx_agent._mlflow_tracing.autolog_if_env", _record("autolog"))
    monkeypatch.setattr("apx_agent._trace_store.install_capture_processor_at_startup", _record("capture"))
    monkeypatch.setattr(
        "apx_agent._wiring.setup_agent", AsyncMock(side_effect=lambda *a, **k: order.append("setup") or "ctx")
    )
    monkeypatch.setattr("apx_agent._wiring._setup_mcp", AsyncMock(return_value=_Lifecycle()))
    app = FastAPI()
    mount_fn(app, LlmAgent(name="mounted"))
    with TestClient(app):
        assert isinstance(getattr(app.state, state_key), _Lifecycle)
    expected = ["autolog", "capture", "setup"] if mount_fn is mount_mcp_endpoints else ["setup"]
    assert order == expected
