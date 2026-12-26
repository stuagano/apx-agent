"""Phase 0 prototype tests for E3b principal threading."""
from __future__ import annotations

from typing import Annotated, Any
from unittest.mock import MagicMock, patch

from fastapi.params import Depends

import pytest

from apx_agent._defaults import _get_principal
from apx_agent._tool import tool


def _make_headers(user_id: str | None = None) -> Any:
    h = MagicMock()
    h.user_id = user_id
    h.token = None
    return h


def _make_ctx(user_id: str | None = None) -> Any:
    from apx_agent._compile import CompileContext
    ws = MagicMock()
    ctx = CompileContext(
        service_ws=None, user_ws=ws, model="test", headers=_make_headers(user_id)
    )
    return ctx


class TestGetPrincipal:
    def test_get_principal_dep_exported(self):
        from apx_agent._defaults import _get_principal, PrincipalDependency
        assert callable(_get_principal)
        import typing
        args = typing.get_args(PrincipalDependency)
        assert any(hasattr(a, "dependency") and a.dependency is _get_principal for a in args)

    def test_dependencies_principal_alias(self):
        from apx_agent._defaults import PrincipalDependency
        from apx_agent import Dependencies
        assert Dependencies.Principal is PrincipalDependency

    def test_make_dep_resolvers_includes_get_principal(self):
        from apx_agent._compile import _make_dep_resolvers
        from apx_agent._defaults import _get_principal
        ctx = _make_ctx(user_id="alice@example.com")
        resolvers = _make_dep_resolvers(ctx)
        assert _get_principal in resolvers
        assert resolvers[_get_principal] == "alice@example.com"

    def test_make_dep_resolvers_none_when_no_headers(self):
        from apx_agent._compile import _make_dep_resolvers
        from apx_agent._defaults import _get_principal
        ctx = _make_ctx(user_id=None)
        ctx.headers = None
        resolvers = _make_dep_resolvers(ctx)
        assert resolvers[_get_principal] is None


class TestPrincipalClosure:
    def _make_principal_tool(self):
        @tool
        def probe(query: str, principal: Annotated[str | None, Depends(_get_principal)]) -> str:
            """Return the principal seen inside the closure."""
            return principal or "NONE"
        return probe

    def test_sync_tool_sees_correct_principal(self):
        from apx_agent._compile import _make_langchain_tool
        probe = self._make_principal_tool()
        lt = _make_langchain_tool(probe, _make_ctx(user_id="alice"))
        assert lt.run({"query": "x"}) == "alice"

    def test_sync_tool_sees_different_principal_per_compile(self):
        from apx_agent._compile import _make_langchain_tool
        probe = self._make_principal_tool()
        lt_alice = _make_langchain_tool(probe, _make_ctx(user_id="alice"))
        lt_bob = _make_langchain_tool(probe, _make_ctx(user_id="bob"))
        assert lt_alice.run({"query": "q"}) == "alice"
        assert lt_bob.run({"query": "q"}) == "bob"

    def test_sync_tool_none_principal_when_header_absent(self):
        from apx_agent._compile import _make_langchain_tool
        probe = self._make_principal_tool()
        lt = _make_langchain_tool(probe, _make_ctx(user_id=None))
        assert lt.run({"query": "q"}) == "NONE"

    def test_async_tool_sees_correct_principal_via_thread_hop(self):
        """CRITICAL gate test: async tool compiled with carol — the
        ThreadPoolExecutor path must NOT lose the principal."""
        from apx_agent._compile import _make_langchain_tool

        @tool
        async def async_probe(query: str, principal: Annotated[str | None, Depends(_get_principal)]) -> str:
            """Async — wrapped via ThreadPoolExecutor."""
            return principal or "NONE"

        lt = _make_langchain_tool(async_probe, _make_ctx(user_id="carol"))
        result = lt.run({"query": "q"})
        assert result == "carol", (
            f"Principal lost across async→sync thread hop: got {result!r}. "
            "Dependencies.Principal mechanism is broken — GATE FAILS."
        )


# ---------------------------------------------------------------------------
# Task 0.3 — Cross-principal isolation (MANDATORY gate)
# ---------------------------------------------------------------------------
from apx_agent._memory import InMemoryMemoryStore, RecallOptions
from apx_agent._memory_tools import make_memory_tools, NO_PRINCIPAL


