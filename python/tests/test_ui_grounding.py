"""Field-description curation (#292 phase A): assemble per-column current-vs-
suggested state from an OKF bundle + UC comments, and write accepted
descriptions back into the bundle (read-after-write)."""
from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from apx_agent._dev import _GROUNDING_COLUMNS_CACHE, build_dev_ui_router
from apx_agent._okf import okf_columns, write_okf_bundle
from apx_agent._ui_grounding import (
    apply_column_descriptions,
    build_column_curation,
    ensure_knowledge_in_agent_py,
    generate_column_descriptions,
    generate_okf_pack,
    grounding_columns_payload,
)


def _fake_dbx_openai(monkeypatch, content: str):
    """Install a fake ``databricks_openai`` whose chat completion returns
    ``content`` — so the LLM suggestion path is exercised without a real model."""
    mod = ModuleType("databricks_openai")

    class _Completions:
        async def create(self, **_kw):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    class _Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=_Completions())

    mod.AsyncDatabricksOpenAI = _Client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks_openai", mod)


class _FakeWs:
    """Minimal workspace client whose tables.list returns UC column comments."""

    def __init__(self, comments: dict):
        self._c = comments  # {table: {col: comment}}
        self.tables = SimpleNamespace(list=self._list)

    def _list(self, *, catalog_name: str, schema_name: str):
        return [
            SimpleNamespace(
                name=t, comment="",
                columns=[
                    SimpleNamespace(name=c, comment=cm, type_text="STRING")
                    for c, cm in cols.items()
                ],
            )
            for t, cols in self._c.items()
        ]


def _bundle(tmp_path, *, descriptions=None):
    write_okf_bundle(
        {"catalog": "c", "schema": "s", "tables": {"orders": ["id(INT)", "amount(DOUBLE)"]}},
        tmp_path / "okf", timestamp="z", descriptions=descriptions or {},
    )
    return tmp_path / "okf"


# ── helpers ──────────────────────────────────────────────────────────────────


def test_build_curation_pairs_current_with_uc_suggestions(tmp_path):
    okf = _bundle(tmp_path, descriptions={"orders": {"id": "the order id"}})
    ws = _FakeWs({"orders": {"id": "the order id", "amount": "order total in USD"}})
    state = build_column_curation(okf, ws)

    assert state["catalog"] == "c" and state["schema"] == "s"
    cols = {c["column"]: c for c in state["tables"][0]["columns"]}
    # id: UC comment equals the current description → nothing to suggest.
    assert cols["id"]["current"] == "the order id" and cols["id"]["suggested"] == ""
    # amount: no current description, UC has one → offered as a suggestion.
    assert cols["amount"]["current"] == "" and cols["amount"]["suggested"] == "order total in USD"
    assert cols["amount"]["type"]  # type carried through


def test_build_curation_without_ws_has_no_suggestions(tmp_path):
    okf = _bundle(tmp_path, descriptions={"orders": {"id": "the order id"}})
    state = build_column_curation(okf, None)
    cols = {c["column"]: c for c in state["tables"][0]["columns"]}
    assert all(c["suggested"] == "" for c in cols.values())
    assert cols["id"]["current"] == "the order id"


def test_apply_writes_accepted_descriptions_into_bundle(tmp_path):
    okf = _bundle(tmp_path)
    n = apply_column_descriptions(okf, {"orders": {"amount": "order total"}})
    assert n == 1
    amount = next(c for c in okf_columns(okf)["orders"] if c["name"] == "amount")
    assert amount["description"] == "order total"  # read-after-write


# ── HTTP routes ──────────────────────────────────────────────────────────────


def _app(monkeypatch, okf_root, ws):
    _GROUNDING_COLUMNS_CACHE._value = None  # reset between tests
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_okf_root", lambda start=None: okf_root)
    app = FastAPI()
    app.state.workspace_client = ws
    app.state.agent_context = None
    app.include_router(build_dev_ui_router())
    return app


@pytest.mark.asyncio
async def test_routes_round_trip_a_description(tmp_path, monkeypatch):
    okf = _bundle(tmp_path)
    ws = _FakeWs({"orders": {"amount": "order total in USD"}})
    app = _app(monkeypatch, okf, ws)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        got = (await ac.get("/_apx/grounding/columns")).json()
        amount = next(c for c in got["tables"][0]["columns"] if c["column"] == "amount")
        assert amount["suggested"] == "order total in USD"

        save = await ac.post(
            "/_apx/grounding/columns",
            json={"accepted": {"orders": {"amount": "order total in USD"}}},
        )
        assert save.status_code == 200 and save.json() == {"ok": True, "modified": 1}

        # Read-after-write through the route: now it's the current description.
        again = (await ac.get("/_apx/grounding/columns")).json()
        amount2 = next(c for c in again["tables"][0]["columns"] if c["column"] == "amount")
        assert amount2["current"] == "order total in USD" and amount2["suggested"] == ""


