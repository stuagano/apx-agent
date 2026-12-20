"""Tests for ``apx_agent._llm`` — the provider-compat factory."""

from __future__ import annotations

import pytest

# These imports require databricks-langchain to be installed; if it's not,
# the factory itself can't be exercised.
pytest.importorskip("databricks_langchain")

from databricks_langchain import ChatDatabricks  # noqa: E402

from apx_agent import ChatDatabricksGptReasoning, get_llm  # noqa: E402
from apx_agent._llm import GPT_REASONING_PREFIXES  # noqa: E402


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def test_claude_returns_plain_chat_databricks():
    llm = get_llm("databricks-claude-sonnet-4-6")
    assert isinstance(llm, ChatDatabricks)
    # Plain ChatDatabricks, NOT the reasoning subclass.
    assert type(llm).__name__ == "ChatDatabricks"
    assert llm.use_ai_gateway is True


def test_llama_returns_plain_chat_databricks():
    llm = get_llm("databricks-meta-llama-3-3-70b-instruct")
    assert type(llm).__name__ == "ChatDatabricks"
    assert llm.use_ai_gateway is True
    assert llm.model == "system.ai.meta-llama-3-3-70b-instruct"


def test_gemini_returns_plain_chat_databricks():
    llm = get_llm("databricks-gemini-2-5-flash")
    assert type(llm).__name__ == "ChatDatabricks"
    assert llm.use_ai_gateway is True


def test_gpt_5_returns_reasoning_subclass():
    llm = get_llm("databricks-gpt-5-mini")
    # Subclass of ChatDatabricks, named ChatDatabricksGptReasoning.
    assert isinstance(llm, ChatDatabricks)
    assert type(llm).__name__ == "ChatDatabricksGptReasoning"
    assert llm.use_ai_gateway is True
    assert llm.model == "system.ai.gpt-5-mini"


def test_get_llm_rejects_serving_transport_opt_out():
    """The chat model has one transport. Callers cannot turn the flag off."""
    with pytest.raises(ValueError, match="use_ai_gateway"):
        get_llm("databricks-claude-sonnet-4-6", use_ai_gateway=False)


@pytest.mark.parametrize("model", ["bedrock:anthropic.claude", "quantum:model", " model "])
def test_chat_model_rejects_unsupported_bindings(model):
    from apx_agent import AgentConfig

    for build in (lambda: AgentConfig(name="test", model=model), lambda: get_llm(model)):
        with pytest.raises(ValueError, match="Set model to an existing AI Gateway model service"):
            build()


@pytest.mark.parametrize(
    ("declared", "sent"),
    [
        ("databricks-claude-sonnet-4-6", "system.ai.claude-sonnet-4-6"),
        ("databricks-meta-llama-3-3-70b-instruct", "system.ai.meta-llama-3-3-70b-instruct"),
        ("main.ai.customer_chat", "main.ai.customer_chat"),
        ("system.ai.meta-llama-3-3-70b-instruct", "system.ai.meta-llama-3-3-70b-instruct"),
    ],
)
def test_gateway_model_binding_is_preserved(declared, sent):
    from apx_agent import AgentConfig
    from apx_agent._llm import ai_gateway_chat_model

    assert AgentConfig(name="test", model=declared).model == declared
    assert ai_gateway_chat_model(declared) == sent
    assert get_llm(declared).model == sent


def test_gpt_5_5_pro_routes_to_reasoning_subclass():
    """All databricks-gpt-5* endpoints route to reasoning, including 5-5-pro.

    GPT-5-5-Pro actually requires the Responses API and the reasoning subclass
    won't fully fix it — but routing it to the reasoning class at least keeps
    the temperature/top_p strip honest. The eventual full fix is a separate
    Responses-API client; see docstring in apx_agent._llm.
    """
    llm = get_llm("databricks-gpt-5-5-pro")
    assert type(llm).__name__ == "ChatDatabricksGptReasoning"
    assert llm.use_ai_gateway is True
    assert llm.model == "system.ai.gpt-5-5-pro"


# ---------------------------------------------------------------------------
# Payload-shape — the subclass strips temperature and top_p
# ---------------------------------------------------------------------------

