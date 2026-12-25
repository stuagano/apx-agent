"""#1541: registry-declared event subscriptions and their dispatcher.

Offline: synthetic fixtures only — plain invoker callables and recording
sinks; no model, no serving endpoint, no workspace.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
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


@pytest.fixture(autouse=True)
def _close_dispatchers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close every dispatcher's background loop thread after each test.

    Each :class:`EventDispatcher` runs its own asyncio loop thread; left
    open, this file leaks one thread (and loop) per test, which starves the
    xdist workers on CI — the same leftover-threads failure mode that
    disabled MLflow autolog in conftest.
    """
    created: list[EventDispatcher] = []
    init = EventDispatcher.__init__

    def tracking_init(self: EventDispatcher, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(EventDispatcher, "__init__", tracking_init)
    yield
    for dispatcher in created:
        dispatcher.close()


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


# ---------------------------------------------------------------------------
# #1571: adapter extensions — nested fields, operators, dedupe options,
# per-subscriber skip names, top-level subscriptions
# ---------------------------------------------------------------------------


def _watcher_registry(condition: dict[str, Any], **spec_extra: Any) -> Any:
    subscription = {"source_agent": "source", "conditions": [condition], **spec_extra}
    return _registry(source=_leaf(), watcher=_leaf(subscriptions=[subscription]))


def _dispatch_once(spec: Any, event: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(event)
    dispatcher.drain()
    return calls


def test_nested_condition_field_resolves_dotted_path() -> None:
    spec = _watcher_registry({"field": "context.urgency", "equals": "high"})
    assert len(_dispatch_once(spec, _event("source", {"context": {"urgency": "high"}}, request_id="r1"))) == 1
    # A missing segment never matches, as today.
    for payload in ({"context": {}}, {"urgency": "high"}, {}, {"context": {"urgency": "low"}}):
        assert _dispatch_once(spec, _event("source", payload, request_id="r2")) == []


def test_condition_field_literal_dotted_key_still_wins() -> None:
    spec = _watcher_registry({"field": "a.b", "equals": 1})
    assert len(_dispatch_once(spec, _event("source", {"a.b": 1}, request_id="r1"))) == 1  # as before
    assert len(_dispatch_once(spec, _event("source", {"a": {"b": 1}}, request_id="r2"))) == 1  # dotted path


@pytest.mark.parametrize(
    ("condition", "payload", "matches"),
    [
        ({"field": "n", "eq": 2}, {"n": 2}, True),
        ({"field": "n", "eq": 2}, {"n": 3}, False),
        ({"field": "n", "eq": True}, {"n": 1}, False),  # booleans only equal booleans
        ({"field": "n", "ne": 2}, {"n": 3}, True),
        ({"field": "n", "ne": 2}, {"n": 2}, False),
        ({"field": "n", "ne": True}, {"n": 1}, True),  # ne negates the eq rule
        ({"field": "n", "gt": 2}, {"n": 3}, True),
        ({"field": "n", "gt": 2}, {"n": 2}, False),
        ({"field": "n", "gt": 2}, {"n": True}, False),  # ordering matches numbers only
        ({"field": "n", "gt": 2}, {"n": "3"}, False),
        ({"field": "n", "gte": 2}, {"n": 2}, True),
        ({"field": "n", "lt": 2}, {"n": 1}, True),
        ({"field": "n", "lt": 2}, {"n": 2}, False),
        ({"field": "n", "lte": 2}, {"n": 2}, True),
        ({"field": "n", "in": [1, 2]}, {"n": 2}, True),
        ({"field": "n", "in": [1, 2]}, {"n": 3}, False),
        ({"field": "n", "in": [True]}, {"n": 1}, False),  # the eq bool rule holds inside `in`
        ({"field": "n", "exists": True}, {"n": None}, True),
        ({"field": "n", "exists": True}, {}, False),
        ({"field": "n", "exists": False}, {}, True),
        ({"field": "n", "exists": False}, {"n": 1}, False),
        ({"field": "n", "truthy": True}, {"n": True}, True),
        ({"field": "n", "truthy": True}, {"n": "yes"}, False),  # truthy ≡ is_true: the boolean exactly
        ({"field": "n.dept", "in": ["ops"]}, {"n": {"dept": "ops"}}, True),
        ({"field": "n", "equals": "high"}, {"n": "high"}, True),  # the old names keep working
        ({"field": "n", "is_true": True}, {"n": True}, True),
        ({"field": "n", "greater_than": 2}, {"n": 3}, True),
    ],
)
def test_condition_operators(condition: dict[str, Any], payload: dict[str, Any], matches: bool) -> None:
    calls = _dispatch_once(_watcher_registry(condition), _event("source", payload, request_id="r1"))
    assert len(calls) == (1 if matches else 0)


def test_pluggable_dedupe_store_persists_fingerprints() -> None:
    class _FakeStore:
        def __init__(self) -> None:
            self.fingerprints: list[str] = []

        def has(self, fingerprint: str) -> bool:
            return fingerprint in self.fingerprints

        def add(self, fingerprint: str) -> None:
            self.fingerprints.append(fingerprint)

    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    store = _FakeStore()
    calls: list[dict[str, Any]] = []
    first = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}), dedupe_store=store)
    first.emit(_event("source", {"n": 1}, request_id="r1"))
    first.drain()
    assert len(calls) == 1
    assert len(store.fingerprints) == 1 and isinstance(store.fingerprints[0], str)

    # A restarted app re-solving the same store sees the fingerprint: skipped.
    sink = _RecordingSink()
    second = EventDispatcher(sink, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}), dedupe_store=store)
    second.emit(_event("source", {"n": 1}, request_id="r1"))
    second.drain()
    assert len(calls) == 1
    assert sink.events[-1]["type"] == SUBSCRIPTION_SKIPPED
    assert sink.events[-1]["reason"] == "duplicate"


