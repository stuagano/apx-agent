"""Provider compatibility layer for the Unity Catalog AI Gateway chat client.

Why this module exists
----------------------
``ChatDatabricks`` exposes a single LangChain interface over many providers
(Anthropic, OpenAI, Google, Meta, ...). apx-agent always routes that client
through Unity Catalog AI Gateway (``use_ai_gateway=True`` →
``{host}/ai-gateway/mlflow/v1``). It does not use the Model Serving query
client for the agent chat model. A declared ``databricks-<id>`` pay-per-token
endpoint is sent as the Unity Catalog model service ``system.ai.<id>``;
AI Gateway rejects the endpoint name. A ``catalog.schema.service`` name is
sent as declared. The base
client assumes the OpenAI chat-completions request shape — but each provider
accepts a different *subset* of that shape, and the working subsets drift
over time as providers ship new model generations and the
``databricks-langchain`` adapter releases new versions.

Rather than scatter provider-specific branches through user code (tool
implementations, eval scripts, jobs), this module owns the normalization
and exposes a ``get_llm(endpoint)`` factory so callers stay
provider-agnostic. The framework's compile path uses the same factory, so
agents authored in apx-agent get the protection automatically. Tools that
need to make their own internal LLM calls (synthesis steps, classifiers,
embedded judges) get the same protection by going through the factory.

Verified provider behavior
--------------------------
Probed against the ``fe-shared-builder`` workspace on 2026-05-18 with a
5-token ``"hi"`` prompt via ``databricks-langchain==0.19.0``:

| Provider family               | Plain ChatDatabricks (no kwargs) | With temperature=0.5 |
|-------------------------------|----------------------------------|----------------------|
| Anthropic Claude (claude-*)   | OK                               | OK |
| Meta Llama (meta-llama-*)     | OK                               | OK |
| Google Gemini (gemini-*)      | OK                               | OK |
| OpenAI GPT-5 (gpt-5*)         | OK (no temp sent)                | **FAIL** — only default temp accepted |
| OpenAI GPT-5.5-Pro            | FAIL — Responses API only        | (use ``use_responses_api=True``) |
| GPT-OSS (gpt-oss-*)           | Unprobed                         | Unknown |

A historical Claude-rejects-temperature workaround was *deleted* on the basis
of these probes — preserving dead workarounds is itself a footgun.

Why the subclass still exists
-----------------------------
``databricks-langchain >= 0.19`` only sends ``temperature`` when non-None, so
plain ``ChatDatabricks`` works for GPT-5 today *as long as no caller passes
temperature*. The subclass strips ``temperature`` and ``top_p`` defensively
so the rule "GPT-5 endpoints don't accept tuning knobs" is enforced
structurally — not by every caller remembering. This is defense-in-depth,
not a corrective fix, and that's worth keeping precisely because the
package's default behavior could change again.

Extending this module
---------------------
Add a new subclass + a routing rule in ``get_llm`` when:
  * a provider rejects a field the base client always sends, OR
  * a provider requires a field the base client omits, OR
  * two providers disagree on the schema/units of the same field.

Do NOT add provider-routing logic to callers — fix it once, here.
Do NOT add subclasses for hypothetical quirks — probe first, then implement.
When a probe contradicts the historical reason for a workaround, *delete the
workaround*; don't preserve it "just in case."
"""

from __future__ import annotations

import inspect
from typing import Any

from ._audit import TRACEPARENT_HEADER, gateway_traceparent


class ChatDatabricksGptReasoning:
    """For GPT-5 family endpoints, which only accept the default temperature.

    Verified against ``databricks-gpt-5-mini`` on 2026-05-18: the endpoint
    returns 400 for any ``temperature`` other than the default (1) and for
    any ``top_p`` value. ``databricks-langchain >= 0.19`` omits these by
    default, but this subclass strips them defensively in case a caller
    passes them via ``extra_params`` or kwargs.

    Accepted by these endpoints (no strip needed): ``frequency_penalty``,
    ``presence_penalty``, ``max_tokens``.

    Constructed lazily — the class body is materialized at first use so
    ``databricks-langchain`` doesn't have to be installed unless someone
    actually calls ``get_llm``.
    """

    # The real class is built lazily; this stub exists only so callers can
    # ``isinstance()``-check or import the name without triggering the
    # databricks-langchain import. See ``_make_gpt_reasoning_class``.
    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        real_cls = _make_gpt_reasoning_class()
        return real_cls(*args, **kwargs)


def _make_gpt_reasoning_class() -> type:
    """Build the real ``ChatDatabricksGptReasoning`` subclass on first use."""
    from databricks_langchain import ChatDatabricks

    class _ChatDatabricksGptReasoning(ChatDatabricks):
        def _prepare_inputs(  # type: ignore[override]
            self,
            messages: Any,
            stop: Any = None,
            stream: bool = False,
            *,
            custom_inputs: Any = None,
            **kwargs: Any,
        ) -> Any:
            data = super()._prepare_inputs(
                messages, stop, stream, custom_inputs=custom_inputs, **kwargs
            )
            data.pop("temperature", None)
            data.pop("top_p", None)
            return data

    _ChatDatabricksGptReasoning.__name__ = "ChatDatabricksGptReasoning"
    _ChatDatabricksGptReasoning.__qualname__ = "ChatDatabricksGptReasoning"
    return _ChatDatabricksGptReasoning