def test_gpt_reasoning_subclass_strips_temperature_and_top_p():
    """The reasoning subclass must remove both fields before the request goes out."""
    llm = get_llm("databricks-gpt-5-mini", temperature=0.5)

    # _prepare_inputs is the codepath that builds the outgoing request body.
    # We verify it strips the two fields the GPT-5 endpoint will reject.
    data = llm._prepare_inputs(
        messages=[],
        extra_params={"top_p": 0.9},
    )
    assert "temperature" not in data
    assert "top_p" not in data


def test_plain_chat_databricks_passes_temperature_through():
    """Claude/Llama/Gemini accept temperature — verify it survives _prepare_inputs."""
    llm = get_llm("databricks-claude-sonnet-4-6", temperature=0.5)
    data = llm._prepare_inputs(messages=[])
    # Plain ChatDatabricks should include temperature when set non-None
    assert data.get("temperature") == 0.5


# ---------------------------------------------------------------------------
# Configuration surface
# ---------------------------------------------------------------------------

def test_gpt_reasoning_prefixes_constant_is_tuple_of_strings():
    """Sanity check on the routing config so future contributors can find it."""
    assert isinstance(GPT_REASONING_PREFIXES, tuple)
    assert all(isinstance(p, str) for p in GPT_REASONING_PREFIXES)
    assert "databricks-gpt-5" in GPT_REASONING_PREFIXES


def test_kwargs_forwarded_to_constructor():
    """Caller kwargs (max_tokens, etc.) must reach the underlying ChatDatabricks."""
    llm = get_llm("databricks-claude-sonnet-4-6", max_tokens=42)
    assert llm.max_tokens == 42


def test_chat_databricks_gpt_reasoning_is_importable_from_root():
    """The named class is part of the public surface for isinstance checks."""
    from apx_agent import ChatDatabricksGptReasoning as Imported
    assert Imported is ChatDatabricksGptReasoning


# ---------------------------------------------------------------------------
# Gateway trace-context propagation (#1483)
# ---------------------------------------------------------------------------

TP = f"00-{'11' * 16}-{'22' * 8}-01"


def _active_span():
    from unittest.mock import MagicMock

    span = MagicMock()
    span.trace_id = "tr-" + "11" * 16
    span.span_id = "22" * 8
    return span


@pytest.fixture
def _no_traceparent_env(monkeypatch):
    monkeypatch.delenv("APX_AGENT_TRACEPARENT", raising=False)


def _llm_with_fake_client(monkeypatch):
    """A real ``get_llm`` client whose OpenAI transport captures ``create`` kwargs.

    The response conversion is stubbed to an empty ``ChatResult`` — only the
    request path is under test, and a fake completion object would not survive
    real conversion (``invoke`` also validates ``llm_output`` as a dict).
    """
    from unittest.mock import MagicMock

    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    llm = get_llm("databricks-claude-sonnet-4-6")
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    client = MagicMock()
    client.chat.completions.create = fake_create
    object.__setattr__(llm, "client", client)
    object.__setattr__(
        llm,
        "_convert_response_to_chat_result",
        lambda response: ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))]),
    )
    return llm, captured


def _activate_span(monkeypatch):
    monkeypatch.setattr("apx_agent._audit.current_active_span", lambda: _active_span())


def test_get_llm_sends_active_traceparent_on_generate(_no_traceparent_env, monkeypatch):
    _activate_span(monkeypatch)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(messages=[HumanMessage(content="hi")])

    assert captured["extra_headers"]["traceparent"] == TP


def test_get_llm_sends_active_traceparent_on_invoke(_no_traceparent_env, monkeypatch):
    """The wrapper sits on the LangChain call path agents actually use."""
    _activate_span(monkeypatch)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm.invoke([HumanMessage(content="hi")])

    assert captured["extra_headers"]["traceparent"] == TP


def test_get_llm_omits_traceparent_without_active_span(_no_traceparent_env, monkeypatch):
    monkeypatch.setattr("apx_agent._audit.current_active_span", lambda: None)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(messages=[HumanMessage(content="hi")])

    assert "extra_headers" not in captured


