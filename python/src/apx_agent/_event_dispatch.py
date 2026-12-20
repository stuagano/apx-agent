"""Event subscriptions and their dispatcher (#1541).

A composition registry's agent leaves can declare ``subscriptions`` — pure
JSON: an ``event_type`` and/or a ``source_agent``, plus declarative payload
conditions (``equals``/``eq``, ``ne``, ``greater_than``/``gt``, ``gte``,
``lt``, ``lte``, ``in``, ``exists``, ``is_true``/``truthy`` over a possibly
dotted ``field`` path). The registry can also declare top-level
``subscriptions``, each naming its subscriber. No code lives in the registry;
:func:`registry_subscribers` pairs the declarations with invokers.

:class:`EventDispatcher` is an :class:`~apx_agent._event_sink.EventSink`
wrapper. Each event first goes to the wrapped (persisting) sink; then matching
subscribers run asynchronously, off the step that produced the event, and each
subscriber's validated output is emitted as a new ``step.output`` event
carrying ``parent_event_id``, so chains form and can be traced by ``event_id``.

Safety rules, all enforced here:

- **Dedupe** on a fingerprint of (subscriber, scope key, triggering payload);
  the scope key is the event's ``request_id`` unless the app passes
  ``scope_key=`` (a callable) or ``scope_field=`` (a possibly dotted path
  into the event, e.g. a request-context field). Payload keys named in
  ``fingerprint_excludes=`` stay out of the fingerprint, and the fingerprints
  live in a :class:`DedupeStore` — in-memory by default, or an app-provided
  store (``dedupe_store=``) so they survive a restart. A duplicate emits a
  ``subscription.skipped`` event, renamed per subscription by
  ``skipped_event_type`` (e.g. ``<subscriber>.skipped``).
- **Depth cap and cycle blocking**: a chain longer than ``max_depth`` stops
  (``subscription.skipped``, reason ``max_depth``), and a subscriber that
  already produced an event in the current chain is not invoked again
  (reason ``cycle``).
- **Async and bounded**: invocations run on a private background event loop,
  at most ``max_concurrency`` at once.
- **Failure isolation**: an input/output contract rejection or an invocation
  error emits a ``subscription.failed`` event and never raises into the
  originating request. A wrapped-sink error is logged and swallowed, like any
  failing sink.

The module is deliberately small so a downstream multi-agent app can swap in
its own dispatcher: persistence stays with the wrapped sink, and the only
contract with the app is ``Subscriber``/``registry_subscribers`` plus the
``emit`` passthrough.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import threading
import time
import uuid
from collections.abc import Collection, Coroutine, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, NamedTuple, Protocol

from pydantic import BaseModel, ValidationError

from ._composition_registry import CompositionRegistry, SubscriptionSpec, contract_model
from ._event_sink import EventSink

logger = logging.getLogger(__name__)

STEP_OUTPUT = "step.output"
SUBSCRIPTION_FAILED = "subscription.failed"
SUBSCRIPTION_SKIPPED = "subscription.skipped"
# Failed/skipped events are forwarded to the wrapped sink but never matched —
# they are diagnostics, not steps, and matching them could loop on failures.
# Per-subscription skip names (``<subscriber>.skipped``) share the suffixes.
_NON_DISPATCHABLE = frozenset({SUBSCRIPTION_FAILED, SUBSCRIPTION_SKIPPED})
_DIAGNOSTIC_SUFFIXES = (".failed", ".skipped")


def _dispatchable(event: Mapping[str, Any]) -> bool:
    type_ = event.get("type")
    if not isinstance(type_, str):
        return True  # as before: only known diagnostic type names are excluded
    return type_ not in _NON_DISPATCHABLE and not type_.endswith(_DIAGNOSTIC_SUFFIXES)

Invoker = Callable[[dict[str, Any], dict[str, Any]], Any]
"""Runs a subscriber: ``(payload, request) -> output``, sync or awaitable.

