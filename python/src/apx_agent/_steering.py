"""Steering: deliver new input to a conversation while its turn is running (#1404).

A caller submits a steering message with :func:`steer`. While the turn is
running the message waits in a per-conversation, per-process inbox; the
running turn drains it at the next safe loop boundary — ``before_model`` in
the compiled graph, i.e. between model calls and always after a tool batch
has fully returned, never in the middle of a tool call. The drained message
enters the graph state as a ``HumanMessage`` and is persisted with the turn's
other new messages, in application order.

A message submitted when no turn is running is reported ``queued`` and is
drained at the next turn's first loop boundary — never silently dropped.

Ownership: only the conversation's principal may steer it. The owner is
recorded when the served turn starts (:meth:`SteeringRegistry.begin_turn`);
for principal-namespaced conversation ids (``scope_session_key``, #491) a
claim is also verifiable statelessly from the id itself, so the owner can
still queue a message after a process restart.

The inbox is per-process: mid-turn steering reaches a turn running in the
same process. A durable, cross-process inbox needs store-level methods —
deferred until a host needs it.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Literal

from ._audit import hash_for_audit
from ._conversation import ConversationNotFoundError

SteeringStatus = Literal["pending", "queued"]
"""``pending``: a turn is running; the message drains at its next loop
boundary. ``queued``: no turn is running; the message drains at the next
turn's first loop boundary."""


class SteeringForbiddenError(PermissionError):
    """The caller does not own the conversation they tried to steer."""


@dataclass(frozen=True)
class SteeringReceipt:
    """What :func:`steer` returns to the sender.

    :param message_id: Unique id of the accepted steering message.
    :param conversation_id: The conversation the message waits for.
    :param status: :data:`SteeringStatus` — where the message will apply.
    """

    message_id: str
    conversation_id: str
    status: SteeringStatus


@dataclass(frozen=True)
class PendingSteering:
    """One accepted steering message waiting in a conversation's inbox.

    :param message_id: Unique id, also used for the injected message's id.
    :param content: The steering text, injected as a ``HumanMessage``.
    :param principal: The owner who submitted it (audit only).
    :param enqueued_at: Unix epoch seconds of acceptance.
    """

    message_id: str
    content: str
    principal: str | None
    enqueued_at: float


_UNKNOWN = object()
"""Sentinel for "no recorded owner" — distinct from owner ``None`` (local dev)."""


def _namespace_claim_matches(conversation_id: str, principal: str | None) -> bool:
    """Verify a principal claim against a principal-namespaced conversation id.

    ``scope_session_key`` (#491) rewrites the session id to
    ``"{hash}:{raw_id}"`` where the hash is of the OBO principal. The hash is
    one-way, but a claimant's principal can be hashed and compared — the same
    isolation guarantee the session key itself relies on.
    """
    if not principal:
        return False
    ns, sep, _raw = conversation_id.partition(":")
    return bool(sep) and ns == hash_for_audit(principal)


class SteeringRegistry:
    """Process-wide registry of conversation owners, running turns, and inboxes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[str, str | None] = {}
        self._active: dict[str, int] = {}
        self._inbox: dict[str, deque[PendingSteering]] = {}

    def begin_turn(self, conversation_id: str, principal: str | None) -> None:
        """Mark a turn running and record its principal as the owner.

        The first turn seen for a conversation fixes the owner; later turns
        with the same principal re-register identically. Concurrent turns of
        one conversation are ref-counted.
        """
        with self._lock:
            self._owners.setdefault(conversation_id, principal)
            self._active[conversation_id] = self._active.get(conversation_id, 0) + 1

    def end_turn(self, conversation_id: str) -> None:
        """Mark one turn finished. Owner and queued inbox survive for the next turn."""
        with self._lock:
            remaining = self._active.get(conversation_id, 0) - 1
            if remaining > 0:
                self._active[conversation_id] = remaining
            else:
                self._active.pop(conversation_id, None)

    def submit(
        self, conversation_id: str, content: str, principal: str | None
    ) -> SteeringReceipt:
        """Accept a steering message after the ownership check.

        :raises ConversationNotFoundError: The conversation is unknown to this
            process and the principal claim does not match its namespaced id.
        :raises SteeringForbiddenError: The conversation has a different owner.
        """
        if not content.strip():
            raise ValueError("steering content must be non-empty")
        with self._lock:
            owner = self._owners.get(conversation_id, _UNKNOWN)
            if owner is _UNKNOWN:
                if not _namespace_claim_matches(conversation_id, principal):
                    raise ConversationNotFoundError(
                        f"no such conversation: {conversation_id!r}"
                    )
                owner = principal
                self._owners[conversation_id] = principal
            if owner != principal:
                raise SteeringForbiddenError(
                    f"conversation {conversation_id!r} is owned by another principal"
                )
            pending = PendingSteering(
                message_id=f"steer_{uuid.uuid4().hex[:12]}",
                content=content,
                principal=principal,
                enqueued_at=time.time(),
            )
            self._inbox.setdefault(conversation_id, deque()).append(pending)
            status: SteeringStatus = (
                "pending" if self._active.get(conversation_id, 0) > 0 else "queued"
            )
            return SteeringReceipt(
                message_id=pending.message_id,
                conversation_id=conversation_id,
                status=status,
            )

    def drain(self, conversation_id: str) -> list[PendingSteering]:
        """Pop every pending message for the conversation, in submission order."""
        with self._lock:
            inbox = self._inbox.pop(conversation_id, None)
        return list(inbox) if inbox else []


@dataclass(frozen=True)
class SteeringDrain:
    """The read handle the compiled graph's steering middleware drains through."""

    registry: SteeringRegistry
    conversation_id: str

    def drain(self) -> list[PendingSteering]:
        """Pop this conversation's pending steering messages, in order."""
        return self.registry.drain(self.conversation_id)


DEFAULT_REGISTRY = SteeringRegistry()
"""Process-wide registry shared by the served turn and any steering endpoint."""


def steer(
    conversation_id: str,
    content: str,
    *,
    principal: str | None,
    registry: SteeringRegistry | None = None,
) -> SteeringReceipt:
    """Submit a steering message for a conversation.

    The returned receipt's ``status`` tells the sender where the message will
    apply — never silently dropped. Only the conversation's owner may steer it.

    :param conversation_id: The served (principal-namespaced) conversation id.
    :param content: The steering text, delivered to the model as a user message.
    :param principal: The caller's OBO user id; must own the conversation.
    :param registry: Override for tests; defaults to :data:`DEFAULT_REGISTRY`.
    """
    reg = registry if registry is not None else DEFAULT_REGISTRY
    return reg.submit(conversation_id, content, principal)