def test_default_dedupe_store_stays_per_dispatcher() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    invoker = {"watcher": _sync_invoker(calls, {})}
    for _ in range(2):  # each dispatcher dedupes in its own memory, as before
        dispatcher = EventDispatcher(None, registry_subscribers(spec, invoker))
        dispatcher.emit(_event("source", {"n": 1}, request_id="r1"))
        dispatcher.drain()
    assert len(calls) == 2


def test_scope_field_takes_the_dedupe_scope_from_the_event() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(
        None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}), scope_field="request.user_id"
    )
    dispatcher.emit({**_event("source", {"n": 1}, request_id="r1"), "request": {"user_id": "u1"}})
    dispatcher.emit({**_event("source", {"n": 1}, request_id="r2"), "request": {"user_id": "u1"}})  # same scope
    dispatcher.emit({**_event("source", {"n": 1}, request_id="r3"), "request": {"user_id": "u2"}})  # other scope
    dispatcher.drain()
    assert len(calls) == 2


def test_scope_field_default_stays_request_id() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {"n": 1}, request_id="r1"))
    dispatcher.emit(_event("source", {"n": 1}, request_id="r2"))
    dispatcher.drain()
    assert len(calls) == 2  # different request ids, same payload: both dispatch, as before


def test_scope_key_callable_still_works_and_excludes_scope_field() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(
        None,
        registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}),
        scope_key=lambda event: str(event["payload"]["tenant"]),
    )
    dispatcher.emit(_event("source", {"n": 1, "tenant": "t1"}, request_id="r1"))
    dispatcher.emit(_event("source", {"n": 1, "tenant": "t1"}, request_id="r2"))  # same tenant scope
    dispatcher.drain()
    assert len(calls) == 1
    with pytest.raises(ValueError, match="scope_key"):
        EventDispatcher(None, {}, scope_key=lambda event: "", scope_field="request.user_id")


def test_fingerprint_excludes_named_payload_keys() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(
        None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}), fingerprint_excludes=["summary"]
    )
    dispatcher.emit(_event("source", {"n": 1, "summary": "first"}, request_id="r1"))
    dispatcher.emit(_event("source", {"n": 1, "summary": "second"}, request_id="r1"))  # same figures
    dispatcher.drain()
    assert len(calls) == 1


