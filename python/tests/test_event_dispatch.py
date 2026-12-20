"""#1541: registry-declared event subscriptions and their dispatcher.

Offline: synthetic fixtures only — plain invoker callables and recording
sinks; no model, no serving endpoint, no workspace.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from apx_agent import parse_composition_registry
from apx_agent._composition_registry import (
    COMPOSITION_REGISTRY_SCHEMA_PATH,
    CompositionRegistry,
    CompositionRegistryError,
)
from apx_agent._event_dispatch import (
    SUBSCRIPTION_FAILED,
    SUBSCRIPTION_SKIPPED,
    EventDispatcher,
    registry_subscribers,
)


def _leaf(**extra: Any) -> dict[str, Any]:
    return {"prompt": "You help.", **extra}


def _registry(**agents: dict[str, Any]) -> CompositionRegistry:
    return parse_composition_registry({"version": 1, "agents": agents})


def _error_text(data: Any) -> str:
    with pytest.raises(CompositionRegistryError) as excinfo:
        parse_composition_registry(data)
    return str(excinfo.value)


def _event(
    agent: str,
    payload: Any,
    type_: str = "step.output",
    request_id: str | None = None,
) -> dict[str, Any]:
    return {
        "agent": agent,
        "type": type_,
        "payload": payload,
        "request_id": request_id,
        "ts": "2026-12-19T00:00:00+00:00",
    }


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, event: dict[str, Any]) -> None:
        self.events.append(event)


FINDING = {"record_id": 42, "urgency": "high", "flag": True, "score": 0.9}

REVIEW_INPUT = {
    "type": "object",
    "properties": {
        "record_id": {"type": "integer"},
        "urgency": {"type": "string"},
        "flag": {"type": "boolean"},
        "score": {"type": "number"},
    },
    "required": ["record_id"],
}
URGENCY_OUTPUT = {
    "type": "object",
    "properties": {"urgency": {"type": "string"}},
    "required": ["urgency"],
}
TICKET_OUTPUT = {
    "type": "object",
    "properties": {"ticket": {"type": "string"}},
    "required": ["ticket"],
}
HIGH_URGENCY = {
    "event_type": "step.output",
    "source_agent": "classify",
    "conditions": [
        {"field": "urgency", "equals": "high"},
        {"field": "flag", "is_true": True},
        {"field": "score", "greater_than": 0.8},
    ],
}


def _sync_invoker(
    calls: list[dict[str, Any]], output: Any, error: Exception | None = None
) -> Any:
    def invoke(payload: dict[str, Any], request: dict[str, Any]) -> Any:
        calls.append({"payload": payload, "request": request})
        if error is not None:
            raise error
        return output

    return invoke


# ---------------------------------------------------------------------------
# Registry declarations
# ---------------------------------------------------------------------------


def test_registry_leaf_accepts_subscriptions() -> None:
    spec = _registry(
        classify=_leaf(output=URGENCY_OUTPUT, output_key="triage"),
        escalate=_leaf(
            input=REVIEW_INPUT,
            input_key="finding",
            output=TICKET_OUTPUT,
            output_key="ticket",
            subscriptions=[HIGH_URGENCY, {"source_agent": "other"}],
        ),
    )
    subscriptions = spec.agents["escalate"].subscriptions
    assert subscriptions is not None and len(subscriptions) == 2
    first = subscriptions[0]
    assert first.event_type == "step.output"
    assert first.source_agent == "classify"
    conditions = first.conditions
    assert [c.field for c in conditions] == ["urgency", "flag", "score"]
    assert conditions[0].equals == "high"
    assert conditions[1].is_true is True
    assert conditions[2].greater_than == 0.8
    # The second spec omits event_type: it matches any event type.
    assert subscriptions[1].event_type is None and subscriptions[1].source_agent == "other"


def test_registry_rejects_bad_subscriptions() -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({"prompt": "x", "subscriptions": [{}]}, "declare 'event_type' and/or 'source_agent'"),
        (
            {"prompt": "x", "subscriptions": [{"event_type": "step.output", "bogus": 1}]},
            "agents.a.subscriptions[0].bogus",
        ),
        (
            {"prompt": "x", "subscriptions": [{"event_type": "step.output", "conditions": [{"field": "f"}]}]},
            "declare one of 'equals', 'is_true', 'greater_than'",
        ),
        (
            {
                "prompt": "x",
                "subscriptions": [
                    {"event_type": "step.output", "conditions": [{"field": "f", "equals": "x", "is_true": True}]}
                ],
            },
            "declare only one of 'equals', 'is_true', 'greater_than'",
        ),
        (
            {"prompt": "x", "subscriptions": [{"event_type": "step.output", "conditions": [{"equals": "x"}]}]},
            "agents.a.subscriptions[0].conditions[0].field",
        ),
        (
            {
                "prompt": "x",
                "subscriptions": [{"event_type": "step.output", "conditions": [{"field": "f", "greater_than": "high"}]}],
            },
            "agents.a.subscriptions[0].conditions[0].greater_than",
        ),
    ]
    for leaf, needle in cases:
        text = _error_text({"version": 1, "agents": {"a": leaf}})
        assert "agents.a.subscriptions[0]" in text, text
        assert needle in text, text
    # A composition entry takes no leaf fields, subscriptions included.
    text = _error_text({
        "version": 1,
        "agents": {"a": {"prompt": "x"}, "b": {"sequence": ["a"], "subscriptions": [{"event_type": "step.output"}]}},
    })
    assert "agents.b" in text and "subscriptions" in text


def test_json_schema_accepts_subscriptions_and_rejects_unknown_keys() -> None:
    import jsonschema

    schema = json.loads(COMPOSITION_REGISTRY_SCHEMA_PATH.read_text(encoding="utf-8"))
    good = {"version": 1, "agents": {"a": _leaf(subscriptions=[HIGH_URGENCY])}}
    jsonschema.validate(good, schema)
    bad = {"version": 1, "agents": {"a": _leaf(subscriptions=[{"event_type": "step.output", "bogus": 1}])}}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, schema)


def test_registry_subscribers_pairs_contracts_and_invokers() -> None:
    spec = _registry(
        classify=_leaf(output=URGENCY_OUTPUT, output_key="triage"),
        escalate=_leaf(
            input=REVIEW_INPUT,
            input_key="finding",
            output=TICKET_OUTPUT,
            output_key="ticket",
            subscriptions=[HIGH_URGENCY],
        ),
    )

    def invoke(payload: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        return {}

    subscribers = registry_subscribers(spec, {"escalate": invoke})
    assert set(subscribers) == {"escalate"}
    subscriber = subscribers["escalate"]
    assert len(subscriber.subscriptions) == 1
    assert subscriber.input_model is not None
    assert set(subscriber.input_model.model_fields) == {"record_id", "urgency", "flag", "score"}
    assert subscriber.output_model is not None
    assert set(subscriber.output_model.model_fields) == {"ticket"}
    with pytest.raises(ValueError, match="subscribers.escalate"):
        registry_subscribers(spec, {})


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def test_subscribers_match_on_type_agent_and_conditions() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[HIGH_URGENCY]))
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    dispatcher = EventDispatcher(sink, registry_subscribers(spec, {"escalate": _sync_invoker(calls, {})}))

    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))
    dispatcher.drain()
    assert len(calls) == 1

    # Wrong event type, wrong source agent, a failing condition, a missing
    # payload field, and a score at or below the bound: none of them match.
    for event in (
        _event("classify", FINDING, type_="other.output", request_id="req-2"),
        _event("extract", FINDING, request_id="req-3"),
        _event("classify", {**FINDING, "urgency": "low"}, request_id="req-4"),
        _event("classify", {"record_id": 1, "urgency": "high", "flag": False, "score": 0.9}, request_id="req-5"),
        _event("classify", {"record_id": 1, "urgency": "high", "score": 0.9}, request_id="req-6"),
        _event("classify", {**FINDING, "score": 0.5}, request_id="req-7"),
    ):
        dispatcher.emit(event)
    dispatcher.drain()
    assert len(calls) == 1
    # Non-matches never surface as failed or skipped events; the forwarded
    # events keep their original types.
    assert all(e["type"] not in (SUBSCRIPTION_FAILED, SUBSCRIPTION_SKIPPED) for e in sink.events)


def test_equals_does_not_confuse_booleans_with_numbers() -> None:
    spec = _registry(
        source=_leaf(),
        watcher=_leaf(subscriptions=[{"source_agent": "source", "conditions": [{"field": "flag", "equals": True}]}]),
    )
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {"flag": 1}))
    dispatcher.emit(_event("source", {"flag": True}))
    dispatcher.drain()
    assert len(calls) == 1  # 1 == True in Python, but the registry means the boolean


def test_all_comparators_reach_the_invoker_with_request_context() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[HIGH_URGENCY]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(
        None, registry_subscribers(spec, {"escalate": _sync_invoker(calls, {"ticket": "T-1"})})
    )
    dispatcher.emit(_event("classify", FINDING, request_id="req-9"))
    dispatcher.drain()

    assert len(calls) == 1
    # The payload is the triggering event's payload; the request carries the
    # triggering event's context.
    assert calls[0]["payload"] == FINDING
    request = calls[0]["request"]
    assert request["request_id"] == "req-9"
    assert request["source_agent"] == "classify"
    assert request["event_type"] == "step.output"
    assert request["chain_depth"] == 0


# ---------------------------------------------------------------------------
# Forwarding, output events, contracts
# ---------------------------------------------------------------------------


def test_events_are_forwarded_to_the_wrapped_sink_before_dispatch() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[HIGH_URGENCY]))
    log: list[str] = []

    class _LoggingSink:
        def emit(self, event: dict[str, Any]) -> None:
            log.append(f"forward:{event['type']}:{event['agent']}")

    def invoke(payload: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        log.append("invoke:escalate")
        return {"ticket": "T-1"}

    dispatcher = EventDispatcher(_LoggingSink(), registry_subscribers(spec, {"escalate": invoke}))
    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))
    dispatcher.drain()

    assert log == ["forward:step.output:classify", "invoke:escalate", "forward:step.output:escalate"]


def test_subscriber_output_is_emitted_with_parent_event_id() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[HIGH_URGENCY]))
    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink, registry_subscribers(spec, {"escalate": _sync_invoker([], {"ticket": "T-1"})})
    )
    dispatcher.emit(_event("classify", FINDING, request_id="req-9"))
    dispatcher.drain()

    root, output = sink.events
    assert root["agent"] == "classify" and "event_id" in root
    assert output["agent"] == "escalate"
    assert output["type"] == "step.output"
    assert output["payload"] == {"ticket": "T-1"}
    assert output["request_id"] == "req-9"
    assert output["parent_event_id"] == root["event_id"]
    assert output["event_id"] != root["event_id"]


def test_input_contract_rejection_emits_failed_event() -> None:
    spec = _registry(
        classify=_leaf(),
        escalate=_leaf(input=REVIEW_INPUT, input_key="finding", output=TICKET_OUTPUT, output_key="ticket",
                       subscriptions=[{"source_agent": "classify"}]),
    )
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    dispatcher = EventDispatcher(sink, registry_subscribers(spec, {"escalate": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("classify", {"urgency": "high"}, request_id="req-1"))  # record_id missing
    dispatcher.drain()

    assert calls == []
    failed = [e for e in sink.events if e["type"] == SUBSCRIPTION_FAILED]
    assert len(failed) == 1
    assert failed[0]["agent"] == "escalate"
    assert "input contract" in failed[0]["error"]
    assert failed[0]["parent_event_id"] == sink.events[0]["event_id"]


def test_output_contract_rejection_emits_failed_event() -> None:
    spec = _registry(
        classify=_leaf(),
        escalate=_leaf(input=REVIEW_INPUT, input_key="finding", output=TICKET_OUTPUT, output_key="ticket",
                       subscriptions=[{"source_agent": "classify"}]),
    )
    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink, registry_subscribers(spec, {"escalate": _sync_invoker([], {"ticket": 7})})
    )
    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))
    dispatcher.drain()

    failed = [e for e in sink.events if e["type"] == SUBSCRIPTION_FAILED]
    assert len(failed) == 1
    assert "output contract" in failed[0]["error"]
    # No output event was emitted for the rejected result.
    assert all(e["type"] != "step.output" or e["agent"] == "classify" for e in sink.events)


def test_invoker_error_is_isolated_into_a_failed_event() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[{"source_agent": "classify"}]))
    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink,
        registry_subscribers(spec, {"escalate": _sync_invoker([], None, error=RuntimeError("boom"))}),
    )
    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))  # must not raise
    dispatcher.drain()

    failed = [e for e in sink.events if e["type"] == SUBSCRIPTION_FAILED]
    assert len(failed) == 1
    assert "invocation failed" in failed[0]["error"] and "boom" in failed[0]["error"]


def test_no_output_contract_requires_a_json_object() -> None:
    spec = _registry(classify=_leaf(), note_taker=_leaf(subscriptions=[{"source_agent": "classify"}]))
    sink = _RecordingSink()
    dispatcher = EventDispatcher(sink, registry_subscribers(spec, {"note_taker": _sync_invoker([], "prose")}))
    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))
    dispatcher.drain()

    failed = [e for e in sink.events if e["type"] == SUBSCRIPTION_FAILED]
    assert len(failed) == 1
    assert "JSON object" in failed[0]["error"]


# ---------------------------------------------------------------------------
# Safety: dedupe, depth, cycles, concurrency, sink errors
# ---------------------------------------------------------------------------


def test_duplicate_event_is_dispatched_once() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[{"source_agent": "classify"}]))
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    dispatcher = EventDispatcher(sink, registry_subscribers(spec, {"escalate": _sync_invoker(calls, {})}))

    event = _event("classify", FINDING, request_id="req-1")
    dispatcher.emit(event)
    dispatcher.emit(event)  # same subscriber, scope and payload: deduped
    dispatcher.emit(_event("classify", FINDING, request_id="req-2"))  # new scope: dispatched
    dispatcher.drain()

    assert len(calls) == 2
    skipped = [e for e in sink.events if e["type"] == SUBSCRIPTION_SKIPPED]
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "duplicate"


def test_chain_depth_is_capped() -> None:
    spec = _registry(
        a=_leaf(subscriptions=[{"source_agent": "b"}]),
        b=_leaf(subscriptions=[{"source_agent": "a"}]),
    )
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink,
        registry_subscribers(spec, {"a": _sync_invoker(calls, {"hop": "a"}), "b": _sync_invoker(calls, {"hop": "b"})}),
        max_depth=1,
    )
    dispatcher.emit(_event("a", {"hop": 0}, request_id="req-1"))
    dispatcher.drain()

    # The first hop ran (b, on the root payload); the next hop would exceed
    # the cap and was skipped, so a never ran.
    assert [c["payload"] for c in calls] == [{"hop": 0}]
    skipped = [e for e in sink.events if e["type"] == SUBSCRIPTION_SKIPPED]
    assert [e["reason"] for e in skipped] == ["max_depth"]


def test_cycles_are_blocked() -> None:
    spec = _registry(
        a=_leaf(subscriptions=[{"source_agent": "b"}]),
        b=_leaf(subscriptions=[{"source_agent": "a"}]),
    )
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink,
        registry_subscribers(spec, {"a": _sync_invoker(calls, {"hop": "a"}), "b": _sync_invoker(calls, {"hop": "b"})}),
    )
    dispatcher.emit(_event("a", {"hop": 0}, request_id="req-1"))
    dispatcher.drain()

    # a's output invoked b; b's output must not invoke a again in that chain.
    assert [c["payload"] for c in calls] == [{"hop": 0}]
    skipped = [e for e in sink.events if e["type"] == SUBSCRIPTION_SKIPPED]
    assert [e["reason"] for e in skipped] == ["cycle"]


def test_concurrency_is_bounded_and_runs_off_the_step() -> None:
    spec = _registry(producer=_leaf(), worker=_leaf(subscriptions=[{"source_agent": "producer"}]))
    active = {"now": 0, "max": 0, "done": 0}

    async def invoke(payload: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.05)
        active["now"] -= 1
        active["done"] += 1
        return {"done": payload["record_id"]}

    sink = _RecordingSink()
    dispatcher = EventDispatcher(
        sink, registry_subscribers(spec, {"worker": invoke}), max_concurrency=2
    )
    for i in range(6):
        dispatcher.emit(_event("producer", {"record_id": i}, request_id="req-1"))
    # emit returned before the invocations finished: dispatch is off the step.
    assert active["done"] < 6
    dispatcher.drain()

    assert active["done"] == 6
    assert active["max"] == 2


def test_wrapped_sink_error_never_reaches_the_caller() -> None:
    spec = _registry(classify=_leaf(), escalate=_leaf(subscriptions=[{"source_agent": "classify"}]))
    calls: list[dict[str, Any]] = []

    class _BrokenSink:
        def emit(self, event: dict[str, Any]) -> None:
            raise RuntimeError("storage down")

    dispatcher = EventDispatcher(
        _BrokenSink(), registry_subscribers(spec, {"escalate": _sync_invoker(calls, {"ticket": "T-1"})})
    )
    dispatcher.emit(_event("classify", FINDING, request_id="req-1"))  # must not raise
    dispatcher.drain()

    assert len(calls) == 1  # dispatch continued past the broken sink


def test_without_subscribers_events_are_forwarded_only() -> None:
    sink = _RecordingSink()
    dispatcher = EventDispatcher(sink)
    event = _event("classify", FINDING, request_id="req-1")
    dispatcher.emit(event)
    dispatcher.drain()

    assert sink.events == [{**event, "event_id": sink.events[0]["event_id"]}]