def test_get_llm_respects_traceparent_opt_out(_no_traceparent_env, monkeypatch):
    monkeypatch.setenv("APX_AGENT_TRACEPARENT", "0")
    _activate_span(monkeypatch)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(messages=[HumanMessage(content="hi")])

    assert "extra_headers" not in captured


def test_get_llm_survives_header_build_failure(_no_traceparent_env, monkeypatch):
    """A failing header build never fails the model call."""
    def _boom():
        raise RuntimeError("span unavailable")

    monkeypatch.setattr("apx_agent._audit.current_active_span", _boom)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(messages=[HumanMessage(content="hi")])

    assert "extra_headers" not in captured
    assert captured["model"] == "system.ai.claude-sonnet-4-6"


def test_get_llm_merges_traceparent_with_caller_headers(_no_traceparent_env, monkeypatch):
    _activate_span(monkeypatch)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(
        messages=[HumanMessage(content="hi")], extra_headers={"x-custom": "1"}
    )

    assert captured["extra_headers"] == {"x-custom": "1", "traceparent": TP}


def test_caller_traceparent_wins_over_propagation(_no_traceparent_env, monkeypatch):
    caller_tp = f"00-{'33' * 16}-{'44' * 8}-01"
    _activate_span(monkeypatch)
    llm, captured = _llm_with_fake_client(monkeypatch)

    from langchain_core.messages import HumanMessage

    llm._generate(
        messages=[HumanMessage(content="hi")], extra_headers={"traceparent": caller_tp}
    )

    assert captured["extra_headers"]["traceparent"] == caller_tp


def test_get_llm_sends_active_traceparent_on_astream(_no_traceparent_env, monkeypatch):
    """``_astream`` stays an async generator under the wrapper (#1572): the
    streamed chunks come through and the header still rides the request."""
    import asyncio
    from unittest.mock import MagicMock

    from openai.types.chat import ChatCompletionChunk
    from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta

    def _chunk(text: str) -> ChatCompletionChunk:
        return ChatCompletionChunk(
            id="chatcmpl-test",
            model="system.ai.claude-sonnet-4-6",
            object="chat.completion.chunk",
            created=1,
            choices=[
                Choice(index=0, delta=ChoiceDelta(role="assistant", content=text))
            ],
        )

    _activate_span(monkeypatch)
    llm = get_llm("databricks-claude-sonnet-4-6")
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)

        async def _stream():
            for text in ("hel", "lo"):
                yield _chunk(text)

        return _stream()

    client = MagicMock()
    client.chat.completions.create = fake_create
    object.__setattr__(llm, "async_client", client)

    from langchain_core.messages import HumanMessage

    async def _collect():
        return [
            chunk.message.content
            async for chunk in llm._astream(messages=[HumanMessage(content="hi")])
        ]

    chunks = asyncio.run(_collect())

    assert chunks == ["hel", "lo"]
    assert captured["extra_headers"]["traceparent"] == TP


def test_get_llm_sends_active_traceparent_on_agenerate(_no_traceparent_env, monkeypatch):
    """Async model calls (``ainvoke``/``astream``) propagate the same header."""
    import asyncio
    from unittest.mock import MagicMock

    _activate_span(monkeypatch)
    llm = get_llm("databricks-claude-sonnet-4-6")
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    client = MagicMock()
    client.chat.completions.create = fake_create
    object.__setattr__(llm, "async_client", client)
    object.__setattr__(llm, "_convert_response_to_chat_result", lambda response: response)

    from langchain_core.messages import HumanMessage

    asyncio.run(llm._agenerate(messages=[HumanMessage(content="hi")]))

    assert captured["extra_headers"]["traceparent"] == TP


def test_get_llm_wraps_all_four_call_paths(_no_traceparent_env):
    """Sync, async and streaming funnels all carry the per-request injection."""
    import inspect

    llm = get_llm("databricks-claude-sonnet-4-6")
    for name in ("_generate", "_stream", "_agenerate", "_astream"):
        assert name in llm.__dict__, f"{name} is not wrapped per-instance"
    # The wrapper keeps each path's shape: coroutines stay coroutines and the
    # async generator stays an async generator (#1572).
    assert inspect.iscoroutinefunction(llm.__dict__["_agenerate"])
    assert inspect.isasyncgenfunction(llm.__dict__["_astream"])
