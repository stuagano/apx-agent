"""The five dev-UI mutation routes share one agent.py edit pipeline (#1747).

Pins the shared ``_edit_agent_source`` helper THROUGH the routes: a successful
edit writes and uploads, a missing file keeps each route's own response, a
broken edit is never written, an unchanged source is not re-uploaded on the
setup routes while the tools routes always write, and the compile runs even
when nothing changed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import apx_agent._dev as _dev
from apx_agent import AgentConfig, AgentContext
from apx_agent._dev import build_dev_ui_router
from apx_agent._models import AgentCard

_AGENT_PY = (
    'from apx_agent import Agent, tool\n'
    '@tool\n'
    'def echo(message: str) -> str:\n'
    '    """Echo."""\n'
    '    return message\n'
    '@tool\n'
    'def lookup(id: str) -> str:\n'
    '    """Lookup."""\n'
    '    return id\n'
    'agent = Agent(name="hw", instructions="You are helpful.", tools=[echo])\n'
)


def _app() -> FastAPI:
    app = FastAPI()
    config = AgentConfig(name="pipeline-test", model="claude-fake")
    app.state.agent_context = AgentContext(
        config=config, tools=[], card=AgentCard(name="t", description="", skills=[]),
        agent=None,  # type: ignore[arg-type]
    )
    app.state.workspace_client = None
    app.include_router(build_dev_ui_router())
    return app


@pytest.fixture
def agent_py(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "agent.py"
    path.write_text(_AGENT_PY)
    monkeypatch.setattr(_dev, "_find_agent_router_path", lambda: path)
    return path


@pytest.fixture
def upload(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(_dev, "_ws_upload_agent_file", mock)
    return mock


@pytest.fixture
def client(agent_py: Path, upload: AsyncMock) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t")


# ── Successful edit: written and uploaded through the shared helper ──────────


@pytest.mark.asyncio
async def test_setup_agents_edit_writes_and_uploads(client: AsyncClient, agent_py: Path, upload: AsyncMock):
    r = await client.post("/_apx/setup/agents", json={"nodes": [
        {"name": "agent", "tools": ["echo", "lookup"], "instructions": "Be a billing expert."},
    ]})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["applied"] == ["agent"]
    assert data["restart_required"] is True
    assert "Be a billing expert." in agent_py.read_text()
    assert upload.await_count == 1
    # Upload went through the shared pipeline with the transformed source.
    assert upload.await_args.args[1] is agent_py
    assert upload.await_args.args[2] == agent_py.read_text()


@pytest.mark.asyncio
async def test_delete_tool_success_writes_and_uploads(client: AsyncClient, agent_py: Path, upload: AsyncMock):
    r = await client.delete("/_apx/tools/echo")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert "def echo" not in agent_py.read_text()
    assert upload.await_count == 1


# ── Missing file: each route's own status and body ───────────────────────────


@pytest.mark.asyncio
async def test_missing_file_keeps_each_route_response(
    monkeypatch: pytest.MonkeyPatch, upload: AsyncMock,
):
    monkeypatch.setattr(_dev, "_find_agent_router_path", lambda: None)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as ac:
        cases = [
            ("POST", "/_apx/setup/agents", {"nodes": []}, 404, {"ok": False, "error": "agent.py not found"}),
            ("POST", "/_apx/setup/agent-pattern", {"pattern": "LoopAgent"}, 404, {"ok": False, "error": "agent.py not found"}),
            (
                "POST", "/_apx/setup/compose",
                {"pattern": "SequentialAgent", "nodes": [
                    {"name": "a", "tools": [], "instructions": "x"},
                    {"name": "b", "tools": [], "instructions": "y"},
                ]},
                404, {"ok": False, "error": "agent.py not found"},
            ),
            # The tools routes check only `not path` and keep the default status.
            (
                "POST", "/_apx/tools/new",
                {"name": "t", "description": "d", "params": [], "returns": "str"},
                200, {"ok": False, "error": "agent.py not found"},
            ),
            ("DELETE", "/_apx/tools/nope", None, 200, {"ok": False, "error": "agent_router.py not found"}),
        ]
        for method, url, payload, status, body in cases:
            if method == "POST":
                r = await ac.post(url, json=payload)
            else:
                r = await ac.delete(url)
            assert r.status_code == status, url
            assert r.json() == body, url
    assert upload.await_count == 0


# ── Broken edits: compile raises before anything is written ─────────────────


@pytest.mark.asyncio
async def test_setup_agents_syntax_error_is_not_written(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    import apx_agent._ui_edit as ui_edit

    # The transform returns broken source without raising, so the shared
    # compile check is what rejects it.
    monkeypatch.setattr(ui_edit, "_set_agent_tools", lambda source, tools, target="agent": source)
    monkeypatch.setattr(
        ui_edit, "_set_agent_instructions", lambda source, instr, target="agent": "def broken(:",
    )
    r = await client.post("/_apx/setup/agents", json={"nodes": [
        {"name": "agent", "tools": ["echo"], "instructions": "x"},
    ]})
    assert r.status_code == 400
    assert "Generated code has syntax error" in r.json()["error"]
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_setup_agents_transform_error_aborts_mid_loop(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    import apx_agent._ui_edit as ui_edit

    def boom(source: str, tools: list[str], target: str = "agent") -> str:
        raise ValueError("boom")

    monkeypatch.setattr(ui_edit, "_set_agent_tools", boom)
    r = await client.post("/_apx/setup/agents", json={"nodes": [
        {"name": "agent", "tools": ["echo"], "instructions": "x"},
    ]})
    assert r.status_code == 400
    assert r.json() == {"ok": False, "error": "Could not update `agent`: boom"}
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_agent_pattern_transform_error_keeps_reply(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    import apx_agent._ui_edit as ui_edit

    monkeypatch.setattr(ui_edit, "_set_agent_wrapper", lambda *a, **k: "def broken(:")
    r = await client.post("/_apx/setup/agent-pattern", json={"pattern": "LoopAgent"})
    assert r.status_code == 400
    assert "Could not switch pattern" in r.json()["error"]
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_compose_transform_error_keeps_reply(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    import apx_agent._ui_edit as ui_edit

    monkeypatch.setattr(ui_edit, "_compose_agents", lambda *a, **k: "def broken(:")
    r = await client.post("/_apx/setup/compose", json={"pattern": "SequentialAgent", "nodes": [
        {"name": "a", "tools": [], "instructions": "x"},
        {"name": "b", "tools": [], "instructions": "y"},
    ]})
    assert r.status_code == 400
    assert "invalid syntax" in r.json()["error"]
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_new_tool_syntax_error_is_not_written(
    client: AsyncClient, agent_py: Path, upload: AsyncMock,
):
    r = await client.post("/_apx/tools/new", json={
        "name": "bad_tool", "description": "Bad.", "params": [], "returns": "str",
        "body": "    if True print(1)",
    })
    assert r.status_code == 200
    assert "Syntax error at line" in r.json()["error"]
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_delete_tool_syntax_error_is_not_written(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(_dev, "_remove_tool", lambda source, fn_name: "def broken(:")
    r = await client.delete("/_apx/tools/echo")
    assert r.status_code == 200
    assert "Syntax error after removal at line" in r.json()["error"]
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0


# ── No-change path and the always-write tools behavior ───────────────────────


@pytest.mark.asyncio
async def test_setup_no_change_skips_write_and_upload(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    import apx_agent._ui_edit as ui_edit

    # Identity transforms: the loop runs but produces the same source text.
    monkeypatch.setattr(ui_edit, "_set_agent_tools", lambda source, tools, target="agent": source)
    monkeypatch.setattr(ui_edit, "_set_agent_instructions", lambda source, instr, target="agent": source)
    before = agent_py.read_text()
    r = await client.post("/_apx/setup/agents", json={"nodes": [
        {"name": "agent", "tools": ["echo"], "instructions": "You are helpful."},
    ]})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["restart_required"] is False
    assert agent_py.read_text() == before
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_pattern_leaf_to_leaf_noop_skips_write_and_upload(
    client: AsyncClient, agent_py: Path, upload: AsyncMock,
):
    r = await client.post("/_apx/setup/agent-pattern", json={"pattern": "Agent"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "type": "Agent", "changed": False}
    assert upload.await_count == 0


@pytest.mark.asyncio
async def test_delete_tool_always_writes_even_when_unchanged(
    client: AsyncClient, agent_py: Path, upload: AsyncMock, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(_dev, "_remove_tool", lambda source, fn_name: source)
    r = await client.delete("/_apx/tools/echo")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert upload.await_count == 1


# ── The compile runs even when nothing changed ───────────────────────────────


@pytest.mark.asyncio
async def test_compile_runs_on_no_change_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upload: AsyncMock,
):
    broken = tmp_path / "agent.py"
    broken.write_text("def broken(:\n")
    monkeypatch.setattr(_dev, "_find_agent_router_path", lambda: broken)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as ac:
        r = await ac.post("/_apx/setup/agents", json={"nodes": []})
    assert r.status_code == 400
    assert "Generated code has syntax error" in r.json()["error"]
    assert upload.await_count == 0


# ── Tool not found rides the skip channel ────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_unknown_tool_keeps_reply(client: AsyncClient, agent_py: Path, upload: AsyncMock):
    r = await client.delete("/_apx/tools/missing_tool")
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "Tool 'missing_tool' not found"}
    assert agent_py.read_text() == _AGENT_PY
    assert upload.await_count == 0
