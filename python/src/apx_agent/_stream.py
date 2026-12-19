"""Shared helpers for the streaming consumers of compiled graphs (#1450).

Every streaming path (``run_graph_turn``, the Responses handler, the ChatAgent
handler, ``LangGraphExecutor``) streams with ``subgraphs=True`` so nested
composite members (Handoff/Sequential/Parallel/Loop/Router) emit their tokens
and tool events live, namespaced, instead of bursting when the member finishes.
These helpers keep that shape honest: framework control-flow messages never
reach clients, and the outer graph's per-member completion echo — the same
messages replayed in one update when the member node ends — is emitted once,
not twice.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from ._agents import HandoffAgent, LoopAgent, _has_step_policy, _has_typed_output


class TurnEvent(NamedTuple):
    """One multi-mode stream item, normalized to outer/subgraph namespace."""

    namespace: tuple[str, ...]
    mode: str
    data: Any


class UpdateEvent(NamedTuple):
    """One single-mode stream item, normalized to outer/subgraph namespace."""

    namespace: tuple[str, ...]
    chunk: Any


def is_control_flow_message(msg: Any) -> bool:
    """True for framework routing messages a client must never see as text.

    Composite graphs route with synthetic tools — ``transfer_to_*`` (Handoff,
    Router) and ``finish_loop`` (Loop) — which surface in streams as an
    ``AIMessage`` tool call plus a sentinel ``ToolMessage`` (``HANDOFF:…`` /
    ``LOOP_FINISHED…``). They are routing state, not user output.
    """
    from langchain_core.messages import AIMessage, ToolMessage

    if isinstance(msg, AIMessage):
        return any(
            (name := tc.get("name") or "") == LoopAgent.FINISH_TOOL
            or name.startswith(HandoffAgent.TRANSFER_PREFIX)
            for tc in msg.tool_calls or []
        )
    if isinstance(msg, ToolMessage):
        content = msg.content
        return isinstance(content, str) and content.startswith(("HANDOFF:", "LOOP_FINISHED"))
    return False


def handoff_target(msg: Any) -> str | None:
    """The member an executed handoff transfer names, or ``None``.

    The synthetic ``transfer_to_<member>`` tool returns a ``HANDOFF:<member>``
    sentinel (plus optional context after a second colon). The sentinel
    ToolMessage streams whole — never as token chunks — so it announces the
    transfer exactly once (#1488). The transfer's AIMessage call chunk and
    LoopAgent's ``LOOP_FINISHED`` sentinel name no target and stay silent.
    """
    from langchain_core.messages import ToolMessage

    content = msg.content if isinstance(msg, ToolMessage) else None
    if isinstance(content, str) and content.startswith("HANDOFF:"):
        return content[len("HANDOFF:"):].split(":", 1)[0]
    return None


def note_namespace(seen: list[tuple[str, ...]], namespace: tuple[str, ...]) -> None:
    """Record a streamed event's namespace (non-empty ones mark subgraphs)."""
    if namespace:
        seen.append(namespace)


def turn_event(item: Any, subgraphs: bool) -> TurnEvent:
    """Normalize one multi-mode stream item to a :class:`TurnEvent`.

    ``subgraphs=True`` yields ``(namespace, mode, data)``; ``False`` yields
    ``(mode, data)``, lifted to the outer namespace here.
    """
    if subgraphs:
        namespace, mode, data = item
        return TurnEvent(namespace, mode, data)
    mode, data = item
    return TurnEvent((), mode, data)


def update_event(item: Any, subgraphs: bool) -> UpdateEvent:
    """Normalize one single-mode stream item to an :class:`UpdateEvent`."""
    if subgraphs:
        namespace, chunk = item
        return UpdateEvent(namespace, chunk)
    return UpdateEvent((), item)


def streams_live(agent: Any) -> bool:
    """Whether *agent*'s turns may stream with ``subgraphs=True``.

    Contract-protected agents (typed output, step policy) wrap their inner
    graph in a validating node whose completion update rewrites the final
    message — the raw inner text must never stream and the rewrite must not be
    treated as a replay echo. Those runs keep the pre-#1450 streaming shape.
    """
    return not (_has_typed_output(agent) or _has_step_policy(agent))


def is_completion_echo(
    seen: list[tuple[str, ...]], namespace: tuple[str, ...], node: str
) -> bool:
    """True when an ``updates`` chunk is a subgraph's completion echo.

    With ``subgraphs=True`` a member subgraph's internal node updates stream
    live under ``namespace + (f"{node}:<task>",)``; when that member node ends,
    the outer graph re-emits the member's whole message list as one update
    keyed by ``node``. The echo is identified by a previously-seen namespace
    one level deeper whose next segment names this node.
    """
    depth = len(namespace)
    return any(
        len(s) > depth
        and s[:depth] == namespace
        and s[depth].split(":", 1)[0] == node
        for s in seen
    )
