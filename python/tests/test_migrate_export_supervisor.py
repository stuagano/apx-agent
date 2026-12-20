"""``apx-agent migrate export-supervisor`` (#1514): a read-only, GET-only
capture of a Supervisor Agent definition as one normalized JSON export.

All fixtures are synthetic; no live workspace calls. The fake api_client
below fails on any method other than GET, proving the export never writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from databricks.sdk.errors import NotFound, PermissionDenied

from apx_agent.cli import main
from apx_agent.migrate._supervisor import export_supervisor, supervisor_id

SUPERVISOR_ID = "sup-001"
KA_ID = "ka-001"
FIXED_TIME = "2026-01-01T00:00:00+00:00"

SUPERVISOR: dict[str, Any] = {
    "supervisor_agent_id": SUPERVISOR_ID,
    "name": f"supervisor-agents/{SUPERVISOR_ID}",
    "display_name": "Support supervisor",
    "description": "Routes support questions.",
    "instructions": "Route billing questions to the billing agent.",
    "endpoint_name": "sup-endpoint",
    "creator": "someone@example.com",
}

# One synthetic tool per shape the export must record. ``volume_type`` and
# ``tasks`` are fields the typed SDK models would drop — the export keeps the
# raw spec, so they survive.
TOOLS: list[dict[str, Any]] = [
    {
        "tool_id": "tool-ka-001",
        "name": f"supervisor-agents/{SUPERVISOR_ID}/tools/tool-ka-001",
        "tool_type": "knowledge_assistant",
        "description": "Answer policy questions.",
        "knowledge_assistant": {
            "knowledge_assistant_id": KA_ID,
            "serving_endpoint_name": "ka-endpoint",
        },
    },
    {
        "tool_id": "tool-vol-001",
        "name": f"supervisor-agents/{SUPERVISOR_ID}/tools/tool-vol-001",
        "tool_type": "volume",
        "description": "Read release notes.",
        "volume": {"name": "main.volumes.docs", "volume_type": "MANAGED"},
    },
    {
        "tool_id": "tool-sep-001",
        "name": f"supervisor-agents/{SUPERVISOR_ID}/tools/tool-sep-001",
        "tool_type": "serving_endpoint",
        "description": "Score a ticket.",
        "serving_endpoint": {"name": "score-endpoint", "tasks": ["agent"]},
    },
    {
        "tool_id": "tool-fn-001",
        "name": f"supervisor-agents/{SUPERVISOR_ID}/tools/tool-fn-001",
        "tool_type": "uc_function",
        "description": "Look up an order.",
        "uc_function": {"name": "main.tools.lookup_order"},
    },
]

EXAMPLES: list[dict[str, Any]] = [
    {
        "example_id": "ex-001",
        "name": f"supervisor-agents/{SUPERVISOR_ID}/examples/ex-001",
        "question": "Where is my refund?",
        "guidelines": ["Check the order first.", "Route billing to the billing agent."],
    }
]

KA_SOURCES: list[dict[str, Any]] = [
    {
        "id": "src-files-001",
        "display_name": "Policy PDFs",
        "source_type": "files",
        "files": {"workspace_dir": "/synthetic/docs"},
        "state": "ACTIVE",
    },
    {
        "id": "src-index-001",
        "display_name": "Vector index",
        "source_type": "index",
        "index": {"index_name": "main.rag.docs_index"},
        "state": "ACTIVE",
    },
]


class FakeApiClient:
    """Stand-in for ``WorkspaceClient.api_client``: serves synthetic GET
    routes (each path maps to a list of pages, returned in order for
    pagination) and fails on any method other than GET."""

    def __init__(self, routes: dict[str, list[dict[str, Any]]]) -> None:
        self._routes = routes
        self._pages_served: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []

    def do(self, method: str, path: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError(f"export must be read-only: {method} {path} attempted")
        pages = self._routes.get(path)
        if pages is None:
            raise NotFound(f"no such object: {path}")
        index = self._pages_served.get(path, 0)
        self._pages_served[path] = index + 1
        return pages[index]


def _routes(tools_pages: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    return {
        f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}": [SUPERVISOR],
        f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}/tools": (
            tools_pages if tools_pages is not None else [{"tools": TOOLS}]
        ),
        f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}/examples": [{"examples": EXAMPLES}],
        f"/api/2.1/knowledge-assistants/{KA_ID}/knowledge-sources": [
            {"knowledge_sources": KA_SOURCES}
        ],
    }


def _cli_harness(monkeypatch: pytest.MonkeyPatch, routes: dict[str, list[dict[str, Any]]]) -> FakeApiClient:
    """Wire ``migrate export-supervisor`` to the fake client."""
    from apx_agent import cli

    client = FakeApiClient(routes)
    ws = type("FakeWs", (), {"api_client": client})()
    monkeypatch.setattr(cli, "_require_sdk", lambda profile: ws)
    return client


# ---------------------------------------------------------------------------
# The normalized export
# ---------------------------------------------------------------------------


def test_export_shape_and_source() -> None:
    client = FakeApiClient(_routes())
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    assert export["format_version"] == 1
    assert export["export_kind"] == "supervisor_agent"
    assert export["exported_at"] == FIXED_TIME
    assert export["source"]["instructions"] == SUPERVISOR["instructions"]
    assert export["source"]["display_name"] == SUPERVISOR["display_name"]
    assert export["source"]["supervisor_agent_id"] == SUPERVISOR_ID


def test_export_accepts_resource_name_and_url_forms() -> None:
    assert supervisor_id(SUPERVISOR_ID) == SUPERVISOR_ID
    assert supervisor_id(f"supervisor-agents/{SUPERVISOR_ID}") == SUPERVISOR_ID
    assert supervisor_id(f"https://fake.cloud.databricks.com/agents/supervisor-agents/{SUPERVISOR_ID}/") == SUPERVISOR_ID
    client = FakeApiClient(_routes())
    export = export_supervisor(client, f"supervisor-agents/{SUPERVISOR_ID}", exported_at=FIXED_TIME)
    assert export["source"]["supervisor_agent_id"] == SUPERVISOR_ID


def test_export_records_each_tool_type_and_spec() -> None:
    client = FakeApiClient(_routes())
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    by_id = {tool["tool_id"]: tool for tool in export["tools"]}
    assert set(by_id) == {"tool-ka-001", "tool-vol-001", "tool-sep-001", "tool-fn-001"}

    ka = by_id["tool-ka-001"]
    assert ka["tool_type"] == "knowledge_assistant"
    assert ka["spec"]["knowledge_assistant"]["knowledge_assistant_id"] == KA_ID
    assert ka["spec"]["knowledge_assistant"]["serving_endpoint_name"] == "ka-endpoint"

    volume = by_id["tool-vol-001"]
    assert volume["tool_type"] == "volume"
    assert volume["spec"]["volume"]["volume_type"] == "MANAGED"

    endpoint = by_id["tool-sep-001"]
    assert endpoint["tool_type"] == "serving_endpoint"
    assert endpoint["spec"]["serving_endpoint"]["tasks"] == ["agent"]

    function = by_id["tool-fn-001"]
    assert function["tool_type"] == "uc_function"
    assert function["spec"]["uc_function"]["name"] == "main.tools.lookup_order"


def test_export_includes_routing_examples() -> None:
    client = FakeApiClient(_routes())
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    assert export["examples"] == EXAMPLES
    assert export["examples"][0]["question"] == "Where is my refund?"
    assert export["examples"][0]["guidelines"] == EXAMPLES[0]["guidelines"]


def test_export_records_knowledge_assistant_sources() -> None:
    client = FakeApiClient(_routes())
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    assert set(export["knowledge_assistant_sources"]) == {KA_ID}
    sources = export["knowledge_assistant_sources"][KA_ID]["sources"]
    assert [s["source_type"] for s in sources] == ["files", "index"]
    assert sources[0]["files"] == {"workspace_dir": "/synthetic/docs"}
    assert sources[1]["index"]["index_name"] == "main.rag.docs_index"
    # One GET per knowledge assistant referenced by a tool — no others.
    ka_calls = [path for _, path in client.calls if "knowledge-assistants" in path]
    assert ka_calls == [f"/api/2.1/knowledge-assistants/{KA_ID}/knowledge-sources"]


# ---------------------------------------------------------------------------
# GET-only and pagination
# ---------------------------------------------------------------------------


def test_fake_client_refuses_every_method_but_get() -> None:
    client = FakeApiClient(_routes())
    with pytest.raises(AssertionError, match="read-only"):
        client.do("POST", f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}")
    with pytest.raises(AssertionError, match="read-only"):
        client.do("PATCH", f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}")
    with pytest.raises(AssertionError, match="read-only"):
        client.do("DELETE", f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}")
    with pytest.raises(AssertionError, match="read-only"):
        client.do("PUT", f"/api/2.1/supervisor-agents/{SUPERVISOR_ID}")


def test_export_makes_get_calls_only() -> None:
    client = FakeApiClient(_routes())
    export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    assert client.calls, "the export issued no calls"
    assert all(method == "GET" for method, _ in client.calls)


def test_export_follows_next_page_token() -> None:
    page_one = {
        "tools": [TOOLS[0]],
        "next_page_token": "page-2",
    }
    page_two = {"tools": TOOLS[1:]}
    client = FakeApiClient(_routes(tools_pages=[page_one, page_two]))
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    assert [tool["tool_id"] for tool in export["tools"]] == [
        "tool-ka-001", "tool-vol-001", "tool-sep-001", "tool-fn-001",
    ]
    tool_calls = [path for _, path in client.calls if path.endswith("/tools")]
    assert len(tool_calls) == 2  # one per page


# ---------------------------------------------------------------------------
# Degradations and the CLI
# ---------------------------------------------------------------------------


def test_unreadable_knowledge_sources_are_recorded_not_dropped() -> None:
    routes = _routes()
    # Replace the KA source route with a refusal; the fake maps unknown
    # paths to NotFound, so serve an explicit PermissionDenied instead.
    class RefusingClient(FakeApiClient):
        def do(self, method: str, path: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
            if "knowledge-assistants" in path:
                self.calls.append((method, path))
                if method != "GET":
                    raise AssertionError(f"export must be read-only: {method} {path} attempted")
                raise PermissionDenied("insufficient privileges")
            return super().do(method, path, query=query)

    client = RefusingClient(routes)
    export = export_supervisor(client, SUPERVISOR_ID, exported_at=FIXED_TIME)

    entry = export["knowledge_assistant_sources"][KA_ID]
    assert "error" in entry
    assert "PermissionDenied" in entry["error"]
    assert export["tools"], "the rest of the export is still written"


def test_cli_writes_the_normalized_export(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _cli_harness(monkeypatch, _routes())
    out = tmp_path / "export.json"
    result = CliRunner().invoke(main, [
        "migrate", "export-supervisor", SUPERVISOR_ID, "--output", str(out),
    ])
    assert result.exit_code == 0, result.output
    assert f"wrote {out}" in result.output
    assert "4 tools" in result.output and "1 examples" in result.output

    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["format_version"] == 1
    assert written["export_kind"] == "supervisor_agent"
    assert written["source"]["instructions"] == SUPERVISOR["instructions"]
    assert {tool["tool_type"] for tool in written["tools"]} == {
        "knowledge_assistant", "volume", "serving_endpoint", "uc_function",
    }
    assert written["examples"] == EXAMPLES
    assert written["knowledge_assistant_sources"][KA_ID]["sources"] == KA_SOURCES
    assert all(method == "GET" for method, _ in client.calls)


def test_cli_default_output_name_uses_the_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _cli_harness(monkeypatch, _routes())
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        main, ["migrate", "export-supervisor", f"supervisor-agents/{SUPERVISOR_ID}"])
    assert result.exit_code == 0, result.output
    assert f"wrote supervisor-{SUPERVISOR_ID}.export.json" in result.output
    assert (tmp_path / f"supervisor-{SUPERVISOR_ID}.export.json").is_file()


def test_cli_reports_a_missing_supervisor_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _cli_harness(monkeypatch, {})
    out = tmp_path / "export.json"
    result = CliRunner().invoke(main, [
        "migrate", "export-supervisor", "sup-404", "--output", str(out),
    ])
    assert result.exit_code == 1
    assert "sup-404 not found" in result.output
    assert "Traceback" not in result.output
    assert not out.exists()