@pytest.mark.asyncio
async def test_no_bundle_get_is_empty_and_post_is_404(tmp_path, monkeypatch):
    app = _app(monkeypatch, None, None)
    monkeypatch.setattr(
        "apx_agent._ui_grounding.resolve_data_source_for_grounding",
        lambda ctx=None, start=None: None,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        got = await ac.get("/_apx/grounding/columns")
        assert got.status_code == 200
        body = got.json()
        assert body["tables"] == [] and body["can_generate"] is False
        post = await ac.post("/_apx/grounding/columns", json={"accepted": {}})
        assert post.status_code == 404


@pytest.mark.asyncio
async def test_no_bundle_get_offers_generate_cta(tmp_path, monkeypatch):
    app = _app(monkeypatch, None, None)
    monkeypatch.setattr(
        "apx_agent._ui_grounding.resolve_data_source_for_grounding",
        lambda ctx=None, start=None: ("samples", "nyctaxi"),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        got = (await ac.get("/_apx/grounding/columns")).json()
    assert got["tables"] == []
    assert got["can_generate"] is True
    assert got["generate_from"] == "samples.nyctaxi"
    assert got["catalog"] == "samples" and got["schema"] == "nyctaxi"


@pytest.mark.asyncio
async def test_grounding_routes_published_to_openapi(tmp_path, monkeypatch):
    app = _app(monkeypatch, _bundle(tmp_path), None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        paths = (await ac.get("/openapi.json")).json()["paths"]
    assert "get" in paths["/_apx/grounding/columns"]
    assert "post" in paths["/_apx/grounding/columns"]
    assert "post" in paths["/_apx/grounding/generate"]


# ── Generate pack ─────────────────────────────────────────────────────────────


def test_generate_okf_pack_writes_bundle_and_wires_knowledge(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.1.0"\n\n[tool.apx.deploy]\nname = "t"\n'
    )
    (tmp_path / "agent.py").write_text(
        'from apx_agent import DataAgent\n\nagent = DataAgent("samples", "nyctaxi", name="t")\n'
    )
    pyproject_before = (tmp_path / "pyproject.toml").read_bytes()
    ws = _FakeWs({"trips": {"trip_id": "unique id", "fare": "fare amount"}})
    result = generate_okf_pack(ws, "samples", "nyctaxi", project_root=tmp_path)
    assert result["ok"] is True and result["table_count"] == 1
    assert (tmp_path / ".apx" / "okf" / "tables" / "trips.md").is_file()
    assert (tmp_path / ".apx" / "schema.json").is_file()
    assert (tmp_path / "pyproject.toml").read_bytes() == pyproject_before  # 3b-2: agent.py only
    assert 'knowledge="./.apx/okf"' in (tmp_path / "agent.py").read_text()
    cols = {c["name"]: c["description"] for c in okf_columns(tmp_path / ".apx" / "okf")["trips"]}
    assert cols["trip_id"] == "unique id"


def test_generate_okf_pack_refuses_existing_without_force(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.1.0"\n\n[tool.apx.deploy]\nname = "t"\n'
    )
    ws = _FakeWs({"trips": {"id": ""}})
    generate_okf_pack(ws, "samples", "nyctaxi", project_root=tmp_path)
    with pytest.raises(ValueError, match="already exists"):
        generate_okf_pack(ws, "samples", "nyctaxi", project_root=tmp_path)


def test_grounding_columns_payload_empty_with_source():
    payload = grounding_columns_payload(None, None, None)
    assert payload["can_generate"] is False and payload["tables"] == []


@pytest.mark.asyncio
async def test_generate_route_creates_pack(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.1.0"\n\n[tool.apx.deploy]\nname = "t"\n'
    )
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_okf_root", lambda start=None: None)
    monkeypatch.setattr(
        "apx_agent._ui_grounding.resolve_project_root", lambda start=None: tmp_path
    )
    monkeypatch.setattr(
        "apx_agent._ui_grounding.resolve_data_source_for_grounding",
        lambda ctx=None, start=None: ("samples", "nyctaxi"),
    )
    ws = _FakeWs({"trips": {"id": "row id"}})
    app = FastAPI()
    app.state.workspace_client = ws
    app.state.agent_context = None
    app.include_router(build_dev_ui_router())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.post("/_apx/grounding/generate", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["table_count"] == 1
    assert (tmp_path / ".apx" / "okf").is_dir()


# ── Phase B: the curation panel ──────────────────────────────────────────────


def test_render_grounding_ui_ships_the_panel():
    from apx_agent._ui_grounding import render_grounding_ui

    html = render_grounding_ui()
    assert "<!DOCTYPE html>" in html
    # fetches the curation state and posts changes back to the same route
    assert "/_apx/grounding/columns" in html
    assert "/_apx/grounding/generate" in html
    assert "async function load()" in html and "async function save()" in html
    assert "Generate pack" in html
    assert "class=\"accept\"" in html  # per-field accept control
    assert "!d.ok" in html             # surfaces save failures (policy #4)
    assert 'href="/_apx/grounding"' in html  # canonical nav, active tab


@pytest.mark.asyncio
async def test_grounding_page_route_serves_html(tmp_path, monkeypatch):
    app = _app(monkeypatch, None, None)  # the page is static; renders without a bundle
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.get("/_apx/grounding")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Grounding" in r.text


# ── Phase C: LLM-generated suggestions ───────────────────────────────────────


@pytest.mark.asyncio
async def test_generate_descriptions_parses_and_filters_to_known_columns(monkeypatch):
    _fake_dbx_openai(monkeypatch, '{"id": "the order id", "amount": "total in USD", "ghost": "x"}')
    rows = [{"name": "id", "type": "INT"}, {"name": "amount", "type": "DOUBLE"}]
    out = await generate_column_descriptions("fake-model", "orders", rows)
    assert out == {"id": "the order id", "amount": "total in USD"}  # 'ghost' dropped


@pytest.mark.asyncio
async def test_generate_strips_code_fence(monkeypatch):
    _fake_dbx_openai(monkeypatch, '```json\n{"id": "the id"}\n```')
    out = await generate_column_descriptions("fake-model", "orders", [{"name": "id", "type": "INT"}])
    assert out == {"id": "the id"}


@pytest.mark.asyncio
async def test_generate_returns_empty_on_bad_json(monkeypatch):
    _fake_dbx_openai(monkeypatch, "not json at all")
    out = await generate_column_descriptions("fake-model", "orders", [{"name": "id", "type": "INT"}])
    assert out == {}


def _app_with_model(monkeypatch, okf_root, model):
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_okf_root", lambda start=None: okf_root)
    app = FastAPI()
    app.state.agent_context = (
        SimpleNamespace(config=SimpleNamespace(model=model)) if model is not None else None
    )
    app.state.workspace_client = None
    app.include_router(build_dev_ui_router())
    return app


@pytest.mark.asyncio
async def test_suggest_route_returns_ai_suggestions(tmp_path, monkeypatch):
    _fake_dbx_openai(monkeypatch, '{"id": "the order id", "amount": "total in USD"}')
    app = _app_with_model(monkeypatch, _bundle(tmp_path), "fake-model")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.post("/_apx/grounding/suggest", json={"table": "orders"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["suggestions"]["amount"] == "total in USD"


@pytest.mark.asyncio
async def test_suggest_route_no_model_is_400(tmp_path, monkeypatch):
    app = _app_with_model(monkeypatch, _bundle(tmp_path), None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.post("/_apx/grounding/suggest", json={"table": "orders"})
    assert r.status_code == 400


def test_render_ui_ships_the_suggest_control():
    from apx_agent._ui_grounding import render_grounding_ui

    html = render_grounding_ui()
    assert "/_apx/grounding/suggest" in html
    assert "async function suggestTable" in html
    assert "✨ Suggest" in html


# ── ensure_knowledge_in_agent_py ──────────────────────────────────────────────


def test_knowledge_splice_adds_kwarg_to_first_data_agent_call(tmp_path):
    (tmp_path / "agent.py").write_text(
        'from apx_agent import DataAgent\n\nagent = DataAgent("c", "s", name="t")\n'
    )
    assert ensure_knowledge_in_agent_py(tmp_path) is True
    assert 'knowledge="./.apx/okf"' in (tmp_path / "agent.py").read_text()


def test_knowledge_splice_false_when_missing_agent_py(tmp_path):
    assert ensure_knowledge_in_agent_py(tmp_path) is False


def test_knowledge_splice_false_when_unparseable(tmp_path):
    (tmp_path / "agent.py").write_text("def broken(:\n")
    assert ensure_knowledge_in_agent_py(tmp_path) is False


def test_knowledge_splice_false_when_knowledge_already_declared(tmp_path):
    (tmp_path / "agent.py").write_text(
        'from apx_agent import DataAgent\n\nagent = DataAgent("c", "s", knowledge="x")\n'
    )
    assert ensure_knowledge_in_agent_py(tmp_path) is False
