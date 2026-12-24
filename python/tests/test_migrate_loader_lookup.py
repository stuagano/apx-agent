"""Tests for the shared by-ref lookup behind the migrate KA/supervisor loaders (#1717).

Each stub accepts exactly one resource name and fails any other get, so a
direct hit (by id or resource name) is distinguishable from the display-name
fallback; every call is recorded so the lookup order is asserted, not assumed.
All fixture data is synthetic; nothing here talks to a workspace.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from databricks.sdk.errors import NotFound

from apx_agent.migrate.ka import _load_ka, _load_supervisor

KA_NAME = "knowledge-assistants/ka-fixture-1"
SUP_NAME = "supervisor-agents/sup-fixture-1"


def _resource(name: str, display_name: str) -> Any:
    return SimpleNamespace(name=name, display_name=display_name)


class _Pair:
    """A get/list accessor pair; ``get`` raises NotFound for any other name."""

    def __init__(self, resource: Any) -> None:
        self._resource = resource
        self.calls: list[str] = []

    def _get(self, name: str) -> Any:
        self.calls.append(f"get {name}")
        if name != self._resource.name:
            raise NotFound(name)
        return self._resource

    def _list(self) -> Any:
        self.calls.append("list")
        return iter([self._resource])


class _KnowledgeAssistants(_Pair):
    get_knowledge_assistant = _Pair._get
    list_knowledge_assistants = _Pair._list


class _SupervisorAgents(_Pair):
    get_supervisor_agent = _Pair._get
    list_supervisor_agents = _Pair._list


def _ws() -> Any:
    return SimpleNamespace(
        knowledge_assistants=_KnowledgeAssistants(_resource(KA_NAME, "Contract answers")),
        supervisor_agents=_SupervisorAgents(_resource(SUP_NAME, "Ops supervisor")),
    )


def test_ka_direct_get_by_id() -> None:
    ws = _ws()
    assert _load_ka(ws, "ka-fixture-1").name == KA_NAME
    # Direct hit: no display-name scan.
    assert ws.knowledge_assistants.calls == [f"get {KA_NAME}"]


def test_ka_direct_get_by_resource_name() -> None:
    ws = _ws()
    assert _load_ka(ws, KA_NAME).name == KA_NAME
    assert ws.knowledge_assistants.calls == [f"get {KA_NAME}"]


def test_ka_display_name_fallback_refetches_by_name() -> None:
    ws = _ws()
    assert _load_ka(ws, "Contract answers").name == KA_NAME
    assert ws.knowledge_assistants.calls == [
        "get knowledge-assistants/Contract answers",
        "list",
        f"get {KA_NAME}",
    ]


def test_ka_no_match_raises_lookup_error() -> None:
    with pytest.raises(LookupError) as exc:
        _load_ka(_ws(), "missing")
    assert str(exc.value) == "No Knowledge Assistant matches 'missing'; pass its id or display name"


def test_supervisor_direct_get_by_id() -> None:
    ws = _ws()
    assert _load_supervisor(ws, "sup-fixture-1").name == SUP_NAME
    # Direct hit: no display-name scan.
    assert ws.supervisor_agents.calls == [f"get {SUP_NAME}"]


def test_supervisor_direct_get_by_resource_name() -> None:
    ws = _ws()
    assert _load_supervisor(ws, SUP_NAME).name == SUP_NAME
    assert ws.supervisor_agents.calls == [f"get {SUP_NAME}"]


def test_supervisor_display_name_fallback_refetches_by_name() -> None:
    ws = _ws()
    assert _load_supervisor(ws, "Ops supervisor").name == SUP_NAME
    assert ws.supervisor_agents.calls == [
        "get supervisor-agents/Ops supervisor",
        "list",
        f"get {SUP_NAME}",
    ]


def test_supervisor_no_match_raises_lookup_error() -> None:
    with pytest.raises(LookupError) as exc:
        _load_supervisor(_ws(), "missing")
    assert str(exc.value) == "No Supervisor Agent matches 'missing'; pass its id or display name"
