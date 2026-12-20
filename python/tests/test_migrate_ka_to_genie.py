"""Tests for apx-agent migrate ka-to-genie (#1517).

Library tests run `plan_document_tools` over `migrate export-ka`-shaped
dicts; CLI tests stub the workspace with GET-mapped knowledge-assistant and
supervisor calls plus a Genie stub that records every call — `create_space`
records the request body, so the created Genie Agent is asserted from the
body, not from an exit code. All fixture data is synthetic; nothing here
talks to a workspace.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from databricks.sdk.errors import NotFound

from apx_agent._genie_space_as_code import validate_serialized_space
from apx_agent.cli import main
from apx_agent.migrate import genie_space_config, plan_document_tools
from apx_agent.migrate.ka_tools import check_volume_limits

HOST = "https://fake.cloud.databricks.com"
KA_NAME = "knowledge-assistants/ka-fixture-1"


def _export(sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "export_version": 1,
        "kind": "knowledge_assistant",
        "name": KA_NAME,
        "display_name": "Contract answers",
        "description": "Answers questions about contracts.",
        "instructions": "Cite the source document.",
        "endpoint_name": "ka-contract-endpoint",
        "examples": [
            {"question": "Who owns the contract renewal?", "guidelines": ["Cite the section"]},
            {"question": "When does the pilot end?"},
        ],
        "knowledge_sources": (
            sources
            if sources is not None
            else [
                {
                    "name": f"{KA_NAME}/knowledge-sources/ks-files",
                    "display_name": "Contract PDFs",
                    "description": "Volume holding the contract corpus.",
                    "kind": "files",
                    "path": "/Volumes/main/default/contract_docs/",
                },
                {
                    "name": f"{KA_NAME}/knowledge-sources/ks-index",
                    "display_name": "Handbook index",
                    "description": "Vector search index over the handbook.",
                    "kind": "index",
                    "index_name": "main.default.handbook_idx",
                    "text_col": "text",
                    "doc_uri_col": "doc_uri",
                },
                {
                    "name": f"{KA_NAME}/knowledge-sources/ks-table",
                    "display_name": "Scanned pages",
                    "description": "Table whose binary column holds the scans.",
                    "kind": "file_table",
                    "table_name": "main.default.scans",
                    "file_col": "content",
                },
            ]
        ),
    }


# ---------------------------------------------------------------------------
# plan_document_tools — the generated document tools
# ---------------------------------------------------------------------------


def test_files_sources_become_one_genie_agent_in_agent_mode() -> None:
    plan = plan_document_tools(_export(), warehouse_id="wh-1")
    genie = plan["genie_space"]
    assert genie is not None
    assert genie["kind"] == "genie_agent"
    assert genie["mode"] == "agent"
    assert genie["title"] == "Contract answers"
    assert genie["warehouse_id"] == "wh-1"
    # The same volumes as the source, normalized (no trailing slash), deduped.
    assert genie["volumes"] == ["/Volumes/main/default/contract_docs"]
    assert genie["serialized_space"]["data_sources"]["volumes"] == [
        {
            "path": "/Volumes/main/default/contract_docs",
            "description": ["Contract PDFs", "Volume holding the contract corpus."],
        }
    ]


def test_generated_genie_space_carries_grounding_rules_and_examples() -> None:
    plan = plan_document_tools(_export(), warehouse_id="wh-1")
    genie = plan["genie_space"]
    rules = genie["grounding_rules"]
    assert len(rules) == 3
    assert any("Answer only from" in rule for rule in rules)
    assert any("Cite" in rule for rule in rules)
    # The source instructions and the grounding rules land in the one allowed
    # text instruction, so the created space answers only from the documents.
    texts = genie["serialized_space"]["instructions"]["text_instructions"]
    assert len(texts) == 1
    assert texts[0]["content"] == ["Cite the source document.", *rules]
    questions = genie["serialized_space"]["config"]["sample_questions"]
    # Sorted by a generated id, so the order varies run to run.
    assert {q["question"][0] for q in questions} == {
        "Who owns the contract renewal?",
        "When does the pilot end?",
    }
    # Offline validation of the generated space: ids are 32-hex and sorted,
    # version is 2, volume paths well-formed.
    assert validate_serialized_space(genie["serialized_space"]) == []
    assert plan["blockers"] == [
        "source 'Scanned pages' is a file_table source (main.default.scans.content); "
        "a document tool cannot serve it — extract the files to a UC volume or keep "
        "a custom reader tool"
    ]


def test_index_sources_become_vector_search_tools() -> None:
    plan = plan_document_tools(_export(), warehouse_id="wh-1")
    tools = plan["vector_search_tools"]
    assert len(tools) == 1
    tool = tools[0]
    assert tool["kind"] == "vector_search"
    assert tool["name"] == "handbook_index"
    assert tool["index_name"] == "main.default.handbook_idx"
    assert tool["columns"] == ["text", "doc_uri"]
    assert any("`handbook_index` tool" in rule for rule in tool["grounding_rules"])
    assert any("doc_uri" in rule for rule in tool["grounding_rules"])


def test_no_files_sources_means_no_genie_space() -> None:
    sources = [
        {
            "name": f"{KA_NAME}/knowledge-sources/ks-index",
            "display_name": "Handbook index",
            "description": None,
            "kind": "index",
            "index_name": "main.default.handbook_idx",
            "text_col": None,
            "doc_uri_col": None,
        }
    ]
    plan = plan_document_tools(_export(sources))
    assert plan["genie_space"] is None
    assert len(plan["vector_search_tools"]) == 1
    assert plan["vector_search_tools"][0]["name"] == "handbook_index"
    # No doc_uri column: the grounding rule cites the source, not doc_uri.
    assert any("source of every passage" in rule for rule in plan["vector_search_tools"][0]["grounding_rules"])


def test_warehouse_is_optional_in_the_plan() -> None:
    plan = plan_document_tools(_export())
    assert plan["genie_space"]["warehouse_id"] is None


def test_empty_export_is_reported_not_generated() -> None:
    plan = plan_document_tools(_export(sources=[]))
    assert plan["genie_space"] is None
    assert plan["vector_search_tools"] == []
    assert plan["blockers"] == ["the Knowledge Assistant has no knowledge sources; nothing to generate"]


# ---------------------------------------------------------------------------
# check_volume_limits — managed-volume limits, checked and reported
# ---------------------------------------------------------------------------


def test_volume_limit_reports_more_than_ten_volumes() -> None:
    volumes = [f"/Volumes/main/s{i}/docs" for i in range(11)]
    problems = check_volume_limits(volumes)
    assert len(problems) == 1
    assert "11 volumes" in problems[0]
    assert "at most 10" in problems[0]
    assert check_volume_limits(volumes[:10]) == []


def test_volume_limit_reports_bad_paths_and_duplicates() -> None:
    problems = check_volume_limits(
        ["/Volumes/main/default", "/Volumes/main/default/docs", "/Volumes/main/default/docs"]
    )
    assert any("'/Volumes/main/default'" in p and "not a" in p for p in problems)
    assert any("attached more than once" in p for p in problems)


def test_volume_limits_surface_as_blockers() -> None:
    sources = [
        {
            "name": f"{KA_NAME}/knowledge-sources/ks-{i}",
            "display_name": f"Docs {i}",
            "description": None,
            "kind": "files",
            "path": f"/Volumes/main/s{i}/docs",
        }
        for i in range(11)
    ]
    plan = plan_document_tools(_export(sources), warehouse_id="wh-1")
    assert any("at most 10" in b for b in plan["blockers"])
    assert any("serialized_space" in b and "volumes" in b for b in plan["blockers"])


# ---------------------------------------------------------------------------
# genie_space_config — the as-code config behind the create call
# ---------------------------------------------------------------------------


def test_genie_space_config_from_plan() -> None:
    plan = plan_document_tools(_export(), warehouse_id="wh-1")
    config = genie_space_config(plan)
    assert config is not None
    assert config.title == "Contract answers"
    assert config.warehouse_id == "wh-1"
    assert config.serialized_space == plan["genie_space"]["serialized_space"]
    assert config.description == "Answers questions about contracts."


def test_genie_space_config_none_without_files_and_raises_without_warehouse() -> None:
    assert genie_space_config({"genie_space": None}) is None
    from apx_agent._genie_space_as_code import GenieSpaceConfigError

    with pytest.raises(GenieSpaceConfigError, match="warehouse_id is required"):
        genie_space_config(plan_document_tools(_export()))


# ---------------------------------------------------------------------------
# CLI fakes — GET-mapped read endpoints, a recording Genie stub
# ---------------------------------------------------------------------------


class _KnowledgeAssistantsStub:
    def __init__(self, ka: dict[str, Any]) -> None:
        self._ka = SimpleNamespace(
            name=ka["name"],
            display_name=ka["display_name"],
            description=ka["description"],
            instructions=ka["instructions"],
            endpoint_name=ka["endpoint_name"],
        )
        self._export = ka
        self.calls: list[str] = []

    def get_knowledge_assistant(self, name: str) -> Any:
        self.calls.append(f"GET /api/2.1/{name}")
        if name != self._ka.name:
            raise NotFound(name)
        return self._ka

    def list_examples(self, parent: str) -> Any:
        self.calls.append(f"GET /api/2.1/{parent}/examples")
        return iter(
            SimpleNamespace(question=e["question"], guidelines=e.get("guidelines"))
            for e in self._export["examples"]
        )

    def list_knowledge_sources(self, parent: str) -> Any:
        self.calls.append(f"GET /api/2.1/{parent}/knowledge-sources")
        return iter(
            SimpleNamespace(
                name=s["name"],
                display_name=s["display_name"],
                description=s["description"],
                source_type=s["kind"],
                files=SimpleNamespace(path=s["path"]) if s["kind"] == "files" else None,
                index=(
                    SimpleNamespace(
                        index_name=s["index_name"],
                        text_col=s.get("text_col"),
                        doc_uri_col=s.get("doc_uri_col"),
                    )
                    if s["kind"] == "index"
                    else None
                ),
                file_table=(
                    SimpleNamespace(table_name=s["table_name"], file_col=s["file_col"])
                    if s["kind"] == "file_table"
                    else None
                ),
            )
            for s in self._export["knowledge_sources"]
        )


class _GenieStub:
    """Records every call; create_space records the request body."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.create_bodies: list[dict[str, Any]] = []

    def list_spaces(self, page_token: str | None = None) -> Any:
        self.calls.append("GET /api/2.0/genie/spaces")
        return SimpleNamespace(spaces=[], next_page_token=None)

    def get_space(self, space_id: str, include_serialized_space: bool = False) -> Any:
        self.calls.append(f"GET /api/2.0/genie/spaces/{space_id}")
        raise NotFound(space_id)

    def create_space(self, **body: Any) -> Any:
        self.calls.append("POST /api/2.0/genie/spaces")
        self.create_bodies.append(body)
        return SimpleNamespace(space_id="genie-space-1")