# Endpoint-name prefixes that require the reasoning-model request shape.
# Matched on the declared name, before the system.ai rewrite.
GPT_REASONING_PREFIXES: tuple[str, ...] = ("databricks-gpt-5",)

_FOUNDATION_ENDPOINT_PREFIX = "databricks-"


def ai_gateway_chat_model(model: str) -> str:
    """Name ``get_llm`` sends to ``/ai-gateway/mlflow/v1``.

    Pay-per-token foundation endpoints are ``databricks-<id>``. The same model
    on Unity Catalog AI Gateway is ``system.ai.<id>`` (observed for
    ``databricks-meta-llama-3-3-70b-instruct`` →
    ``system.ai.meta-llama-3-3-70b-instruct``). A name that already contains
    ``.`` is a model service and is returned unchanged.
    """
    if model.startswith(_FOUNDATION_ENDPOINT_PREFIX) and "." not in model:
        return "system.ai." + model[len(_FOUNDATION_ENDPOINT_PREFIX):]
    return model


AI_GATEWAY_CHAT_PATH = "/ai-gateway/mlflow/v1/chat/completions"


def model_service_name(model: str) -> str | None:
    """Three-part Unity Gateway model service ``model`` resolves to, or None.

    ``databricks-<id>`` resolves to ``system.ai.<id>``; a ``catalog.schema.service``
    name is itself. That name is the Apps ``MODEL_SERVICE`` resource and the
    ``model`` id sent to ``/ai-gateway/mlflow/v1``.
    """
    name = ai_gateway_chat_model(model)
    parts = name.split(".")
    return name if len(parts) == 3 and all(parts) else None


def explain_model_service_error(service: str, exc: Exception) -> str:
    """Name the Unity Gateway failure behind ``exc`` instead of a generic serving error."""
    msg = str(exc)
    lower = msg.lower()
    code = getattr(exc, "error_code", None)
    if code == "FEATURE_DISABLED" or "not enabled" in lower or "not supported" in lower:
        return (
            f"Unity Gateway is unavailable for {service} ({msg}). Confirm the workspace "
            "region supports Unity Gateway and that the Apps model-service resource "
            "(Public Preview) is enabled."
        )
    denied = code == "PERMISSION_DENIED" or "403" in msg or "permission" in lower
    missing = code in ("NOT_FOUND", "RESOURCE_DOES_NOT_EXIST") or "404" in msg or "not found" in lower
    if denied and code not in ("NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"):
        return (
            f"Access to model service {service} was denied ({msg}). The calling identity "
            f"needs EXECUTE on {service} plus USE CATALOG and USE SCHEMA on its parents; "
            "declare it as an Apps MODEL_SERVICE resource. A Model Serving CAN_QUERY "
            "grant does not grant access to a Unity Gateway service."
        )
    if missing or "does not exist" in lower:
        return (
            f"Model service {service} was not found ({msg}). Use an existing "
            "catalog.schema.service name from Unity Gateway, e.g. system.ai.<model>."
        )
    return f"Model service {service} query failed: {msg}"


def validate_chat_model(model: str) -> str:
    """Validate the Gateway binding without rewriting the authored name."""
    if not model or model != model.strip() or ":" in model:
        raise ValueError(
            "Set model to an existing AI Gateway model service "
            "(catalog.schema.name) or a supported databricks-* foundation-model name. "
            "Provider-prefixed declarations such as bedrock:... are unsupported for chat. "
            "Configure the provider in AI Gateway and use its model-service name; "
            "APX does not provision a Model Serving endpoint for chat."
        )
    return model


