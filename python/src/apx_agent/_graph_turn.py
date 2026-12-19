"""Governed graph execution shared by host targets; no transport schema here."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Callable

from ._budget import accrue_turn, cap_for, enforce_after_turn, enforce_before_turn, usd_cap_for
from ._errors import SessionBudgetExceeded
from ._mlflow_tracing import current_conversation_id, safe_span, stamp_trace_conversation


@dataclass(frozen=True)
class GraphTurn:
    messages: list[Any]
    approval_required: Any | None
    resumed: bool
    state: dict[str, Any] = field(default_factory=dict)  # the final keyed state channel
    values: dict[str, Any] = field(default_factory=dict)  # the graph's full final state


def _mapped_graph_input(agent: Any, domain_input: dict[str, Any]) -> dict[str, Any]:
    """A GraphAgent's typed input, mapped onto the author's own state keys (#1037)."""
    from ._agents import GraphAgent

    if not isinstance(agent, GraphAgent) or agent._input_map is None or agent.INPUT_KEY not in domain_input:
        return {}
    return agent._input_map(domain_input[agent.INPUT_KEY])


def _graph_context(agent: Any) -> dict[str, Any]:
    """A GraphAgent's LangGraph runtime context for this turn, as invoke/stream kwargs (#1163)."""
    from ._agents import GraphAgent

    if not isinstance(agent, GraphAgent) or agent._context is None:
        return {}
    return {"context": agent._context()}


def run_graph_turn(
    graph: Any,
    agent: Any,
    messages: list[Any],
    *,
    config: dict[str, Any] | None = None,
    resume: Any | None = None,
    read_interrupt: Callable[[Any, dict[str, Any] | None], Any | None],
    emit_message: Callable[[Any], None] | None = None,
    emit_event: Callable[[Any], None] | None = None,
    invocation_id: str | None = None,
    recovery: bool = False,
    domain_input: dict[str, Any] | None = None,
    inbound_trace_headers: dict[str, str] | None = None,
) -> GraphTurn:
    """Execute one turn and enforce the existing token and approval contract.

    ``config`` is present only when a checkpointer is bound. State read errors
    propagate: unknown checkpoint state must not become an empty conversation.
    Host targets own credentials, protocol conversion and conversation stores.
    ``inbound_trace_headers`` carries a caller's W3C trace context to RECORD on
    the turn's root span — never to continue: full-trace export drops spans
    with a remote parent, so a continued turn would export nothing (#1384).
    """
    budget_cap = cap_for(agent)
    usd_cap = usd_cap_for(agent)
    budget_model = getattr(agent, "model", None)
    snapshot = graph.get_state(config) if config else None
    pre_count = len(snapshot.values.get("messages", [])) if snapshot else 0
    continuing = False
    if invocation_id is not None:
        if config is None:
            raise ValueError("Recovery requires a checkpoint binding")
        digest = hashlib.sha256(json.dumps(
            {"messages": [m.model_dump(mode="json") for m in messages], "resume": resume},
            sort_keys=True,
        ).encode()).hexdigest()
        saved_record = (snapshot.metadata or {}).get("apx_turn") if snapshot else None
        record = json.loads(saved_record) if saved_record is not None else None
        continuing = bool(record and record["invocation_id"] == invocation_id)
        if record is not None and continuing:
            if record["input_digest"] != digest:
                raise ValueError("Recovery input differs from the checkpointed invocation")
            pre_count, prior = record["pre_count"], record["prior_tokens"]
            raw_usd = record.get("prior_usd", 0)
            prior_usd = 0.0 if raw_usd is None else float(raw_usd)
        else:
            if recovery and any(
                (state.metadata or {}).get("databricks_agentkit.invocation_id") == invocation_id
                for state in graph.get_state_history(config)
            ):
                raise ValueError("Cannot recover an invocation behind a newer session checkpoint")
            state = snapshot.values.get("state") or {} if snapshot else {}
            prior = int(state.get("session_tokens", 0))
            raw_usd = state.get("session_usd", 0)
            prior_usd = 0.0 if raw_usd is None else float(raw_usd)
            record = {"invocation_id": invocation_id, "input_digest": digest,
                      "pre_count": pre_count, "prior_tokens": prior, "prior_usd": prior_usd}
        config = {**config, "metadata": {
            # LangGraph checkpoint metadata retains scalars, not nested dicts.
            **config.get("metadata", {}), "apx_turn": json.dumps(record, sort_keys=True),
            "databricks_agentkit.invocation_id": invocation_id,
        }}
        if budget_cap is not None and prior >= budget_cap:
            raise SessionBudgetExceeded(spent=prior, cap=budget_cap)
        if usd_cap is not None and prior_usd >= usd_cap:
            raise SessionBudgetExceeded(spent=prior_usd, cap=usd_cap, unit="usd")
    else:
        if recovery:
            raise ValueError("Recovery requires an invocation ID")
        prior = (
            enforce_before_turn(graph, config, budget_cap, usd_cap=usd_cap)
            if budget_cap is not None or usd_cap is not None
            else 0
        )
    with safe_span("graph.invoke", span_type="CHAIN") as span:
        if inbound_trace_headers:
            from ._audit import sampled_traceparent, stamp_caller_correlation

            # Only a sampled, valid inbound traceparent is real caller context
            # (#1386); the hosting proxy injects an unsampled one on requests
            # that arrive with no header, so that case stamps nothing.
            traceparent = inbound_trace_headers.get("traceparent")
            if traceparent is not None and sampled_traceparent(traceparent):
                stamp_caller_correlation(span, inbound_trace_headers)
        if invocation_id is not None:
            from ._audit import stamp_invocation_correlation

            stamp_invocation_correlation(invocation_id, recovery=recovery)
        if continuing:
            graph_input: Any = None
        elif resume is not None:
            if config is None:
                raise ValueError("Approval resume requires a checkpointed session")
            from langgraph.types import Command

            graph_input = Command(resume=resume)
        else:
            graph_input = {"messages": messages}
            if domain_input is not None:
                graph_input["state"] = domain_input
                graph_input.update(_mapped_graph_input(agent, domain_input))
        from ._app_state import graph_input_with_app_state

        graph_input = graph_input_with_app_state(agent, graph_input)
        if continuing and snapshot is not None and not snapshot.next:
            result = snapshot.values
        elif emit_message is None:
            result = graph.invoke(graph_input, **({"config": config} if config else {}), **_graph_context(agent))
        else:
            result = None
            from ._stream import handoff_target, is_control_flow_message, streams_live, turn_event

            # subgraphs=True (#1450): nested composite members stream their
            # tokens and tool events live, namespaced, instead of bursting when
            # the member finishes. Only the outer graph's (empty-namespace)
            # values close the turn — subgraphs echo their own values channels.
            subgraphs = streams_live(agent)
            handoff_path: list[str] = []  # the members this turn's transfers visited
            hop_index = 0
            for item in graph.stream(
                graph_input, stream_mode=["messages", "values", "custom"], subgraphs=subgraphs,
                **({"config": config} if config else {}), **_graph_context(agent),
            ):
                namespace, mode, value = turn_event(item, subgraphs)
                if mode == "messages":
                    message = value[0]
                    if is_control_flow_message(message):
                        # Routing messages stay hidden as text (#1488): a
                        # transfer still announces itself as one typed
                        # agent.handoff event, from the member whose subgraph
                        # streamed the sentinel to the member it names.
                        target = handoff_target(message)
                        if emit_event is not None and target is not None and namespace:
                            source = namespace[-1].split(":", 1)[0]
                            if not handoff_path or handoff_path[-1] != source:
                                handoff_path.append(source)
                            handoff_path.append(target)
                            emit_event({
                                "type": "agent.handoff", "from": source, "to": target,
                                "index": hop_index, "path": list(handoff_path),
                            })
                            hop_index += 1
                    else:
                        emit_message(message)
                elif mode == "custom":
                    # Per-step agent-start events (#1468); dropped when the
                    # caller passes no emit_event.
                    if emit_event is not None:
                        emit_event(value)
                elif mode == "values" and not namespace:
                    result = value
            if result is None:
                raise RuntimeError("Graph stream completed without a state result")
        # LangGraph autolog overwrites mlflow.trace.session with the checkpoint
        # thread id DURING the graph run, so the conversation stamp (#1391)
        # must land after it, still inside the turn's root span.
        stamp_trace_conversation(current_conversation_id())

    paused = read_interrupt(graph, config)
    if paused is not None:
        if budget_cap is not None or usd_cap is not None:
            accrue_turn(
                graph, config, prior, result["messages"][pre_count:],
                strict=invocation_id is not None, usd_cap=usd_cap, model=budget_model,
            )
        return GraphTurn(messages=[], approval_required=paused, resumed=resume is not None)

    start = pre_count if resume is not None else pre_count + len(messages)
    new_messages = result["messages"][start:]
    if budget_cap is not None or usd_cap is not None:
        enforce_after_turn(
            graph, config, prior, new_messages, budget_cap,
            strict=invocation_id is not None, usd_cap=usd_cap, model=budget_model,
        )
    return GraphTurn(messages=new_messages, approval_required=None, resumed=resume is not None,
                     state=dict(result.get("state") or {}), values=dict(result))