def _ws(export: dict[str, Any] | None = None) -> Any:
    ka_stub = _KnowledgeAssistantsStub(export or _export())
    return SimpleNamespace(
        config=SimpleNamespace(host=HOST),
        knowledge_assistants=ka_stub,
        genie=_GenieStub(),
    )


def _run(monkeypatch: pytest.MonkeyPatch, ws: Any, *args: str) -> Any:
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: ws)
    return CliRunner().invoke(main, ["migrate", "ka-to-genie", *args])


# ---------------------------------------------------------------------------
# CLI — dry run by default
# ---------------------------------------------------------------------------


def test_cli_dry_run_plans_without_creating(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws()
    result = _run(
        monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1"
    )
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    assert plan["knowledge_assistant"] == {"name": KA_NAME, "display_name": "Contract answers"}
    assert plan["genie_space"]["mode"] == "agent"
    assert plan["genie_space"]["volumes"] == ["/Volumes/main/default/contract_docs"]
    assert plan["genie_space"]["grounding_rules"]
    assert plan["vector_search_tools"][0]["index_name"] == "main.default.handbook_idx"
    assert any("file_table" in b for b in plan["blockers"])
    # Dry run: every call a GET, nothing created, and the dry-run note is shown.
    all_calls = ws.knowledge_assistants.calls + ws.genie.calls
    assert all(call.startswith("GET") for call in all_calls)
    assert not ws.genie.create_bodies
    assert "dry run" in result.stderr
    assert "pass --create" in result.stderr


def test_cli_dry_run_is_the_default_and_create_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws()
    _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1")
    assert ws.genie.calls == ["GET /api/2.0/genie/spaces"]
    ws2 = _ws()
    result = _run(monkeypatch, ws2, "--ka", "ka-fixture-1", "--warehouse", "wh-1", "--create")
    assert result.exit_code == 0, result.output
    assert "POST /api/2.0/genie/spaces" in ws2.genie.calls


def test_cli_create_sends_the_documented_request_body(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws()
    result = _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1", "--create")
    assert result.exit_code == 0, result.output
    assert len(ws.genie.create_bodies) == 1
    body_kwargs = dict(ws.genie.create_bodies[0])
    body_kwargs.pop("serialized_space")
    assert body_kwargs == {
        "warehouse_id": "wh-1",
        "title": "Contract answers",
        "description": "Answers questions about contracts.",
        "parent_path": None,
    }
    body = json.loads(ws.genie.create_bodies[0]["serialized_space"])
    assert body["version"] == 2
    assert body["data_sources"]["volumes"] == [
        {
            "path": "/Volumes/main/default/contract_docs",
            "description": ["Contract PDFs", "Volume holding the contract corpus."],
        }
    ]
    texts = body["instructions"]["text_instructions"]
    assert len(texts) == 1
    assert texts[0]["content"][0] == "Cite the source document."
    assert any("Answer only from" in rule for rule in texts[0]["content"][1:])
    assert {q["question"][0] for q in body["config"]["sample_questions"]} == {
        "Who owns the contract renewal?",
        "When does the pilot end?",
    }
    plan = json.loads(result.stdout)
    assert plan["genie_action"] == "create"
    assert plan["space_id"] == "genie-space-1"


def test_cli_create_refuses_more_volumes_than_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    sources = [
        {
            "name": f"{KA_NAME}/knowledge-sources/ks-{i}",
            "display_name": f"Docs {i}",
            "description": None,
            "kind": "files",
            "path": f"/Volumes/main/s{i}/docs",
        }
        for i in range(11)
    ]
    ws = _ws(_export(sources))
    result = _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1", "--create")
    assert result.exit_code != 0
    assert "at most 10" in result.output
    assert not ws.genie.create_bodies


# ---------------------------------------------------------------------------
# CLI — a standalone Knowledge Assistant, a supervisor path, and a saved export
# ---------------------------------------------------------------------------


def test_cli_covers_a_standalone_knowledge_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws()
    result = _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1")
    assert result.exit_code == 0, result.output
    # The standalone KA is only read: GET-mapped endpoints, nothing else.
    assert ws.knowledge_assistants.calls == [
        f"GET /api/2.1/{KA_NAME}",
        f"GET /api/2.1/{KA_NAME}/examples",
        f"GET /api/2.1/{KA_NAME}/knowledge-sources",
    ]
    assert json.loads(result.stdout)["genie_space"]["title"] == "Contract answers"


def test_cli_plans_from_a_saved_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    export_file = tmp_path / "ka.json"
    export_file.write_text(json.dumps(_export()))
    ws = _ws()
    result = _run(
        monkeypatch, ws, "--from", str(export_file), "--warehouse", "wh-1", "--create"
    )
    assert result.exit_code == 0, result.output
    # The saved export needs no workspace reads — and no source-agent calls.
    assert ws.knowledge_assistants.calls == []
    assert "POST /api/2.0/genie/spaces" in ws.genie.calls
    assert json.loads(result.stdout)["genie_action"] == "create"


def test_cli_output_file_carries_the_plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = tmp_path / "ka-to-genie.json"
    ws = _ws()
    result = _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--warehouse", "wh-1", "--output", str(out))
    assert result.exit_code == 0, result.output
    written = json.loads(out.read_text())
    assert written["genie_space"]["mode"] == "agent"
    assert written["vector_search_tools"]
    assert any("file_table" in b for b in written["blockers"])


# ---------------------------------------------------------------------------
# CLI — argument errors and the no-genie-space path
# ---------------------------------------------------------------------------


def test_cli_requires_one_of_ka_supervisor_or_from(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, _ws())
    assert result.exit_code != 0
    assert "exactly one" in result.output
    result = _run(monkeypatch, _ws(), "--ka", "a", "--supervisor", "b")
    assert result.exit_code != 0
    assert "exactly one" in result.output
    result = _run(monkeypatch, _ws(), "--from", "x.json", "--ka", "a")
    assert result.exit_code != 0
    assert "not both" in result.output


def test_cli_requires_a_warehouse_when_files_sources_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, _ws(), "--ka", "ka-fixture-1")
    assert result.exit_code != 0
    assert "--warehouse is required" in result.output


def test_cli_index_only_knowledge_assistant_needs_no_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    sources = [
        {
            "name": f"{KA_NAME}/knowledge-sources/ks-index",
            "display_name": "Handbook index",
            "description": None,
            "kind": "index",
            "index_name": "main.default.handbook_idx",
            "text_col": "text",
            "doc_uri_col": "doc_uri",
        }
    ]
    ws = _ws(_export(sources))
    result = _run(monkeypatch, ws, "--ka", "ka-fixture-1", "--create")
    assert result.exit_code == 0, result.output
    assert "no Genie Agent to create" in result.stderr
    assert not ws.genie.create_bodies
    plan = json.loads(result.stdout)
    assert plan["genie_space"] is None
    assert plan["vector_search_tools"][0]["index_name"] == "main.default.handbook_idx"