def get_llm(endpoint: str, **kwargs: Any) -> Any:
    """Return the right ChatDatabricks variant for a chat model.

    Every returned client has ``use_ai_gateway=True``. That is the only LLM
    transport: requests go to ``{host}/ai-gateway/mlflow/v1``, not
    ``{host}/serving-endpoints``. This is Unity Catalog AI Gateway, not Mosaic
    AI Gateway attached to a Model Serving endpoint, and not a factory that
    picks a transport from the model name.

    Routing is by the declared model-name prefix, not by config — the caller
    passes the model they want, and this function picks the wrapper that
    knows that model's quirks. The client is constructed with
    ``ai_gateway_chat_model`` of that name.

    Verified rules (2026-05-18, ``databricks-langchain==0.19.0``):
      * ``databricks-gpt-5*``         → ``ChatDatabricksGptReasoning``
      * everything else (Claude/Llama/Gemini) → plain ``ChatDatabricks``

    Not currently handled (extend here when a caller needs it):
      * ``databricks-gpt-5-5-pro``: chat-completions unsupported; the package
        supports it via ``use_responses_api=True`` but no caller routes there
        yet. Add a third subclass / routing rule when one does.

    Example::

        from apx_agent import get_llm
        from langchain_core.messages import HumanMessage

        llm = get_llm("databricks-claude-sonnet-4-6")
        result = llm.invoke([HumanMessage(content="Summarize this report...")])
    """
    validate_chat_model(endpoint)
    # Callers cannot opt the chat model back onto Model Serving. A kwargs
    # override would reintroduce the dual path this factory exists to close.
    if "use_ai_gateway" in kwargs and kwargs["use_ai_gateway"] is not True:
        raise ValueError(
            "get_llm always routes the chat model through Unity Catalog AI "
            "Gateway (use_ai_gateway=True). Model Serving is not a chat-model "
            "transport."
        )
    kwargs["use_ai_gateway"] = True
    gateway_model = ai_gateway_chat_model(endpoint)
    if any(endpoint.startswith(p) for p in GPT_REASONING_PREFIXES):
        llm = _make_gpt_reasoning_class()(model=gateway_model, **kwargs)
    else:
        from databricks_langchain import ChatDatabricks
        llm = ChatDatabricks(model=gateway_model, **kwargs)
    return _attach_gateway_traceparent(_attach_gateway_denial(llm))


def _attach_gateway_denial(llm: Any) -> Any:
    """Raise GatewayRefusal when a chat completion carries a gateway DENY.

    ``ChatDatabricks`` drops unknown response fields, so the
    ``databricks_service_policy`` object never reaches the agent as a message
    attribute. The check runs on the raw completion, before that conversion.
    Token streaming is unchanged: databricks-langchain yields deltas and does
    not pass the completion object through this method.
    """

    for name in (
        "_convert_response_to_chat_result",
        "_convert_responses_api_response_to_chat_result",
    ):
        original = _bound_method(llm, name)
        if original is None:
            continue

        def _wrapped(response: Any, _original: Any = original) -> Any:
            from ._gateway_refusal import gateway_refusal

            refusal = gateway_refusal(response, surface="model")
            if refusal is not None:
                raise refusal
            return _original(response)

        object.__setattr__(llm, name, _wrapped)
    return llm


def _bound_method(llm: Any, name: str) -> Any | None:
    for base in type(llm).__mro__:
        method = base.__dict__.get(name)
        if method is not None:
            return method.__get__(llm, type(llm))
    return None


def _with_traceparent(kwargs: dict[str, Any]) -> None:
    """Merge the active trace's ``traceparent`` into per-request ``extra_headers``.

    The gateway (with gateway trace linking enabled) adopts the incoming trace
    context, so its record of this call carries the same trace id as the
    turn's MLflow span tree. No active trace, or ``APX_AGENT_TRACEPARENT=0``,
    means no header and no other change. A caller's own ``extra_headers`` win.
    """
    traceparent = gateway_traceparent()
    if traceparent is None:
        return
    headers = kwargs.get("extra_headers")
    merged = dict(headers) if isinstance(headers, dict) else {}
    merged.setdefault(TRACEPARENT_HEADER, traceparent)
    kwargs["extra_headers"] = merged


def _attach_gateway_traceparent(llm: Any) -> Any:
    """Send the active trace's ``traceparent`` on every gateway model call.

    Wraps the four LangChain call paths (``_generate`` / ``_stream`` and their
    async twins — every ``invoke``/``stream`` funnels through one of them) so
    the header is built per request from the then-active MLflow span, covering
    sync, async and streaming. Same instance-attr wrap as
    ``_attach_gateway_denial``; the header build itself never raises (see
    ``gateway_traceparent``), so propagation failures never fail the call.
    The async-generator path (``_astream``) is wrapped as an async generator
    that yields through to the original (#1572), so ``async for`` keeps
    working; the header builds at first iteration, when the request goes out.
    """
    for names, wrapped in (
        (("_generate", "_stream"), False),
        (("_agenerate", "_astream"), True),
    ):
        for name in names:
            original = _bound_method(llm, name)
            if original is None:
                continue

            if wrapped and inspect.isasyncgenfunction(original.__func__):

                async def _async_gen_wrapped(
                    *args: Any, _original: Any = original, **kwargs: Any
                ) -> Any:
                    _with_traceparent(kwargs)
                    async for chunk in _original(*args, **kwargs):
                        yield chunk

                object.__setattr__(llm, name, _async_gen_wrapped)
            elif wrapped:

                async def _async_wrapped(
                    *args: Any, _original: Any = original, **kwargs: Any
                ) -> Any:
                    _with_traceparent(kwargs)
                    return await _original(*args, **kwargs)

                object.__setattr__(llm, name, _async_wrapped)
            else:

                def _sync_wrapped(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
                    _with_traceparent(kwargs)
                    return _original(*args, **kwargs)

                object.__setattr__(llm, name, _sync_wrapped)
    return llm
