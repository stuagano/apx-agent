"""Tests for apx-agent migrate export-ka (#1515).

Every workspace stub below exposes GET-mapped methods only — a write call in
the export path would raise AttributeError and fail — and each stub records
the HTTP verb + path of every call, so the read-only claim is asserted, not
assumed. All fixture data is synthetic; nothing here talks to a workspace.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from databricks.sdk.errors import NotFound

from apx_agent.cli import main
from apx_agent.migrate import export_knowledge_assistant

KA_NAME = "knowledge-assistants/ka-fixture-1"
SUP_NAME = "supervisor-agents/sup-fixture-1"


def _ka() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        name=KA_NAME,
        display_name="Contract answers",
        description="Answers questions about contracts.",
        instructions="Cite the source document.",
        endpoint_name="ka-contract-endpoint",
    )


def _examples() -> list[Any]:
    from types import SimpleNamespace

    return [
        SimpleNamespace(
            question="Who owns the contract renewal?",
            guidelines=["Cite the section", "Name the owner team"],
        ),
        SimpleNamespace(question="When does the pilot end?", guidelines=None),
    ]


def _sources() -> list[Any]:
    from types import SimpleNamespace

    def source(source_id: str, **spec: Any) -> Any:
        return SimpleNamespace(
            name=f"{KA_NAME}/knowledge-sources/{source_id}",
            display_name=spec.pop("display_name"),
            description=spec.pop("description"),
            source_type=spec.pop("source_type"),
            files=spec.get("files"),
            index=spec.get("index"),
            file_table=spec.get("file_table"),
        )

    files = SimpleNamespace(path="/Volumes/main/default/contract_docs/")
    index = SimpleNamespace(
        index_name="main.default.handbook_idx", text_col="text", doc_uri_col="doc_uri"
    )
    file_table = SimpleNamespace(table_name="main.default.scans", file_col="content")
    return [
        source(
            "ks-files",
            display_name="Contract PDFs",
            description="Volume holding the contract corpus.",
            source_type="files",
            files=files,
        ),
        source(
            "ks-index",
            display_name="Handbook index",
            description="Vector search index over the handbook.",
            source_type="index",
            index=index,
        ),
        source(
            "ks-table",
            display_name="Scanned pages",
            description="Table whose binary column holds the scans.",
            source_type="file_table",
            file_table=file_table,
        ),
    ]


class _KnowledgeAssistantsStub:
    """GET-mapped methods only; records verb + path for the read-only assertion."""

    def __init__(self, ka: Any, examples: list[Any], sources: list[Any]) -> None:
        self._ka = ka
        self._examples = examples
        self._sources = sources
        self.calls: list[str] = []

    def get_knowledge_assistant(self, name: str) -> Any:
        self.calls.append(f"GET /api/2.1/{name}")
        if name != self._ka.name:
            raise NotFound(name)
        return self._ka

    def list_knowledge_assistants(self) -> Any:
        self.calls.append("GET /api/2.1/knowledge-assistants")
        return iter([self._ka])

    def list_examples(self, parent: str) -> Any:
        self.calls.append(f"GET /api/2.1/{parent}/examples")
        return iter(self._examples)

    def list_knowledge_sources(self, parent: str) -> Any:
        self.calls.append(f"GET /api/2.1/{parent}/knowledge-sources")
        return iter(self._sources)


class _SupervisorAgentsStub:
    """GET-mapped methods only; records verb + path for the read-only assertion."""

    def __init__(self, sup: Any, tools: list[Any]) -> None:
        self._sup = sup
        self._tools = tools
        self.calls: list[str] = []

    def get_supervisor_agent(self, name: str) -> Any:
        self.calls.append(f"GET /api/2.1/{name}")
        if name != self._sup.name:
            raise NotFound(name)
        return self._sup

    def list_supervisor_agents(self) -> Any:
        self.calls.append("GET /api/2.1/supervisor-agents")
        return iter([self._sup])

    def list_tools(self, parent: str) -> Any:
        self.calls.append(f"GET /api/2.1/{parent}/tools")
        return iter(self._tools)


def _supervisor(tools: list[Any]) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(name=SUP_NAME, display_name="Ops supervisor")


def _ka_tool(tool_id: str) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        tool_id=tool_id,
        id=None,
        tool_type="knowledge_assistant",
        description="Ask the contract KA.",
        knowledge_assistant=SimpleNamespace(knowledge_assistant_id="ka-fixture-1"),
    )


def _ws(tools: list[Any] | None = None) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        knowledge_assistants=_KnowledgeAssistantsStub(_ka(), _examples(), _sources()),
        supervisor_agents=_SupervisorAgentsStub(_supervisor(tools or []), tools or []),
    )


# ---------------------------------------------------------------------------
# Standalone export
# ---------------------------------------------------------------------------


def test_standalone_export_captures_all_four_sections() -> None:
    ws = _ws()
    export = export_knowledge_assistant(ws, ka="ka-fixture-1")
    assert export["kind"] == "knowledge_assistant"
    assert export["name"] == KA_NAME
    assert export["display_name"] == "Contract answers"
    assert export["description"] == "Answers questions about contracts."
    assert export["instructions"] == "Cite the source document."
    assert export["endpoint_name"] == "ka-contract-endpoint"
    assert [e["question"] for e in export["examples"]] == [
        "Who owns the contract renewal?",
        "When does the pilot end?",
    ]
    assert export["examples"][0]["guidelines"] == ["Cite the section", "Name the owner team"]
    assert "guidelines" not in export["examples"][1]


def test_knowledge_sources_are_classified() -> None:
    export = export_knowledge_assistant(_ws(), ka="ka-fixture-1")
    by_kind = {s["kind"]: s for s in export["knowledge_sources"]}
    assert set(by_kind) == {"files", "index", "file_table"}
    # files: a UC volume path
    assert by_kind["files"]["path"] == "/Volumes/main/default/contract_docs/"
    assert by_kind["files"]["display_name"] == "Contract PDFs"
    # index: a vector search index
    assert by_kind["index"]["index_name"] == "main.default.handbook_idx"
    assert by_kind["index"]["text_col"] == "text"
    assert by_kind["index"]["doc_uri_col"] == "doc_uri"
    # file_table: a table with a binary file column
    assert by_kind["file_table"]["table_name"] == "main.default.scans"
    assert by_kind["file_table"]["file_col"] == "content"


def test_standalone_export_accepts_resource_name_and_display_name() -> None:
    ws = _ws()
    assert export_knowledge_assistant(ws, ka=KA_NAME)["name"] == KA_NAME
    assert export_knowledge_assistant(ws, ka="Contract answers")["name"] == KA_NAME
    assert "GET /api/2.1/knowledge-assistants" in ws.knowledge_assistants.calls


# ---------------------------------------------------------------------------
# Export from under a supervisor
# ---------------------------------------------------------------------------


def test_export_from_supervisor_records_the_attachment() -> None:
    ws = _ws(tools=[_ka_tool("ka_docs")])
    export = export_knowledge_assistant(ws, supervisor="sup-fixture-1")
    assert export["name"] == KA_NAME
    assert export["supervisor"] == {
        "name": SUP_NAME,
        "display_name": "Ops supervisor",
        "tool_id": "ka_docs",
        "tool_description": "Ask the contract KA.",
    }


def test_supervisor_with_several_ka_tools_requires_tool_id() -> None:
    ws = _ws(tools=[_ka_tool("ka_docs"), _ka_tool("ka_policies")])
    with pytest.raises(LookupError, match="ka_docs"):
        export_knowledge_assistant(ws, supervisor="sup-fixture-1")
    picked = export_knowledge_assistant(ws, supervisor="sup-fixture-1", tool_id="ka_policies")
    assert picked["supervisor"]["tool_id"] == "ka_policies"
    with pytest.raises(LookupError, match="ka_docs.*ka_policies"):
        export_knowledge_assistant(ws, supervisor="sup-fixture-1", tool_id="missing")


def test_supervisor_without_ka_tools_fails_with_a_clear_error() -> None:
    with pytest.raises(LookupError, match="exactly one Knowledge Assistant tool, found 0"):
        export_knowledge_assistant(_ws(), supervisor="sup-fixture-1")


def test_exactly_one_of_ka_or_supervisor() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        export_knowledge_assistant(_ws())
    with pytest.raises(ValueError, match="not both"):
        export_knowledge_assistant(_ws(tools=[_ka_tool("ka_docs")]), ka="ka-fixture-1",
                                   supervisor="sup-fixture-1")


# ---------------------------------------------------------------------------
# Read-only: every call the export makes is a GET
# ---------------------------------------------------------------------------


def test_export_is_read_only_standalone() -> None:
    ws = _ws()
    export_knowledge_assistant(ws, ka="ka-fixture-1")
    calls = ws.knowledge_assistants.calls + ws.supervisor_agents.calls
    assert calls, "the export made no calls at all"
    assert all(call.startswith("GET") for call in calls)


def test_export_is_read_only_from_supervisor() -> None:
    ws = _ws(tools=[_ka_tool("ka_docs")])
    export_knowledge_assistant(ws, supervisor="sup-fixture-1")
    calls = ws.knowledge_assistants.calls + ws.supervisor_agents.calls
    assert calls, "the export made no calls at all"
    assert all(call.startswith("GET") for call in calls)
    # Only the documented read endpoints are touched, nothing else.
    assert set(calls) == {
        f"GET /api/2.1/{SUP_NAME}",
        f"GET /api/2.1/{SUP_NAME}/tools",
        f"GET /api/2.1/{KA_NAME}",
        f"GET /api/2.1/{KA_NAME}/examples",
        f"GET /api/2.1/{KA_NAME}/knowledge-sources",
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_export_ka_writes_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws()
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: ws)
    out = tmp_path / "ka-export.json"
    result = CliRunner().invoke(
        main, ["migrate", "export-ka", "--ka", "ka-fixture-1", "--output", str(out)]
    )
    assert result.exit_code == 0, result.output
    # Read the artifact back: non-empty and carrying the exported wiring.
    written = json.loads(out.read_text())
    assert written["description"] == "Answers questions about contracts."
    assert written["instructions"] == "Cite the source document."
    assert {s["kind"] for s in written["knowledge_sources"]} == {"files", "index", "file_table"}


def test_cli_export_ka_stdout_is_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: _ws())
    result = CliRunner().invoke(main, ["migrate", "export-ka", "--ka", "ka-fixture-1"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["kind"] == "knowledge_assistant"


def test_cli_export_ka_from_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: _ws(tools=[_ka_tool("ka_docs")]))
    result = CliRunner().invoke(
        main, ["migrate", "export-ka", "--supervisor", "sup-fixture-1", "--output", str(tmp_path / "s.json")]
    )
    assert result.exit_code == 0, result.output
    written = json.loads((tmp_path / "s.json").read_text())
    assert written["supervisor"]["tool_id"] == "ka_docs"
    assert written["examples"], "examples missing from the supervisor-path export"


def test_cli_export_ka_requires_one_source() -> None:
    result = CliRunner().invoke(main, ["migrate", "export-ka"])
    assert result.exit_code != 0
    assert "exactly one" in result.output
    result = CliRunner().invoke(
        main, ["migrate", "export-ka", "--ka", "a", "--supervisor", "b"]
    )
    assert result.exit_code != 0
    assert "exactly one" in result.output