class TestCrossPrincipalIsolation:
    def _find_tool(self, tools: list, name: str):
        for t in tools:
            if getattr(t, "__name__", None) == name or (hasattr(t, "name") and t.name == name):
                return t
        raise KeyError(f"Tool {name!r} not found")

    def test_principal_a_cannot_recall_bs_memory(self):
        store = InMemoryMemoryStore()
        tools_a = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        tools_b = make_memory_tools(store=store, principal_id_resolver=lambda: "bob")
        remember_a = self._find_tool(tools_a, "remember")
        recall_b = self._find_tool(tools_b, "recall")
        remember_a(content="alice secret")
        result = recall_b(query="alice secret")
        assert "alice secret" not in result

    def test_principal_b_cannot_recall_as_memory(self):
        store = InMemoryMemoryStore()
        tools_a = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        tools_b = make_memory_tools(store=store, principal_id_resolver=lambda: "bob")
        remember_b = self._find_tool(tools_b, "remember")
        recall_a = self._find_tool(tools_a, "recall")
        remember_b(content="bob secret")
        result = recall_a(query="bob secret")
        assert "bob secret" not in result

    def test_principal_can_recall_own_memory(self):
        store = InMemoryMemoryStore()
        tools = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        remember = self._find_tool(tools, "remember")
        recall = self._find_tool(tools, "recall")
        remember(content="alice own")
        result = recall(query="alice own")
        assert "alice own" in result

    def test_no_principal_returns_no_principal_sentinel(self):
        store = InMemoryMemoryStore()
        tools_a = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        self._find_tool(tools_a, "remember")(content="alice data")
        tools_none = make_memory_tools(store=store)
        recall_none = self._find_tool(tools_none, "recall")
        remember_none = self._find_tool(tools_none, "remember")
        assert NO_PRINCIPAL in recall_none(query="alice data")
        assert NO_PRINCIPAL in remember_none(content="anonymous write")

    def test_no_principal_write_does_not_pollute_alice_namespace(self):
        store = InMemoryMemoryStore()
        tools_none = make_memory_tools(store=store)
        self._find_tool(tools_none, "remember")(content="leaked write")
        tools_a = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        result = self._find_tool(tools_a, "recall")(query="leaked write")
        assert "leaked write" not in result

    def test_dep_principal_path_isolation(self):
        """Config path: tools with a Depends(_get_principal) dep param isolate
        correctly end-to-end through the compile machinery — A's memory invisible to B."""
        from apx_agent._compile import _make_langchain_tool
        # _get_principal, Annotated, Depends, tool are MODULE-LEVEL imports (see top of file)

        store = InMemoryMemoryStore()

        @tool
        def dep_remember(content: str, principal: Annotated[str | None, Depends(_get_principal)]) -> str:
            """Remember with dep-resolved principal."""
            if not principal:
                return NO_PRINCIPAL
            store.add({"principal_id": principal, "content": content})
            return "stored"

        @tool
        def dep_recall(query: str, principal: Annotated[str | None, Depends(_get_principal)]) -> str:
            """Recall with dep-resolved principal."""
            if not principal:
                return NO_PRINCIPAL
            results = store.recall(RecallOptions(principal_id=principal, query=query))
            return " | ".join(r.memory.content for r in results) or "none"

        lt_remember_alice = _make_langchain_tool(dep_remember, _make_ctx("alice"))
        lt_recall_alice = _make_langchain_tool(dep_recall, _make_ctx("alice"))
        lt_recall_bob = _make_langchain_tool(dep_recall, _make_ctx("bob"))

        lt_remember_alice.run({"content": "alice dep memory"})
        alice_result = lt_recall_alice.run({"query": "dep memory"})
        bob_result = lt_recall_bob.run({"query": "dep memory"})
        assert "alice dep memory" in alice_result, (
            f"Alice's own dep-path memory invisible to her: {alice_result!r}. "
            "GATE FAILS — dep-principal mechanism broken."
        )
        assert "alice dep memory" not in bob_result, (
            f"Alice's dep-path memory visible to Bob: {bob_result!r}. "
            "GATE FAILS — dep-principal isolation broken."
        )


# ---------------------------------------------------------------------------
# Task 1.4 — attach_declared_memory + resolve_session_store
# ---------------------------------------------------------------------------
import textwrap  # noqa: E402
import pytest  # noqa: E402

from unittest.mock import patch  # noqa: E402

from apx_agent import Agent  # noqa: E402
from apx_agent._models import AgentConfig, MemoryBackendConfig, SessionBackendConfig  # noqa: E402