``payload`` is the triggering event's payload, validated against the
subscriber's declared ``input`` contract when one is declared. ``request``
carries the request context: ``request_id``, ``source_agent``, ``event_type``,
``parent_event_id`` and ``chain_depth``."""


@dataclass(frozen=True)
class Subscriber:
    """One subscriber: its id, declared match specs and contracts, and how to run it."""

    agent_id: str
    subscriptions: tuple[SubscriptionSpec, ...]
    input_model: type[BaseModel] | None
    output_model: type[BaseModel] | None
    invoke: Invoker


class DedupeStore(Protocol):
    """Where the dispatcher keeps seen dedupe fingerprints.

    The default :class:`InMemoryDedupeStore` forgets on restart; an app passes
    its own store (e.g. backed by its database) via ``EventDispatcher(
    dedupe_store=...)`` so fingerprints persist. Called under the dispatcher's
    lock, so a store needs no internal locking.
    """

    def has(self, fingerprint: str) -> bool: ...

    def add(self, fingerprint: str) -> None: ...


class InMemoryDedupeStore:
    """The default :class:`DedupeStore`: a process-local set of fingerprints."""

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def has(self, fingerprint: str) -> bool:
        return fingerprint in self._seen

    def add(self, fingerprint: str) -> None:
        self._seen.add(fingerprint)


def registry_subscribers(
    registry: CompositionRegistry,
    invokers: Mapping[str, Invoker],
) -> dict[str, Subscriber]:
    """Collect the registry's declared subscribers and pair each with its invoker.

    A leaf entry with ``subscriptions`` becomes a :class:`Subscriber`; its
    declared ``input``/``output`` contracts become the validated
    input/output models. Every subscriber needs an entry in ``invokers`` —
    only the app knows how to run its agents (model, workspace, serving
    path), so the dispatcher takes callables, not agent objects.

    :raises ValueError: If a declaring entry has no invoker, naming the entry.
    """
    subscribers: dict[str, Subscriber] = {}
    top_level: dict[str, list[SubscriptionSpec]] = {}
    for declared in registry.subscriptions or ():
        top_level.setdefault(declared.subscriber, []).append(declared)
    for agent_id, entry in registry.agents.items():
        specs = [*(entry.subscriptions or ()), *top_level.get(agent_id, ())]
        if not specs:
            continue
        invoker = invokers.get(agent_id)
        if invoker is None:
            raise ValueError(
                f"subscribers.{agent_id}: declares subscriptions but no invoker was provided"
            )
        subscribers[agent_id] = Subscriber(
            agent_id=agent_id,
            subscriptions=tuple(specs),
            input_model=(
                contract_model(entry.input, name_hint=f"{agent_id}_input")
                if entry.input is not None
                else None
            ),
            output_model=(
                contract_model(entry.output, name_hint=f"{agent_id}_output")
                if entry.output is not None
                else None
            ),
            invoke=invoker,
        )
    return subscribers


@dataclass(frozen=True)
class _Chain:
    """Where an event sits in a dispatch chain."""

    scope: str
    """Dedupe scope this chain runs in (the root event's scope key)."""
    depth: int = 0
    """Subscriber hops between this event and the turn's own step outputs."""
    agents: frozenset[str] = frozenset()
    """Agents that already produced an event in this chain — cycle blocking."""


def _new_event_id() -> str:
    return f"evt-{uuid.uuid4().hex[:12]}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _request_scope(event: dict[str, Any]) -> str:
    """Default dedupe scope: the served turn's request id (empty when untraced)."""
    request_id = event.get("request_id")
    return request_id if isinstance(request_id, str) else ""


def _event_field_scope(field: str) -> Callable[[dict[str, Any]], str]:
    """Dedupe scope from a (possibly dotted) event field, e.g. a request context."""

    def scope(event: dict[str, Any]) -> str:
        value, found = _resolve_field(event, field)
        if not found or value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    return scope


class _Resolved(NamedTuple):
    """A resolved payload field: its value, and whether the path exists."""

    value: Any
    found: bool


def _resolve_field(payload: Mapping[str, Any], field: str) -> _Resolved:
    """Resolve a condition/scope ``field`` against a mapping.

    A literal top-level key wins (keys containing dots keep working); a dotted
    path then resolves through nested mappings. A missing segment resolves to
    ``(None, False)``, never an error.
    """
    if field in payload:
        return _Resolved(payload[field], True)
    if "." not in field:
        return _Resolved(None, False)
    current: Any = payload
    for segment in field.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return _Resolved(None, False)
        current = current[segment]
    return _Resolved(current, True)


def _equals(value: Any, expected: Any) -> bool:
    if isinstance(expected, bool) != isinstance(value, bool):
        return False  # Python equality would make True == 1; the registry means types
    return value == expected


_COMPARATORS = frozenset(
    {"equals", "eq", "ne", "greater_than", "gt", "gte", "lt", "lte", "in_", "is_true", "truthy"}
)


def _matches(event: Mapping[str, Any], spec: SubscriptionSpec) -> bool:
    if spec.event_type is not None and event.get("type") != spec.event_type:
        return False
    if spec.source_agent is not None and event.get("agent") != spec.source_agent:
        return False
    payload = event.get("payload")
    for condition in spec.conditions:
        value, found = _resolve_field(payload if isinstance(payload, Mapping) else {}, condition.field)
        if not _condition_holds(value, found, condition):
            return False
    return True


def _condition_holds(value: Any, found: bool, condition: Any) -> bool:
    if "exists" in condition.model_fields_set:
        return found is condition.exists
    if not found:
        return False  # a missing payload field never matches, as before
    name = next(name for name in condition.model_fields_set if name in _COMPARATORS)
    expected = getattr(condition, name)
    if name in ("equals", "eq"):
        return _equals(value, expected)
    if name == "ne":
        return not _equals(value, expected)
    if name == "in_":
        return any(_equals(value, item) for item in expected)
    if name in ("is_true", "truthy"):
        return value is expected
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False  # ordering comparators match numbers only
    if name in ("greater_than", "gt"):
        return value > expected
    if name == "gte":
        return value >= expected
    if name == "lt":
        return value < expected
    return value <= expected  # lte


class EventDispatcher:
    """An :class:`~apx_agent._event_sink.EventSink` that dispatches subscribers.

    Wrap the app's persisting sink and declare the wrapper as the agent's
    ``event_sink`` (or set it in the ``EVENT_SINK`` contextvar)::

        dispatcher = EventDispatcher(persisting_sink, registry_subscribers(spec, invokers))
        root.configure(event_sink=dispatcher)

    ``emit`` forwards the event to the wrapped sink first, then schedules
    matching and invocation on a private background loop, so the step that
    produced the event never waits on a subscriber. Each matching subscriber
    is invoked with ``(payload, request)``; its validated output becomes a new
    ``step.output`` event with ``parent_event_id``, dispatched like any other
    event. ``emit`` never raises.

    Optional constructor arguments, all defaulting to the behavior above:
    ``dedupe_store=`` persists dedupe fingerprints in an app-provided
    :class:`DedupeStore`, ``scope_field=`` takes the dedupe scope from a
    (possibly dotted) event field instead of ``request_id``, and
    ``fingerprint_excludes=`` names payload keys that stay out of the
    fingerprint. ``scope_key=`` (a callable) keeps working; pass it or
    ``scope_field=``, not both.
    """

    def __init__(
        self,
        sink: EventSink | None,
        subscribers: Mapping[str, Subscriber] | None = None,
        *,
        max_depth: int = 8,
        max_concurrency: int = 4,
        scope_key: Callable[[dict[str, Any]], str] | None = None,
        scope_field: str | None = None,
        dedupe_store: DedupeStore | None = None,
        fingerprint_excludes: Collection[str] | None = None,
    ) -> None:
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if scope_key is not None and scope_field is not None:
            raise ValueError("pass only one of scope_key= or scope_field=")
        if scope_field is not None and not scope_field:
            raise ValueError("scope_field must be a non-empty field path")
        self._sink = sink
        self._subscribers: dict[str, Subscriber] = dict(subscribers or {})
        self._max_depth = max_depth
        self._max_concurrency = max_concurrency
        self._scope_key = scope_key or (_event_field_scope(scope_field) if scope_field else _request_scope)
        self._dedupe: DedupeStore = dedupe_store if dedupe_store is not None else InMemoryDedupeStore()
        self._fingerprint_excludes = frozenset(fingerprint_excludes or ())
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pending: set[Future[None]] = set()
        self._sem: asyncio.Semaphore | None = None

    # -- EventSink protocol -------------------------------------------------

    def emit(self, event: dict[str, Any]) -> None:
        """Receive one event: forward it, then dispatch its subscribers."""
        # The producing agent counts as "already in the chain", so a
        # self-subscription cannot loop on its own output.
        agents = {event["agent"]} if isinstance(event.get("agent"), str) else set()
        self._emit(event, _Chain(scope=self._scope_key(event), agents=frozenset(agents)))

    # -- Wiring -------------------------------------------------------------

    def _emit(self, event: dict[str, Any], chain: _Chain) -> None:
        event.setdefault("event_id", _new_event_id())
        self._forward(event)
        if not _dispatchable(event) or not self._subscribers:
            return
        self._schedule(self._dispatch(event, chain))

    def _forward(self, event: dict[str, Any]) -> None:
        if self._sink is None:
            return
        try:
            self._sink.emit(event)
        except Exception:
            logger.warning(
                "event dispatcher: wrapped sink %s failed on %s for agent %r; continuing dispatch",
                type(self._sink).__name__, event.get("type"), event.get("agent"), exc_info=True,
            )

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                loop = asyncio.new_event_loop()
                thread = threading.Thread(target=loop.run_forever, name="apx-event-dispatch", daemon=True)
                thread.start()
                self._loop = loop
                self._thread = thread
            return self._loop

    def _schedule(self, coro: Coroutine[Any, Any, None]) -> None:
        future = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        self._pending.add(future)
        future.add_done_callback(self._pending.discard)

    def drain(self, timeout: float = 60.0) -> None:
        """Wait for every scheduled dispatch — and the chains it started — to settle.

        For tests and graceful shutdown. Dispatch never raises, so the waited
        futures carry no errors; chains settle because depth and cycles are
        capped.
        """
        deadline = time.monotonic() + timeout
        while self._pending:
            for future in list(self._pending):
                future.result(max(0.0, deadline - time.monotonic()))

    def close(self) -> None:
        """Stop the background dispatch loop thread, if one is running.

        Idempotent, for tests and graceful shutdown: lets the loop finish
        everything already scheduled (chains included — depth and cycles are
        capped), then stops the thread. A later :meth:`emit` starts a fresh
        loop. Assumes no concurrent :meth:`emit`.
        """
        with self._lock:
            loop, thread = self._loop, self._thread
        if loop is None or loop.is_closed():
            return
        # Let the loop run out everything scheduled so far, chains included:
        # every scheduled dispatch tracks a future in _pending, so once it is
        # empty after a round-trip no task can queue more work (depth-capped).
        deadline = time.monotonic() + 5
        while self._pending and time.monotonic() < deadline:
            idle = threading.Event()
            try:
                loop.call_soon_threadsafe(idle.set)
            except RuntimeError:
                break  # the loop thread already exited
            if not idle.wait(timeout=max(0.0, deadline - time.monotonic())):
                break  # loop stuck; stop it below anyway
        with self._lock:  # only now: queued tasks still see the same loop in _ensure_loop
            self._loop = None
            self._thread = None
        self._pending.clear()
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass  # the loop thread already exited
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        try:
            loop.close()
        except RuntimeError:
            pass  # still running; the daemon thread dies with the process

    # -- Dispatch -----------------------------------------------------------

    async def _dispatch(self, event: dict[str, Any], chain: _Chain) -> None:
        try:
            self._dispatch_matching(event, chain)
        except Exception:
            # Belt and braces: a bug here must not surface as an unretrieved
            # future exception, and must never reach the originating request.
            logger.warning("event dispatcher: dispatch failed; continuing", exc_info=True)

    def _dispatch_matching(self, event: dict[str, Any], chain: _Chain) -> None:
        if chain.depth >= self._max_depth:
            self._skipped(event, "max_depth", f"chain depth reached {self._max_depth}")
            return
        for subscriber in self._subscribers.values():
            matched = next((spec for spec in subscriber.subscriptions if _matches(event, spec)), None)
            if matched is None:
                continue
            skip_type = matched.skipped_event_type or SUBSCRIPTION_SKIPPED
            if subscriber.agent_id in chain.agents:
                self._skipped(event, "cycle", f"{subscriber.agent_id!r} already ran in this chain", skip_type)
                continue
            if not self._claim(subscriber.agent_id, chain.scope, event.get("payload")):
                self._skipped(
                    event, "duplicate",
                    f"{subscriber.agent_id!r} already dispatched this payload in scope {chain.scope!r}",
                    skip_type,
                )
                continue
            self._schedule(self._invoke(event, subscriber, chain))

    def _fingerprint(self, subscriber_id: str, scope: str, payload: Any) -> str:
        material: Any = payload
        if self._fingerprint_excludes and isinstance(payload, Mapping):
            material = {key: value for key, value in payload.items() if key not in self._fingerprint_excludes}
        return hashlib.sha256(
            json.dumps([subscriber_id, scope, material], sort_keys=True, default=repr).encode()
        ).hexdigest()

    def _claim(self, subscriber_id: str, scope: str, payload: Any) -> bool:
        fingerprint = self._fingerprint(subscriber_id, scope, payload)
        with self._lock:
            if self._dedupe.has(fingerprint):
                return False
            self._dedupe.add(fingerprint)
            return True

    async def _invoke(self, event: dict[str, Any], subscriber: Subscriber, chain: _Chain) -> None:
        request = {
            "request_id": event.get("request_id"),
            "source_agent": event.get("agent"),
            "event_type": event.get("type"),
            "parent_event_id": event.get("event_id"),
            "chain_depth": chain.depth,
        }
        sem = self._sem
        if sem is None:  # created on the background loop, where every acquire happens
            sem = self._sem = asyncio.Semaphore(self._max_concurrency)
        try:
            async with sem:
                output = await self._run(event, subscriber, request)
        except _ContractError as exc:
            self._failed(event, subscriber, request, str(exc))
            return
        except Exception as exc:
            self._failed(event, subscriber, request, f"invocation failed: {exc}")
            return
        # The subscriber's validated output is a step output like any other:
        # forwarded to the wrapped sink, then matched for the next hop.
        self._emit(
            {
                "agent": subscriber.agent_id,
                "type": STEP_OUTPUT,
                "payload": output,
                "request_id": event.get("request_id"),
                "ts": _now(),
                "parent_event_id": event.get("event_id"),
            },
            _Chain(scope=chain.scope, depth=chain.depth + 1, agents=chain.agents | {subscriber.agent_id}),
        )

    async def _run(self, event: dict[str, Any], subscriber: Subscriber, request: dict[str, Any]) -> Any:
        payload: Any = event.get("payload")
        if subscriber.input_model is not None:
            try:
                payload = subscriber.input_model.model_validate(payload).model_dump()
            except ValidationError as exc:
                raise _ContractError(f"input contract rejected the payload: {exc}") from exc
        output = subscriber.invoke(payload, request)
        if inspect.isawaitable(output):
            output = await output
        if subscriber.output_model is not None:
            try:
                return subscriber.output_model.model_validate(output).model_dump()
            except ValidationError as exc:
                raise _ContractError(f"output contract rejected the result: {exc}") from exc
        if not isinstance(output, dict):
            raise _ContractError(
                "subscriber output must be a JSON object when no output contract is declared"
            )
        return output

    # -- Diagnostic events --------------------------------------------------

    def _failed(
        self, event: dict[str, Any], subscriber: Subscriber, request: dict[str, Any], error: str
    ) -> None:
        self._forward({
            "agent": subscriber.agent_id,
            "type": SUBSCRIPTION_FAILED,
            "payload": {},
            "error": error,
            "request_id": request["request_id"],
            "ts": _now(),
            "event_id": _new_event_id(),
            "parent_event_id": event.get("event_id"),
        })
        logger.warning("event dispatcher: subscriber %r failed: %s", subscriber.agent_id, error)

    def _skipped(self, event: dict[str, Any], reason: str, detail: str, type_: str = SUBSCRIPTION_SKIPPED) -> None:
        self._forward({
            "agent": event.get("agent"),
            "type": type_,
            "payload": {},
            "reason": reason,
            "detail": detail,
            "request_id": event.get("request_id"),
            "ts": _now(),
            "event_id": _new_event_id(),
            "parent_event_id": event.get("event_id"),
        })


class _ContractError(Exception):
    """A subscriber's declared input or output contract rejected the data."""