def test_without_exclusions_the_fingerprint_is_unchanged() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {"n": 1, "summary": "first"}, request_id="r1"))
    dispatcher.emit(_event("source", {"n": 1, "summary": "second"}, request_id="r1"))
    dispatcher.drain()
    assert len(calls) == 2  # free text still counts, as before


def test_skipped_event_type_renames_the_skip_event_per_subscriber() -> None:
    spec = _registry(
        source=_leaf(),
        watcher=_leaf(subscriptions=[{"source_agent": "source", "skipped_event_type": "watcher.skipped"}]),
        other=_leaf(subscriptions=[{"source_agent": "source"}]),  # the default name stays
    )
    calls: list[dict[str, Any]] = []
    sink = _RecordingSink()
    invokers = {"watcher": _sync_invoker(calls, {}), "other": _sync_invoker(calls, {})}
    dispatcher = EventDispatcher(sink, registry_subscribers(spec, invokers))
    first = _event("source", {"n": 1}, request_id="r1")
    dispatcher.emit(first)
    duplicate = _event("source", {"n": 1}, request_id="r1")
    dispatcher.emit(duplicate)
    dispatcher.drain()

    assert len(calls) == 2  # two subscribers ran once each
    types = [e["type"] for e in sink.events]
    assert "watcher.skipped" in types and "subscription.skipped" in types
    skipped = [e for e in sink.events if e["type"] == "watcher.skipped"][0]
    assert skipped["reason"] == "duplicate"
    # emit assigns event_id in place, so the duplicate is identified by id, not
    # by sink position: the loop may forward the first event's subscriber
    # outputs before the second emit's forward lands (#1748).
    forwarded = [e for e in sink.events if e["agent"] == "source" and e["type"] == "step.output"]
    assert [e["event_id"] for e in forwarded] == [first["event_id"], duplicate["event_id"]]
    assert skipped["parent_event_id"] == duplicate["event_id"]  # the duplicate event's id


def test_top_level_subscription_dispatches_like_a_leaf_one() -> None:
    spec = parse_composition_registry({
        "version": 1,
        "agents": {"source": _leaf(), "other": _leaf(), "watcher": _leaf()},
        "subscriptions": [
            {"subscriber": "watcher", "source_agent": "source", "conditions": [{"field": "n", "gt": 0}]},
        ],
    })
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {"n": 1}, request_id="r1"))
    dispatcher.drain()
    assert len(calls) == 1
    assert calls[0]["request"]["source_agent"] == "source"


def test_top_level_subscriptions_merge_with_the_leafs_own() -> None:
    spec = parse_composition_registry({
        "version": 1,
        "agents": {"a": _leaf(), "b": _leaf(), "watcher": _leaf(subscriptions=[{"source_agent": "b"}])},
        "subscriptions": [{"subscriber": "watcher", "source_agent": "a"}],
    })
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("a", {"n": 1}, request_id="r1"))  # only the top-level spec matches
    dispatcher.emit(_event("b", {"n": 1}, request_id="r2"))  # only the leaf spec matches
    dispatcher.drain()
    assert len(calls) == 2


def test_custom_skip_event_types_are_never_dispatched() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"event_type": "watcher.skipped"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {}, type_="watcher.skipped", request_id="r1"))
    dispatcher.drain()
    assert calls == []  # diagnostics never match, whatever they are named


def test_close_stops_the_loop_thread_and_a_later_emit_still_works() -> None:
    spec = _registry(source=_leaf(), watcher=_leaf(subscriptions=[{"source_agent": "source"}]))
    calls: list[dict[str, Any]] = []
    dispatcher = EventDispatcher(None, registry_subscribers(spec, {"watcher": _sync_invoker(calls, {})}))
    dispatcher.emit(_event("source", {"n": 1}, request_id="r1"))
    thread = dispatcher._thread
    assert thread is not None and thread.is_alive()
    dispatcher.close()
    assert not thread.is_alive()
    assert dispatcher._loop is None
    dispatcher.emit(_event("source", {"n": 2}, request_id="r2"))  # starts a fresh loop
    dispatcher.drain()
    # close let the pre-close dispatch finish; the post-close emit ran too
    assert [call["payload"]["n"] for call in calls] == [1, 2]
    dispatcher.close()  # idempotent
    assert dispatcher._loop is None