class TestAttachDeclaredMemory:
    def _minimal_config(self, **kw) -> AgentConfig:
        return AgentConfig(name="t", memory=MemoryBackendConfig(**kw))

    def test_inmemory_type_attaches_recall_remember_forget(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory")
        attach_declared_memory(agent, cfg, ws=None)
        names = {fn.__name__ for fn in agent._tool_fns}
        assert "recall" in names
        assert "remember" in names
        assert "forget" in names

    def test_tools_appear_in_collect_tools_after_attach(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory")
        attach_declared_memory(agent, cfg, ws=None)
        tool_names = {t.name for t in agent.collect_tools()}
        assert "recall" in tool_names

    def test_idempotent_double_attach(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory")
        attach_declared_memory(agent, cfg, ws=None)
        attach_declared_memory(agent, cfg, ws=None)
        # Must not double-register: only one recall
        names = [fn.__name__ for fn in agent._tool_fns if fn.__name__ == "recall"]
        assert len(names) == 1

    def test_code_wired_recall_wins_over_declared(self, caplog):
        from apx_agent._memory_wiring import attach_declared_memory
        from apx_agent._memory_tools import make_memory_tools

        store = InMemoryMemoryStore()
        code_tools = make_memory_tools(store=store, principal_id_resolver=lambda: "alice")
        agent = Agent(tools=code_tools)

        import logging
        with caplog.at_level(logging.WARNING):
            cfg = self._minimal_config(type="inmemory")
            attach_declared_memory(agent, cfg, ws=None)

        # Code-wired recall kept; declared recall skipped; a warning was issued.
        names = [fn.__name__ for fn in agent._tool_fns if fn.__name__ == "recall"]
        assert len(names) == 1
        assert "recall" in caplog.text or "keeping" in caplog.text.lower()

    def test_tool_prefix_applied(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory", tool_prefix="mem_")
        attach_declared_memory(agent, cfg, ws=None)
        names = {fn.__name__ for fn in agent._tool_fns}
        assert "mem_recall" in names
        assert "recall" not in names

    def test_include_subset(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory", include=["recall"])
        attach_declared_memory(agent, cfg, ws=None)
        names = {fn.__name__ for fn in agent._tool_fns}
        assert "recall" in names
        assert "remember" not in names

    def test_no_memory_config_is_noop(self):
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = AgentConfig(name="t")  # no memory
        attach_declared_memory(agent, cfg, ws=None)
        assert agent._tool_fns == []

    def test_failed_build_marks_degraded_regardless_of_type(self):
        """Claim-vs-reality: a declared memory that yields no store must set the
        _apx_memory_degraded sentinel so /readyz reports it honestly — for ANY
        backend type, not just delta/lakebase. Otherwise /readyz would claim
        memory="ok" with no store attached.
        """
        from apx_agent._memory_wiring import attach_declared_memory

        agent = Agent(tools=[])
        cfg = self._minimal_config(type="inmemory")  # a type the old guard didn't cover
        with patch("apx_agent._memory_wiring._build_memory_store", return_value=None):
            attach_declared_memory(agent, cfg, ws=None)

        # Reality: no memory tools were attached...
        assert "recall" not in {fn.__name__ for fn in agent._tool_fns}
        # ...so the claim must be "degraded", never silently "ok".
        assert hasattr(agent, "_apx_memory_degraded") and agent._apx_memory_degraded

    def test_lakebase_type_requires_ws_or_warns(self, caplog):
        """lakebase with ws=None logs a warning and skips (no crash)."""
        from apx_agent._memory_wiring import attach_declared_memory
        import logging

        agent = Agent(tools=[])
        cfg = self._minimal_config(
            type="lakebase",
            host="h.example",
            database="db",
            embedding_model="bge",
            embedding_dim=4,
        )
        with caplog.at_level(logging.WARNING):
            attach_declared_memory(agent, cfg, ws=None)

        # With ws=None, lakebase must skip and warn (not crash).
        assert agent._tool_fns == []
        assert "ws" in caplog.text.lower() or "lakebase" in caplog.text.lower() or "skip" in caplog.text.lower()

    def test_lakebase_missing_field_with_ws_warns_and_skips(self, caplog):
        """ws IS set but a required field is missing → build failed (not 'requires ws')."""
        from apx_agent._memory_wiring import attach_declared_memory
        import logging

        agent = Agent(tools=[])
        # ws IS provided, but host is missing → _build_memory_store raises ValueError
        cfg = self._minimal_config(
            type="lakebase", database="db", embedding_model="bge", embedding_dim=4
        )  # no host
        with caplog.at_level(logging.WARNING):
            attach_declared_memory(agent, cfg, ws=MagicMock())
        assert agent._tool_fns == []  # skipped, no crash
        assert "build failed" in caplog.text.lower() or "host" in caplog.text.lower()
        # and NOT the misleading ws=None message (ws was provided):
        assert "ws=None at this point" not in caplog.text


# ---------------------------------------------------------------------------
# Task 1.6 — Spec §6 MANDATORY end-to-end isolation through the
#             config-declared finalize_agent path
# ---------------------------------------------------------------------------


class TestEndToEndIsolation:
    """Spec §6 MANDATORY isolation — through the config-declared finalize_agent path."""

    @pytest.fixture
    def agent_with_memory(self, tmp_path):
        from apx_agent import Agent, AgentConfig
        from apx_agent._wiring import finalize_agent
        cfg = AgentConfig.model_validate({
            "name": "isolation-test",
            "model": "databricks-meta-llama-3-3-70b-instruct",
            "memory": {"type": "inmemory"},
        })
        agent = Agent(tools=[])
        finalize_agent(agent, cfg, ws=None)
        names = {fn.__name__ for fn in agent._tool_fns}
        assert "recall" in names and "remember" in names
        return agent

    def test_config_memory_isolates_alice_from_bob_end_to_end(self, agent_with_memory):
        from apx_agent._compile import _make_langchain_tool, CompileContext

        def _ctx(user_id: str):
            ws = MagicMock()
            headers = MagicMock()
            headers.user_id = user_id
            headers.token = None
            return CompileContext(
                service_ws=None, user_ws=ws, model="m", headers=headers
            )

        agent = agent_with_memory
        recall_fn = next(fn for fn in agent._tool_fns if fn.__name__ == "recall")
        remember_fn = next(fn for fn in agent._tool_fns if fn.__name__ == "remember")

        lt_remember_alice = _make_langchain_tool(remember_fn, _ctx("alice"))
        lt_recall_alice = _make_langchain_tool(recall_fn, _ctx("alice"))
        lt_recall_bob = _make_langchain_tool(recall_fn, _ctx("bob"))

        lt_remember_alice.run({"content": "alice e2e memory"})
        alice_result = lt_recall_alice.run({"query": "e2e memory"})
        bob_result = lt_recall_bob.run({"query": "e2e memory"})

        assert "alice e2e memory" in alice_result, "Alice must recall her own memory end-to-end"
        assert "alice e2e memory" not in bob_result, (
            "Bob must NOT see Alice's memory — isolation breach in the config-declared "
            "_use_dep_principal path"
        )


# ---------------------------------------------------------------------------
# Task 1.8 — REAL-SEAM isolation test: custom_inputs.user_id → predict →
#             compile_to_langgraph(headers=) → _get_principal → memory
# ---------------------------------------------------------------------------
#
# This test guards the model-serving seam where identity comes from
# custom_inputs["user_id"], NOT a hand-built CompileContext(headers=MagicMock).
# It MUST fail on current code (predict omits headers= → principal=None → memory
# never stores/recalls).  After the fix it MUST pass.
#
# Strategy: spy on compile_to_langgraph and capture the kwargs predict passes.
# Return a minimal fake graph so predict runs to completion without a live LLM.
# Confirm (a) headers kwarg is present and (b) headers.user_id matches the
# custom_inputs value.  This directly covers the broken seam.

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")


class TestPredictSeamPrincipalThreading:
    """CRITICAL regression guard: predict must thread custom_inputs.user_id as
    headers= into compile_to_langgraph so config-declared memory tools get a
    non-None principal at request time.

    Fails-before: predict passes no headers kwarg → captured headers is None.
    Passes-after: predict builds DatabricksAppsHeaders(user_id="alice") and
    passes it through.
    """

    def _make_fake_graph(self):
        from langchain_core.messages import AIMessage
        graph = MagicMock(name="fake_graph")

        def _invoke(state):
            return {"messages": [*state["messages"], AIMessage(content="ok")]}

        def _stream(state, stream_mode="updates", subgraphs=False):
            # With subgraphs=True (#1450) and multi-mode streaming (#1468) the
            # real graph yields (namespace, mode, chunk).
            yield ((), "updates", {"node": {"messages": [AIMessage(content="ok")]}})

        graph.invoke.side_effect = _invoke
        graph.stream.side_effect = _stream
        return graph

    def test_predict_threads_user_id_as_headers_into_compile(self, tmp_path):
        """SEAM TEST: custom_inputs['user_id'] must reach compile_to_langgraph
        as headers=<DatabricksAppsHeaders with user_id set>.

        FAILS-BEFORE the fix (captured_headers is None → seam is broken).
        PASSES-AFTER the fix (captured_headers.user_id == 'alice').
        """
        from mlflow.types.agent import ChatAgentMessage
        from apx_agent import Agent, AgentConfig, chat_agent_for
        from apx_agent._wiring import finalize_agent

        cfg = AgentConfig.model_validate({"name": "seam-test", "model": "ep", "memory": {"type": "inmemory"}})
        agent = Agent(tools=[])
        finalize_agent(agent, cfg, ws=None)
        wrapped = chat_agent_for(agent, model="ep")
        fake_graph = self._make_fake_graph()

        captured: dict[str, Any] = {}
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")

        def _spy_compile(agent_arg, *, ws, service_ws, model, headers=None, steering=None):
            captured["ws"] = ws
            captured["service_ws"] = service_ws
            captured["headers"] = headers
            return fake_graph

        with patch(
            "apx_agent._defaults._make_workspace_client",
            side_effect=[user_ws, service_ws],
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            side_effect=_spy_compile,
        ):
            wrapped.predict(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")],
                custom_inputs={"user_id": "alice"},
            )

        headers = captured.get("headers")
        assert headers is not None, (
            "SEAM BROKEN: predict did not pass headers= to compile_to_langgraph. "
            "Memory tools will always get principal=None in production. "
            "Fix: build DatabricksAppsHeaders from obo and pass headers= to compile."
        )
        assert captured["ws"] is user_ws
        assert captured["service_ws"] is service_ws
        assert captured["ws"] is not captured["service_ws"]
        assert headers.user_id == "alice", (
            f"headers.user_id should be 'alice' (from custom_inputs) but got {headers.user_id!r}"
        )

    def test_predict_stream_threads_user_id_as_headers_into_compile(self, tmp_path):
        """Same seam guard for predict_stream."""
        from mlflow.types.agent import ChatAgentMessage
        from apx_agent import Agent, AgentConfig, chat_agent_for
        from apx_agent._wiring import finalize_agent

        cfg = AgentConfig.model_validate({"name": "seam-test-stream", "model": "ep", "memory": {"type": "inmemory"}})
        agent = Agent(tools=[])
        finalize_agent(agent, cfg, ws=None)
        wrapped = chat_agent_for(agent, model="ep")
        fake_graph = self._make_fake_graph()

        captured: dict[str, Any] = {}
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")

        def _spy_compile(agent_arg, *, ws, service_ws, model, headers=None, steering=None):
            captured["ws"] = ws
            captured["service_ws"] = service_ws
            captured["headers"] = headers
            return fake_graph

        with patch(
            "apx_agent._defaults._make_workspace_client",
            side_effect=[user_ws, service_ws],
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            side_effect=_spy_compile,
        ):
            list(wrapped.predict_stream(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")],
                custom_inputs={"user_id": "alice"},
            ))

        headers = captured.get("headers")
        assert headers is not None, (
            "SEAM BROKEN (stream): predict_stream did not pass headers= to compile_to_langgraph. "
            "Fix: mirror the predict fix in predict_stream."
        )
        assert captured["ws"] is user_ws
        assert captured["service_ws"] is service_ws
        assert captured["ws"] is not captured["service_ws"]
        assert headers.user_id == "alice", (
            f"predict_stream: headers.user_id should be 'alice' but got {headers.user_id!r}"
        )

    def test_predict_headers_none_when_no_user_id(self, tmp_path):
        """When custom_inputs has no user_id, headers= must be None (not an all-None
        DatabricksAppsHeaders that would change existing tools' None check)."""
        from mlflow.types.agent import ChatAgentMessage
        from apx_agent import Agent, AgentConfig, chat_agent_for
        from apx_agent._wiring import finalize_agent

        cfg = AgentConfig(name="no-uid", model="ep")
        agent = Agent(tools=[])
        finalize_agent(agent, cfg, ws=None)
        wrapped = chat_agent_for(agent, model="ep")
        fake_graph = self._make_fake_graph()

        captured: dict[str, Any] = {}
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")

        def _spy_compile(agent_arg, *, ws, service_ws, model, headers=None, steering=None):
            captured["ws"] = ws
            captured["service_ws"] = service_ws
            captured["headers"] = headers
            return fake_graph

        with patch(
            "apx_agent._defaults._make_workspace_client",
            side_effect=[user_ws, service_ws],
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            side_effect=_spy_compile,
        ):
            wrapped.predict(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")],
                custom_inputs=None,
            )

        # With no user_id, headers should be None (principal stays None = NO_PRINCIPAL)
        assert captured.get("headers") is None, (
            "No user_id in custom_inputs → headers must be None to preserve "
            "the existing null-principal behavior"
        )
        assert captured["ws"] is user_ws
        assert captured["service_ws"] is service_ws
        assert captured["ws"] is not captured["service_ws"]


class TestAgentCarriedConfig:
    def _agent(self):
        # Minimal leaf agent with the registration hooks attach_declared_memory needs.
        from apx_agent import Agent
        return Agent(instructions="x", tools=[])

    def test_attach_uses_agent_memory_config_when_no_block(self):
        from apx_agent._memory_wiring import attach_declared_memory
        from apx_agent._models import AgentConfig, MemoryBackendConfig
        agent = self._agent()
        agent.memory_config = MemoryBackendConfig(type="inmemory")  # carried
        cfg = AgentConfig(name="c", description="d")                # no memory block
        attach_declared_memory(agent, cfg, ws=None)
        names = {getattr(fn, "__name__", "") for fn in agent._tool_fns}
        assert any("recall" in n or "remember" in n for n in names)

    def test_explicit_block_overrides_agent_config(self):
        from apx_agent._memory_wiring import attach_declared_memory
        from apx_agent._models import AgentConfig, MemoryBackendConfig
        agent = self._agent()
        agent.memory_config = MemoryBackendConfig(type="lakebase")  # carried (would need ws)
        cfg = AgentConfig(name="c", target="responses_agent", description="d",
                          memory=MemoryBackendConfig(type="inmemory"))  # explicit wins
        attach_declared_memory(agent, cfg, ws=None)
        names = {getattr(fn, "__name__", "") for fn in agent._tool_fns}
        assert any("recall" in n or "remember" in n for n in names)  # inmemory built (no ws needed)


class TestLocalDevPrincipal:
    """Local ``apx-agent run`` has no OBO ``X-Forwarded-User`` header, so memory tools
    would have no principal and recall/remember would no-op. Resolve a default
    principal from the Databricks CLI profile identity (``ws.current_user``) when
    NOT in a deployed App, so memory works in the dev loop. Deployed: returns
    None (the per-request OBO principal wins)."""

    def test_resolves_profile_user_locally(self, monkeypatch):
        import apx_agent._obo as obo, apx_agent._memory_wiring as mw
        from types import SimpleNamespace
        monkeypatch.setattr(obo, "_in_databricks_app", lambda: False)
        ws = SimpleNamespace(current_user=SimpleNamespace(
            me=lambda: SimpleNamespace(user_name="me@corp.com")))
        assert mw._resolve_default_principal(ws) == "me@corp.com"

    def test_none_in_databricks_app(self, monkeypatch):
        import apx_agent._obo as obo, apx_agent._memory_wiring as mw
        from types import SimpleNamespace
        monkeypatch.setattr(obo, "_in_databricks_app", lambda: True)
        ws = SimpleNamespace(current_user=SimpleNamespace(
            me=lambda: SimpleNamespace(user_name="sp")))
        assert mw._resolve_default_principal(ws) is None

    def test_none_without_ws(self, monkeypatch):
        import apx_agent._obo as obo, apx_agent._memory_wiring as mw
        monkeypatch.setattr(obo, "_in_databricks_app", lambda: False)
        assert mw._resolve_default_principal(None) is None

    def test_attach_passes_default_principal(self, monkeypatch):
        import apx_agent._obo as obo, apx_agent._memory_wiring as mw
        import apx_agent._memory_tools as mt
        from apx_agent import Agent
        from apx_agent._models import AgentConfig, MemoryBackendConfig
        from types import SimpleNamespace
        monkeypatch.setattr(obo, "_in_databricks_app", lambda: False)
        captured: dict = {}
        monkeypatch.setattr(mt, "make_memory_tools",
                            lambda **kw: captured.update(kw) or [])
        agent = Agent(instructions="x", tools=[])
        cfg = AgentConfig(name="c", target="responses_agent", description="d",
                          memory=MemoryBackendConfig(type="inmemory"))
        ws = SimpleNamespace(current_user=SimpleNamespace(
            me=lambda: SimpleNamespace(user_name="me@corp.com")))
        mw.attach_declared_memory(agent, cfg, ws=ws)
        assert captured.get("default_principal_id") == "me@corp.com"


# ---------------------------------------------------------------------------
# Managed Agent Memory backend (_build_memory_store type="managed")
# ---------------------------------------------------------------------------


class TestBuildManagedStore:
    @pytest.fixture(autouse=True)
    def _reset_principal_ctx(self) -> Any:
        from apx_agent._memory_tools import _PRINCIPAL_CTX

        tok = _PRINCIPAL_CTX.set("")
        yield
        _PRINCIPAL_CTX.reset(tok)

    def _ws(self) -> Any:
        ws = MagicMock()
        ws.current_user.me.return_value.user_name = "me@corp.com"
        ws.api_client.do.return_value = {"name": "memory-stores/agent-memory", "display_name": "agent-memory"}
        return ws

    def test_builds_managed_store_with_store_name_and_api(self) -> None:
        from apx_agent._memory_wiring import _build_memory_store
        from apx_agent._memory_managed import ManagedMemoryStore
        from apx_agent._models import MemoryBackendConfig

        cfg = MemoryBackendConfig(type="managed", store_name="agent-memory")
        store = _build_memory_store(cfg, self._ws())
        assert isinstance(store, ManagedMemoryStore)
        assert store._store == "agent-memory"

    def test_returns_none_without_ws(self) -> None:
        from apx_agent._memory_wiring import _build_memory_store
        from apx_agent._models import MemoryBackendConfig

        cfg = MemoryBackendConfig(type="managed", store_name="agent-memory")
        assert _build_memory_store(cfg, None) is None

    def test_missing_store_name_raises(self) -> None:
        from apx_agent._memory_wiring import _build_memory_store
        from apx_agent._models import MemoryBackendConfig

        cfg = MemoryBackendConfig(type="managed")
        with pytest.raises(ValueError, match="store_name"):
            _build_memory_store(cfg, self._ws())

    def test_scope_resolver_reads_forget_published_principal(self) -> None:
        # The id-only delete resolves scope from the per-request principal the
        # forget tool publishes — never from the model-supplied id.
        from apx_agent._memory_wiring import _build_memory_store
        from apx_agent._memory_tools import _PRINCIPAL_CTX
        from apx_agent._models import MemoryBackendConfig

        cfg = MemoryBackendConfig(type="managed", store_name="agent-memory")
        ws = self._ws()
        ws.api_client.do.side_effect = [
            {"name": "memory-stores/agent-memory", "display_name": "agent-memory"},
            {"name": "memory-stores/agent-memory/entries/entry-1", "actor_id": "alice",
             "path": "/memories/prefs/one", "content": "tea"},
            {},
        ]
        store = _build_memory_store(cfg, ws)
        token = _PRINCIPAL_CTX.set("alice")
        try:
            assert store.delete("entry-1")
        finally:
            _PRINCIPAL_CTX.reset(token)
        assert ws.api_client.do.call_args.args == (
            "DELETE", "/api/2.0/agents/memory-stores/agent-memory/entries/entry-1"
        )
        assert store._trusted_scope() == "me@corp.com"

    def test_delete_falls_back_to_default_principal(self) -> None:
        # No published principal → the local CLI identity (default) is used.
        from apx_agent._memory_wiring import _build_memory_store
        from apx_agent._models import MemoryBackendConfig

        cfg = MemoryBackendConfig(type="managed", store_name="agent-memory")
        ws = self._ws()
        ws.api_client.do.side_effect = [
            {"name": "memory-stores/agent-memory", "display_name": "agent-memory"},
            {"name": "memory-stores/agent-memory/entries/entry-1", "actor_id": "me@corp.com",
             "path": "/memories/prefs/one", "content": "tea"},
            {},
        ]
        store = _build_memory_store(cfg, ws)
        assert store.delete("entry-1")
        assert ws.api_client.do.call_args.args[0] == "DELETE"

    def test_attach_missing_store_marks_degraded_no_tools(self) -> None:
        # Boot probe: an un-provisioned managed store fails LOUD (degraded),
        # never silently no-ops at recall time.
        from apx_agent import Agent
        from apx_agent._memory_wiring import attach_declared_memory
        from apx_agent._models import AgentConfig, MemoryBackendConfig

        agent = Agent(tools=[])
        cfg = AgentConfig(
            name="t", memory=MemoryBackendConfig(type="managed", store_name="agent-memory")
        )
        ws = self._ws()
        ws.api_client.do.side_effect = RuntimeError("404")  # store_exists → False
        attach_declared_memory(agent, cfg, ws=ws)
        assert agent._tool_fns == []
        degraded = vars(agent).get("_apx_memory_degraded")
        assert degraded and "not reachable" in degraded

    def test_attach_present_store_wires_tools(self) -> None:
        from apx_agent import Agent
        from apx_agent._memory_wiring import attach_declared_memory
        from apx_agent._models import AgentConfig, MemoryBackendConfig

        agent = Agent(tools=[])
        cfg = AgentConfig(
            name="t", memory=MemoryBackendConfig(type="managed", store_name="agent-memory")
        )
        ws = self._ws()
        ws.api_client.do.return_value = {"name": "memory-stores/agent-memory", "display_name": "agent-memory"}
        attach_declared_memory(agent, cfg, ws=ws)
        names = {fn.__name__ for fn in agent._tool_fns}
        assert {"recall", "remember", "forget"} <= names
        assert not vars(agent).get("_apx_memory_degraded")


class TestBestEffortShutdownCleanup:
    """Shared `_best_effort_attr_cleanup` behind close_checkpointer / dispose_store_engine."""

    def test_no_owner_is_noop(self) -> None:
        from apx_agent._memory_wiring import close_checkpointer, dispose_store_engine

        close_checkpointer(None)
        dispose_store_engine(None)

    def test_missing_attribute_is_noop(self) -> None:
        from types import SimpleNamespace

        from apx_agent._memory_wiring import close_checkpointer, dispose_store_engine

        close_checkpointer(SimpleNamespace())  # no .conn
        dispose_store_engine(SimpleNamespace())  # no .engine

    def test_none_attribute_is_noop(self) -> None:
        from types import SimpleNamespace

        from apx_agent._memory_wiring import close_checkpointer, dispose_store_engine

        close_checkpointer(SimpleNamespace(conn=None))
        dispose_store_engine(SimpleNamespace(engine=None))

    def test_successful_close(self) -> None:
        from types import SimpleNamespace

        from apx_agent._memory_wiring import close_checkpointer

        pool = MagicMock()
        close_checkpointer(SimpleNamespace(conn=pool))
        pool.close.assert_called_once_with()

    def test_successful_dispose(self) -> None:
        from types import SimpleNamespace

        from apx_agent._memory_wiring import dispose_store_engine

        engine = MagicMock()
        dispose_store_engine(SimpleNamespace(engine=engine))
        engine.dispose.assert_called_once_with()

    def test_close_raising_is_swallowed_and_logged(self, caplog) -> None:
        import logging
        from types import SimpleNamespace

        from apx_agent._memory_wiring import close_checkpointer, dispose_store_engine

        pool = MagicMock()
        pool.close.side_effect = RuntimeError("boom")
        engine = MagicMock()
        engine.dispose.side_effect = RuntimeError("boom")
        with caplog.at_level(logging.DEBUG):
            close_checkpointer(SimpleNamespace(conn=pool))
            dispose_store_engine(SimpleNamespace(engine=engine))
        records = [r for r in caplog.records if r.exc_info]
        assert "Checkpointer pool close failed on shutdown" in caplog.text
        assert "Store engine dispose failed on shutdown" in caplog.text
        assert len(records) == 2

    def test_attribute_without_the_method_is_noop(self) -> None:
        from types import SimpleNamespace

        from apx_agent._memory_wiring import close_checkpointer, dispose_store_engine

        close_checkpointer(SimpleNamespace(conn=object()))  # .conn without .close
        dispose_store_engine(SimpleNamespace(engine=object()))  # .engine without .dispose


class TestLakebaseVectorStoreShared:
    """#1755: the engine/embedding-fn/store pipeline is defined once.

    The memory and example builders keep their own validation, warning and
    fail-open behavior; both route through _build_lakebase_vector_store with
    their own store class and default table.
    """

    def test_helper_builds_engine_embedding_and_store(self):
        from apx_agent._memory_wiring import _build_lakebase_vector_store

        cfg = MemoryBackendConfig(
            type="lakebase",
            host="h.example",
            database="db",
            embedding_model="bge",
            embedding_dim=4,
            table_name="custom",
            auto_create=False,
            ensure_extension=False,
        )
        ws, engine, embed_fn, sentinel = (
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
        )
        fake_cls = MagicMock(return_value=sentinel)
        with (
            patch(
                "apx_agent._lakebase_engine.build_lakebase_engine",
                return_value=engine,
            ) as m_engine,
            patch(
                "apx_agent._embeddings.make_embedding_fn",
                return_value=embed_fn,
            ) as m_embed,
        ):
            got = _build_lakebase_vector_store(
                ws, cfg, "h.example", fake_cls, "apx_memories"
            )

        assert got is sentinel
        m_engine.assert_called_once_with(ws=ws, database="db", host="h.example")
        m_embed.assert_called_once_with(ws, "bge")
        fake_cls.assert_called_once_with(
            engine=engine,
            embedding_fn=embed_fn,
            embedding_dim=4,
            table_name="custom",
            auto_create=False,
            ensure_extension=False,
        )

    def test_helper_defaults_table_name(self):
        from apx_agent._memory_wiring import _build_lakebase_vector_store

        cfg = MemoryBackendConfig(
            type="lakebase",
            host="h.example",
            database="db",
            embedding_model="bge",
            embedding_dim=4,
        )
        fake_cls = MagicMock()
        with (
            patch("apx_agent._lakebase_engine.build_lakebase_engine"),
            patch("apx_agent._embeddings.make_embedding_fn"),
        ):
            _build_lakebase_vector_store(
                MagicMock(), cfg, "h.example", fake_cls, "apx_examples"
            )
        assert fake_cls.call_args.kwargs["table_name"] == "apx_examples"

    def test_memory_and_example_both_route_through_helper(self):
        from apx_agent import _memory_wiring as mw
        from apx_agent._models import ExampleBackendConfig

        sentinel = MagicMock()
        with patch(
            "apx_agent._memory_wiring._build_lakebase_vector_store",
            return_value=sentinel,
        ) as m_helper:
            mem_cfg = MemoryBackendConfig(
                type="lakebase",
                host="h.example",
                database="db",
                embedding_model="bge",
                embedding_dim=4,
            )
            ex_cfg = ExampleBackendConfig(
                type="lakebase",
                host="h.example",
                database="db",
                embedding_model="bge",
                embedding_dim=4,
            )
            assert mw._build_memory_store(mem_cfg, MagicMock()) is sentinel
            assert mw._build_example_store(ex_cfg, MagicMock()) is sentinel

        assert m_helper.call_count == 2
        from apx_agent._example_lakebase import LakebaseExampleStore
        from apx_agent._memory_lakebase import LakebaseMemoryStore

        mem_args, ex_args = m_helper.call_args_list
        assert mem_args.args[3] is LakebaseMemoryStore
        assert mem_args.args[4] == "apx_memories"
        assert ex_args.args[3] is LakebaseExampleStore
        assert ex_args.args[4] == "apx_examples"

    def test_memory_fails_open_on_unset_env_var_host(self, monkeypatch):
        from apx_agent import _memory_wiring as mw

        monkeypatch.delenv("APX_TEST_UNSET_LAKEBASE_HOST", raising=False)
        cfg = MemoryBackendConfig(
            type="lakebase",
            host="${APX_TEST_UNSET_LAKEBASE_HOST}",
            database="db",
            embedding_model="bge",
            embedding_dim=4,
        )
        assert mw._build_memory_store(cfg, MagicMock()) is None

    def test_example_raises_on_unset_env_var_host(self, monkeypatch):
        from apx_agent import _memory_wiring as mw
        from apx_agent._models import ExampleBackendConfig

        monkeypatch.delenv("APX_TEST_UNSET_LAKEBASE_HOST", raising=False)
        cfg = ExampleBackendConfig(
            type="lakebase",
            host="${APX_TEST_UNSET_LAKEBASE_HOST}",
            database="db",
            embedding_model="bge",
            embedding_dim=4,
        )
        with pytest.raises(ValueError, match="requires host"):
            mw._build_example_store(cfg, MagicMock())

    def test_example_keeps_combined_validation_errors(self):
        from apx_agent import _memory_wiring as mw
        from apx_agent._models import ExampleBackendConfig

        cfg = ExampleBackendConfig(
            type="lakebase", embedding_model="bge"  # no host, no database, no dim
        )
        with pytest.raises(ValueError, match="host.*and database"):
            mw._build_example_store(cfg, MagicMock())
        cfg2 = ExampleBackendConfig(type="lakebase", host="h.example", database="db")
        with pytest.raises(ValueError, match="embedding_model and embedding_dim"):
            mw._build_example_store(cfg2, MagicMock())

    def test_memory_keeps_separate_validation_errors(self):
        from apx_agent import _memory_wiring as mw

        with pytest.raises(ValueError, match="requires host"):
            mw._build_memory_store(
                MemoryBackendConfig(
                    type="lakebase", database="db", embedding_model="bge", embedding_dim=4
                ),
                MagicMock(),
            )
        with pytest.raises(ValueError, match="requires database"):
            mw._build_memory_store(
                MemoryBackendConfig(
                    type="lakebase", host="h.example", embedding_model="bge", embedding_dim=4
                ),
                MagicMock(),
            )
        with pytest.raises(ValueError, match="requires embedding_model"):
            mw._build_memory_store(
                MemoryBackendConfig(
                    type="lakebase", host="h.example", database="db", embedding_dim=4
                ),
                MagicMock(),
            )
        with pytest.raises(ValueError, match="requires embedding_dim"):
            mw._build_memory_store(
                MemoryBackendConfig(
                    type="lakebase", host="h.example", database="db", embedding_model="bge"
                ),
                MagicMock(),
            )
