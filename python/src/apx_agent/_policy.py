"""Policy primitives — ALLOW / ASK / DENY governance for agent actions.

Extends the binary guard model (allow / raise) in :mod:`._guards` with a
three-verdict policy system modeled on the omniagents policy design:

* **ALLOW** — the action proceeds.
* **DENY** — the action is blocked; the agent receives an error.
* **ASK** — the action pauses for human approval. The tool call aborts
  with a structured "approval required" message that the LLM relays to
  the user; once the user approves (via :class:`ApprovalStore`), the
  agent's retry of the same call is allowed through.

Policies compose with max-action semantics: DENY beats ASK beats ALLOW.
A policy may abstain by returning ``None``.

Two policy types are provided:

* :class:`FunctionPolicy` — wraps a Python callable.
* :class:`PromptPolicy` — sends the action to an LLM classifier with a
  natural-language rubric and parses the verdict.

The bridge into the existing agent loop is :class:`PolicyGate`. One gate
instance covers all four lifecycle phases — wire each phase onto the
hook surface the agent already has::

    gate = PolicyGate([...], label_schema=LabelSchema({...}))
    agent = Agent(
        tools=[...],
        before_tool=gate,                          # tool_call phase
        after_tool=gate.check_tool_result,         # tool_result phase
        input_guardrails=[gate.check_input],       # request (input) phase
        output_guardrails=[gate.check_output],     # response (output) phase
    )

ASK suspends for human approval only at the tool-call phase; at the
input, tool-result and output phases ASK degrades to a block
(fail-closed — an unreadable situation must not become a silent ALLOW).
Labels set by policy results accumulate on the gate, monotonic per the
declared :class:`LabelSchema`, and are visible to policies in later
phases of the same conversation via ``PolicyEvent.labels``. Every policy
evaluation is recorded on :attr:`PolicyGate.decisions` for audit.

ASK semantics (turn-boundary approval):

1. A policy returns ASK → the gate records a pending approval in its
   :class:`ApprovalStore` and raises :class:`ApprovalRequired`. The tool
   call fails with a message containing the approval ID.
2. The LLM sees the tool error and relays the approval request to the
   user in its reply.
3. The user approves with ``store.approve(approval_id)`` (surfaced via
   an API endpoint or UI control by the embedding application).
4. The agent retries the same tool call (same name + arguments). The
   gate finds the granted approval, consumes it (one-shot), and allows
   the call without re-evaluating ASK policies.

True mid-turn suspension (LangGraph ``interrupt()`` + checkpointer) is a
future enhancement; this module deliberately implements the simpler
turn-boundary flow that works with the existing stateless serving layer.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Callable, Iterable, Mapping, Sequence

from ._clock import _now as _utc_now_iso

logger = logging.getLogger(__name__)


# Phases a policy can intercept: "request" is the input (user messages),
# "response" the output (the agent's reply), "tool_call" before a tool
# runs and "tool_result" after it returns. PolicyGate wires all four.
POLICY_PHASES = ("request", "response", "tool_call", "tool_result")


class PolicyAction(IntEnum):
    """Verdict severity, ordered so ``max()`` implements composition.

    DENY beats ASK beats ALLOW — composing a list of results takes the
    maximum action across them.
    """

    ALLOW = 0
    ASK = 1
    DENY = 2


@dataclass
class PolicyResult:
    """Outcome of a single policy evaluation.

    :param action: The verdict — :class:`PolicyAction` ALLOW / ASK / DENY.
    :param reason: Optional human-readable explanation, surfaced to the
        user when the action is ASK or DENY,
        e.g. ``"Sending email to an external domain requires approval."``.
    :param set_labels: Labels to attach to the session as a side effect,
        e.g. ``{"risk": "high", "topic": "finance"}``. Merged across
        composed policies (later policies win on key conflicts).
    :param attrs: Extra audit attributes to stamp alongside the verdict
        on the active trace span (and to carry on the gate's
        :class:`PolicyDecision` record) when the action is ASK or DENY,
        e.g. ``{"policy_rule": "uc_tag:apx_approval=required"}``. Keys
        must be valid :meth:`._audit.set_audit_attrs` short names.
    """

    action: PolicyAction
    reason: str | None = None
    set_labels: dict[str, str] = field(default_factory=dict)
    attrs: dict[str, str] = field(default_factory=dict)


@dataclass
class PolicyEvent:
    """The action under evaluation, passed to every policy.

    :param phase: Which lifecycle point fired — one of
        :data:`POLICY_PHASES`, e.g. ``"tool_call"``.
    :param tool_name: Tool being invoked when phase is ``tool_call`` /
        ``tool_result``, e.g. ``"send_email"``. ``None`` for request /
        response phases.
    :param arguments: Tool arguments for ``tool_call`` phase,
        e.g. ``{"to": "bob@example.com", "subject": "hi"}``. ``None``
        when not applicable.
    :param content: Message text for ``request`` / ``response`` phases,
        the tool's rendered output for ``tool_result``. ``None`` for the
        ``tool_call`` phase.
    :param context: Free-form caller context (principal, session id,
        usage counters). Empty dict when the caller has nothing to add.
    :param labels: The conversation's current labels — set by policies in
        earlier phases (or earlier in this phase), monotonic per the
        gate's :class:`LabelSchema`. This is how a policy in one phase
        restricts what later phases may do, e.g. a ``tool_result`` policy
        marks the conversation ``sensitivity=pii`` and a ``response``
        policy refuses to leak it. Empty dict when nothing is set yet.
    """

    phase: str
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    content: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)


class LabelSchema:
    """Declared monotonicity for conversation labels.

    Labels let a policy in one phase restrict what later phases may do:
    a ``tool_result`` policy marks the conversation ``sensitivity=pii``,
    and a ``response`` policy seeing that label refuses to leak. Monotonic
    means a label never de-escalates within the conversation:

    * A label declared in ``orders`` may only move *forward* along its
      declared sequence — ``{"risk": ("low", "medium", "high")}`` allows
      low → high but never high → low.
    * An undeclared label is set-once: the first value sticks.

    :param orders: Label name → allowed values in escalating order,
        e.g. ``{"sensitivity": ("public", "internal", "pii")}``.
    """

    def __init__(self, orders: dict[str, Sequence[str]]) -> None:
        self.orders: dict[str, tuple[str, ...]] = {}
        for key, values in orders.items():
            seq = tuple(values)
            if not seq:
                raise ValueError(f"Label {key!r} declares an empty order")
            if len(set(seq)) != len(seq):
                raise ValueError(f"Label {key!r} order has duplicates: {seq}")
            self.orders[key] = seq

    def merge(self, current: dict[str, str], updates: dict[str, str]) -> dict[str, str]:
        """Merge *updates* into *current* under the monotonic rules.

        :param current: The conversation's labels so far.
        :param updates: The labels a policy result wants to set.
        :returns: A new dict; *current* is not mutated.
        :raises ValueError: When an update gives a declared label a value
            outside its declared order — a policy/schema mismatch is a
            misconfiguration and fails loud, not a silent clamp.
        """
        merged = dict(current)
        for key, value in updates.items():
            order = self.orders.get(key)
            if order is None:
                merged.setdefault(key, value)
                continue
            if value not in order:
                raise ValueError(
                    f"Label {key!r} value {value!r} is not in its declared order {order}"
                )
            existing = merged.get(key)
            if existing is None or order.index(value) >= order.index(existing):
                merged[key] = value
        return merged


@dataclass
class PolicyDecision:
    """Audit record of one policy evaluation.

    :param phase: The phase the policy fired at, e.g. ``"tool_call"``.
    :param policy: The policy's display name, e.g. ``"no_external_email"``.
    :param action: The verdict — ALLOW / ASK / DENY.
    :param reason: The policy's reason, when it gave one.
    :param set_labels: Label changes this result requested (as returned by
        the policy, before the schema's monotonic merge).
    :param attrs: The result's audit attributes (see
        :class:`PolicyResult`), recorded verbatim.
    :param decided_at: ISO-8601 UTC timestamp of the evaluation.
    """

    phase: str
    policy: str
    action: PolicyAction
    reason: str | None = None
    set_labels: dict[str, str] = field(default_factory=dict)
    attrs: dict[str, str] = field(default_factory=dict)
    decided_at: str = field(default_factory=_utc_now_iso)


class FunctionPolicy:
    """A policy backed by a Python callable.

    The callable receives a :class:`PolicyEvent` and returns a
    :class:`PolicyResult` or ``None`` to abstain.

    :param fn: The evaluator,
        e.g. ``lambda ev: PolicyResult(PolicyAction.DENY) if ev.tool_name == "rm" else None``.
    :param phases: Which phases this policy applies to. Defaults to
        ``("tool_call",)`` — the only phase the MVP gate fires.
    :param name: Optional display name for logs and reasons. Falls back
        to the callable's ``__name__``.
    """

    def __init__(
        self,
        fn: Callable[[PolicyEvent], PolicyResult | None],
        *,
        phases: Sequence[str] = ("tool_call",),
        name: str | None = None,
    ) -> None:
        bad = [p for p in phases if p not in POLICY_PHASES]
        if bad:
            raise ValueError(f"Unknown policy phase(s): {bad}. Valid: {POLICY_PHASES}")
        self._fn = fn
        self.phases = tuple(phases)
        self.name = name or getattr(fn, "__name__", "function_policy")

    def evaluate(self, event: PolicyEvent) -> PolicyResult | None:
        """Run the wrapped callable for *event*.

        :param event: The action under evaluation.
        :returns: The callable's verdict, or ``None`` when the event's
            phase isn't in this policy's ``phases`` (abstain).
        """
        if event.phase not in self.phases:
            return None
        return self._fn(event)


_PROMPT_POLICY_SYSTEM = """\
You are a security policy classifier for an AI agent. Evaluate whether the
following agent action complies with the policy rubric.

Respond with EXACTLY one word on the first line: ALLOW, ASK, or DENY.
- ALLOW: the action clearly complies with the rubric.
- ASK: the action is ambiguous or consequential enough that a human should approve it.
- DENY: the action clearly violates the rubric.
Optionally add a one-sentence reason on the second line."""


class PromptPolicy:
    """A policy that classifies actions with an LLM against a rubric.

    Sends the event (tool name + arguments, or message content) together
    with a natural-language rubric to a serving endpoint and parses the
    one-word verdict from the response.

    Fail-closed by design: if the LLM call fails or the response cannot
    be parsed into a verdict, the policy returns DENY with the failure
    in the reason. For a governance primitive, an unreadable verdict
    must not silently become ALLOW.

    :param rubric: The natural-language rule,
        e.g. ``"Deny if the agent is about to send email to a domain other than example.com."``.
    :param model: Databricks serving endpoint for the classifier,
        e.g. ``"databricks-claude-sonnet-4-6"``. A small/cheap model is
        recommended — this runs on every gated action.
    :param phases: Which phases this policy applies to. Defaults to
        ``("tool_call",)``.
    :param name: Optional display name for logs and reasons.
    """

    def __init__(
        self,
        rubric: str,
        *,
        model: str,
        phases: Sequence[str] = ("tool_call",),
        name: str | None = None,
    ) -> None:
        bad = [p for p in phases if p not in POLICY_PHASES]
        if bad:
            raise ValueError(f"Unknown policy phase(s): {bad}. Valid: {POLICY_PHASES}")
        self.rubric = rubric
        self.model = model
        self.phases = tuple(phases)
        self.name = name or "prompt_policy"

    def _build_user_message(self, event: PolicyEvent) -> str:
        """Render *event* into the classifier's user prompt.

        :param event: The action under evaluation.
        :returns: A prompt string containing the rubric and a JSON
            rendering of the action.
        """
        if event.phase == "tool_result":
            # The classifier must see what the tool returned — that output
            # is exactly what a tool_result policy judges.
            action_desc = json.dumps(
                {
                    "tool": event.tool_name,
                    "arguments": event.arguments,
                    "result": event.content,
                },
                default=str,
            )
        elif event.phase == "tool_call":
            action_desc = json.dumps(
                {"tool": event.tool_name, "arguments": event.arguments},
                default=str,
            )
        else:
            action_desc = json.dumps({"content": event.content}, default=str)
        return (
            f"POLICY RUBRIC:\n{self.rubric}\n\n"
            f"AGENT ACTION (phase={event.phase}):\n{action_desc}"
        )

    def evaluate(self, event: PolicyEvent) -> PolicyResult | None:
        """Classify *event* against the rubric via the LLM.

        :param event: The action under evaluation.
        :returns: The parsed verdict, or ``None`` when the event's phase
            isn't in this policy's ``phases`` (abstain). LLM/parse
            failures return DENY (fail-closed), never ``None``.
        """
        if event.phase not in self.phases:
            return None

        from ._llm import get_llm

        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            llm = get_llm(self.model)
            response = llm.invoke([
                SystemMessage(content=_PROMPT_POLICY_SYSTEM),
                HumanMessage(content=self._build_user_message(event)),
            ])
            text = str(getattr(response, "content", response) or "")
        except Exception as exc:
            # Fail-closed: a classifier outage must not become a silent ALLOW.
            logger.exception("PromptPolicy %r LLM call failed", self.name)
            return PolicyResult(
                action=PolicyAction.DENY,
                reason=f"Policy classifier unavailable ({exc}); denying by default.",
            )

        return self._parse_verdict(text)

    def _parse_verdict(self, text: str) -> PolicyResult:
        """Extract the one-word verdict from the classifier response.

        :param text: Raw LLM response text. The verdict is expected as
            the first word of the first non-empty line; the second line
            (when present) is taken as the reason.
        :returns: The parsed :class:`PolicyResult`. Unparseable text
            returns DENY (fail-closed).
        """
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        first_word = lines[0].split()[0].upper().strip(".:,") if lines else ""
        reason = lines[1] if len(lines) > 1 else None
        verdicts = {
            "ALLOW": PolicyAction.ALLOW,
            "ASK": PolicyAction.ASK,
            "DENY": PolicyAction.DENY,
        }
        if first_word in verdicts:
            return PolicyResult(action=verdicts[first_word], reason=reason)
        # Fail-closed on garbage output.
        return PolicyResult(
            action=PolicyAction.DENY,
            reason=f"Policy classifier returned unparseable verdict: {text[:120]!r}",
        )


# ---------------------------------------------------------------------------
# Tag-driven rules from Unity Catalog (#1434)
# ---------------------------------------------------------------------------


# The tag convention: owners mark the UC object a tool is bound to (the
# ``catalog.schema.function``) with lowercase ``apx_``-prefixed tags, so the
# approval requirement is governed with the tool in Unity Catalog instead of
# being copied into each agent's configuration. PolicyGate reads them and
# applies the matching ASK rule locally.
UC_RISK_TAG = "apx_risk"  # low | medium | high — escalating
UC_APPROVAL_TAG = "apx_approval"  # "required" — every call needs approval
UC_RISK_ORDER: tuple[str, ...] = ("low", "medium", "high")
UC_APPROVAL_REQUIRED = "required"


class UCTagPolicy:
    """A policy that applies ASK rules read from Unity Catalog object tags.

    Owners tag the UC object a tool is bound to with the ``apx_risk`` /
    ``apx_approval`` convention; this policy reads the tags through
    *tag_reader* and asks for approval when the object requires it. The
    rule lives with the tool in Unity Catalog, not in each agent's config.

    :param tag_reader: ``Callable[[str], Mapping[str, str] | None]`` —
        given a three-part UC name, returns its tags as
        ``{tag_key: tag_value}``, or ``None`` when the tags cannot be
        read. :func:`apx_agent.uc_tag_reader` builds one from a
        workspace client.
    :param tool_uc_names: Tool name → UC object name for the tools this
        policy governs, e.g. ``{"send_email": "main.tools.send_email"}``.
        :func:`apx_agent.tool_uc_names` builds the mapping from an
        agent's bound tools. Tools absent from the mapping are not
        tag-governed — the policy abstains and other policies decide.
    :param ask_at: The ``apx_risk`` level that triggers ASK — a tool
        tagged at or above it requires approval. One of
        ``"low"`` / ``"medium"`` / ``"high"`` (default ``"high"``).
    :param name: Display name for logs, decisions and reasons.

    Fail-closed: when the tags cannot be read, or carry a value outside
    the convention, the policy returns ASK — the call requires a human
    decision, never a silent allow. A readable object with no governing
    tag abstains.
    """

    def __init__(
        self,
        tag_reader: Callable[[str], Mapping[str, str] | None],
        *,
        tool_uc_names: Mapping[str, str] | None = None,
        ask_at: str = "high",
        name: str = "uc_tag_policy",
    ) -> None:
        if ask_at not in UC_RISK_ORDER:
            raise ValueError(
                f"UCTagPolicy(ask_at=...) must be one of {UC_RISK_ORDER}; got {ask_at!r}"
            )
        self._tag_reader = tag_reader
        self._tool_uc_names = dict(tool_uc_names) if tool_uc_names else {}
        self._ask_at = ask_at
        self.name = name

    def evaluate(self, event: PolicyEvent) -> PolicyResult | None:
        """Apply the bound object's tag rules to a ``tool_call`` event.

        :param event: The action under evaluation.
        :returns: ASK when the object's tags require approval or cannot
            be read (fail-closed); ``None`` to abstain otherwise.
        """
        if event.phase != "tool_call" or not event.tool_name:
            return None
        uc_name = self._tool_uc_names.get(event.tool_name)
        if uc_name is None:
            return None  # not tag-governed — other policies decide
        tags = self._tag_reader(uc_name)
        if tags is None:
            return self._ask(
                rule="uc_tag:unreadable",
                reason=(
                    f"Unity Catalog tags for {uc_name!r} could not be read; "
                    "approval required (fail closed)."
                ),
                tags=None,
            )
        # Normalize case so an "APX_RISK" key slip or "High" value cannot
        # silently disarm the rule; both sides compare lowercased.
        normalized = {
            str(key).strip().lower(): str(value).strip().lower()
            for key, value in tags.items()
        }
        recorded = {
            key: normalized[key]
            for key in (UC_RISK_TAG, UC_APPROVAL_TAG)
            if key in normalized
        }
        risk = normalized.get(UC_RISK_TAG)
        approval = normalized.get(UC_APPROVAL_TAG)
        if approval is not None and approval != UC_APPROVAL_REQUIRED:
            # Any value other than "required" is outside the convention —
            # a typo must not silently disarm the approval requirement.
            return self._ask(
                rule=f"uc_tag:{UC_APPROVAL_TAG}=unrecognized",
                reason=(
                    f"{uc_name!r} carries an unrecognized {UC_APPROVAL_TAG}="
                    f"{approval!r} tag; approval required (fail closed)."
                ),
                tags=recorded,
            )
        if approval == UC_APPROVAL_REQUIRED:
            return self._ask(
                rule=f"uc_tag:{UC_APPROVAL_TAG}={UC_APPROVAL_REQUIRED}",
                reason=(
                    f"{uc_name!r} is tagged {UC_APPROVAL_TAG}="
                    f"{UC_APPROVAL_REQUIRED} in Unity Catalog; approval required."
                ),
                tags=recorded,
            )
        if risk is not None and risk not in UC_RISK_ORDER:
            return self._ask(
                rule=f"uc_tag:{UC_RISK_TAG}=unrecognized",
                reason=(
                    f"{uc_name!r} carries an unrecognized {UC_RISK_TAG}="
                    f"{risk!r} tag; approval required (fail closed)."
                ),
                tags=recorded,
            )
        if risk is not None and UC_RISK_ORDER.index(risk) >= UC_RISK_ORDER.index(
            self._ask_at
        ):
            return self._ask(
                rule=f"uc_tag:{UC_RISK_TAG}>={self._ask_at}",
                reason=(
                    f"{uc_name!r} is tagged {UC_RISK_TAG}={risk} in Unity "
                    f"Catalog (asks at {self._ask_at}); approval required."
                ),
                tags=recorded,
            )
        return None  # readable, no governing tag — other policies decide

    def _ask(
        self, *, rule: str, reason: str, tags: dict[str, str] | None,
    ) -> PolicyResult:
        """Build the ASK result with its audit attributes.

        ``policy_rule`` names the tag condition that fired;
        ``policy_uc_tags`` carries the convention tags that were read
        (owner-declared object metadata, never tool arguments).
        """
        attrs = {"policy_rule": rule}
        if tags:
            attrs["policy_uc_tags"] = ",".join(
                f"{key}={value}" for key, value in sorted(tags.items())
            )
        return PolicyResult(action=PolicyAction.ASK, reason=reason, attrs=attrs)


def evaluate_policies(
    policies: Iterable[Any],
    event: PolicyEvent,
    *,
    record: Callable[[Any, PolicyResult], None] | None = None,
) -> PolicyResult:
    """Evaluate *policies* against *event* with max-action composition.

    DENY beats ASK beats ALLOW. Abstentions (``None``) are skipped.
    Reasons from non-ALLOW results are joined; ``set_labels`` and
    ``attrs`` dicts are merged across all results (later policies win on
    key conflicts).

    :param policies: Policy objects exposing
        ``evaluate(event) -> PolicyResult | None`` —
        :class:`FunctionPolicy`, :class:`PromptPolicy`, or any
        compatible duck-typed object.
    :param event: The action under evaluation.
    :param record: Optional callback invoked as ``record(policy, result)``
        for each non-abstaining policy, in evaluation order — the audit
        hook :class:`PolicyGate` uses to log every decision. Abstentions
        are not recorded (nothing was decided).
    :returns: The composed result. With no policies (or all abstaining),
        returns ALLOW.
    """
    final_action = PolicyAction.ALLOW
    reasons: list[str] = []
    labels: dict[str, str] = {}
    attrs: dict[str, str] = {}
    for policy in policies:
        result = policy.evaluate(event)
        if result is None:
            continue
        if record is not None:
            record(policy, result)
        labels.update(result.set_labels)
        attrs.update(result.attrs)
        if result.action > final_action:
            final_action = result.action
        if result.action != PolicyAction.ALLOW and result.reason:
            reasons.append(result.reason)
    return PolicyResult(
        action=final_action,
        reason="; ".join(reasons) if reasons else None,
        set_labels=labels,
        attrs=attrs,
    )


def _call_fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
    """Stable fingerprint for a (tool, arguments) pair.

    Used to match an approval grant to the agent's retry of the same
    call — the retry must carry identical arguments to consume the
    approval.

    :param tool_name: Tool being invoked, e.g. ``"send_email"``.
    :param arguments: The tool's argument dict.
    :returns: A hex digest, e.g. ``"a3f2..."``.
    """
    canonical = json.dumps(
        {"tool": tool_name, "args": arguments}, sort_keys=True, default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class Approval:
    """A pending or resolved approval request.

    :param id: Unique approval ID surfaced to the user,
        e.g. ``"appr-1a2b3c4d"``.
    :param tool_name: Tool that triggered the ASK, e.g. ``"send_email"``.
    :param arguments: The exact arguments the approval covers.
    :param fingerprint: :func:`_call_fingerprint` of (tool, arguments) —
        the retry must match this to consume the approval.
    :param status: ``"pending"`` | ``"approved"`` | ``"denied"``.
    :param reason: The policy reason that triggered the ASK, shown to
        the approver.
    """

    id: str
    tool_name: str
    arguments: dict[str, Any]
    fingerprint: str
    status: str
    reason: str | None
    decided_by: str | None = None
    """Identity of the principal who approved/denied (``None`` while pending or
    when the decision surface carries no user identity, e.g. a local dev-token
    approval with no forwarded user header)."""
    decided_at: str | None = None
    """ISO-8601 UTC timestamp of the approve/deny decision (``None`` while pending)."""


class ApprovalStore:
    """In-memory registry of approval requests (thread-safe).

    One instance per :class:`PolicyGate` by default; share an instance
    across gates when one approval surface (e.g. a dev-UI endpoint)
    serves multiple agents.

    Suitable for single-process deployments (Databricks Apps,
    ``apx-agent run``). A durable backend (Delta / Lakebase) can
    implement the same four methods when multi-replica serving needs
    shared approval state.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._approvals: dict[str, Approval] = {}

    def request(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        reason: str | None = None,
    ) -> Approval:
        """Record a pending approval for a (tool, arguments) call.

        If a pending request already exists for the identical call,
        returns it instead of minting a duplicate — repeated agent
        retries before the user acts shouldn't pile up requests.

        :param tool_name: Tool that triggered the ASK.
        :param arguments: The tool's argument dict.
        :param reason: The policy reason, shown to the approver.
        :returns: The pending :class:`Approval` (new or pre-existing).
        """
        fp = _call_fingerprint(tool_name, arguments)
        with self._lock:
            for existing in self._approvals.values():
                if existing.fingerprint == fp and existing.status == "pending":
                    return existing
            approval = Approval(
                id=f"appr-{uuid.uuid4().hex[:8]}",
                tool_name=tool_name,
                arguments=dict(arguments),
                fingerprint=fp,
                status="pending",
                reason=reason,
            )
            self._approvals[approval.id] = approval
            return approval

    def approve(self, approval_id: str, *, decided_by: str | None = None) -> Approval:
        """Mark a pending approval as granted, recording who decided and when.

        :param approval_id: The ID from :meth:`request`,
            e.g. ``"appr-1a2b3c4d"``.
        :param decided_by: Identity of the approving principal, for the audit
            record. ``None`` when the decision surface carries no user identity.
        :returns: The updated :class:`Approval`.
        :raises KeyError: If no approval with that ID exists.
        """
        with self._lock:
            approval = self._approvals[approval_id]
            approval.status = "approved"
            approval.decided_by = decided_by
            approval.decided_at = _utc_now_iso()
            return approval

    def deny(self, approval_id: str, *, decided_by: str | None = None) -> Approval:
        """Mark a pending approval as refused, recording who decided and when.

        :param approval_id: The ID from :meth:`request`.
        :param decided_by: Identity of the denying principal, for the audit
            record. ``None`` when the decision surface carries no user identity.
        :returns: The updated :class:`Approval`.
        :raises KeyError: If no approval with that ID exists.
        """
        with self._lock:
            approval = self._approvals[approval_id]
            approval.status = "denied"
            approval.decided_by = decided_by
            approval.decided_at = _utc_now_iso()
            return approval

    def list_pending(self) -> list[Approval]:
        """Return all approvals awaiting a decision.

        :returns: Pending approvals in insertion order. Empty list when
            nothing is waiting.
        """
        with self._lock:
            return [a for a in self._approvals.values() if a.status == "pending"]

    def consume_granted(self, tool_name: str, arguments: dict[str, Any]) -> Approval | None:
        """Find and consume a granted approval matching this exact call.

        One-shot: the matched approval is removed so a later identical
        call requires a fresh approval.

        :param tool_name: Tool being retried.
        :param arguments: The retry's argument dict — must be identical
            to the approved call's arguments.
        :returns: The consumed :class:`Approval`, or ``None`` when no
            granted approval matches.
        """
        fp = _call_fingerprint(tool_name, arguments)
        with self._lock:
            for approval_id, approval in self._approvals.items():
                if approval.fingerprint == fp and approval.status == "approved":
                    del self._approvals[approval_id]
                    return approval
        return None

    def consume_denied(self, tool_name: str, arguments: dict[str, Any]) -> Approval | None:
        """Find and consume a refused approval matching this exact call.

        Lets the gate convert a user refusal into a DENY on the agent's
        retry, instead of asking again in a loop.

        :param tool_name: Tool being retried.
        :param arguments: The retry's argument dict.
        :returns: The consumed :class:`Approval`, or ``None`` when no
            refused approval matches.
        """
        fp = _call_fingerprint(tool_name, arguments)
        with self._lock:
            for approval_id, approval in self._approvals.items():
                if approval.fingerprint == fp and approval.status == "denied":
                    del self._approvals[approval_id]
                    return approval
        return None


class ApprovalRequired(PermissionError):
    """Raised by :class:`PolicyGate` when a policy verdict is ASK.

    Subclasses :class:`PermissionError` so the existing guard-error
    handling path (tool aborts, LLM sees the error message as the tool
    result) applies unchanged.

    :param approval: The pending approval recorded for this call.
    """

    def __init__(self, approval: Approval) -> None:
        self.approval = approval
        reason_suffix = f" Reason: {approval.reason}" if approval.reason else ""
        super().__init__(
            f"APPROVAL REQUIRED: the call to {approval.tool_name!r} is paused "
            f"pending human approval (approval ID: {approval.id}).{reason_suffix} "
            f"Tell the user this action needs their approval and give them the "
            f"approval ID. Do not retry until the user confirms they approved it."
        )


def _active_thread_id() -> str | None:
    """Return the current LangGraph thread_id when the run is checkpointed.

    Reads the runtime config via ``langgraph.config.get_config`` (valid inside a
    graph node — the ``before_tool`` hook runs there). Returns ``None`` outside a
    graph run, without a checkpointer, or if langgraph isn't installed — in which
    case ASK falls back to the turn-boundary approval flow.
    """
    try:
        from langgraph.config import get_config  # noqa: PLC0415

        cfg = get_config()
    except Exception:
        return None
    if not cfg:
        return None
    thread_id = cfg.get("configurable", {}).get("thread_id")
    return thread_id if thread_id else None


def _interrupt_for_approval(
    approval: "Approval",
    tool_name: str,
    arguments: dict[str, Any],
    reason: str | None,
) -> Any:
    """Suspend the graph for human approval; returns the resume decision value."""
    from langgraph.types import interrupt  # noqa: PLC0415

    return interrupt(
        {
            "type": "approval_required",
            "approval_id": approval.id,
            "tool_name": tool_name,
            "arguments": dict(arguments),
            "reason": reason,
        }
    )


_APPROVE_WORDS = frozenset({"approve", "approved", "yes", "allow", "grant", "granted"})


def _is_approved(decision: Any) -> bool:
    """Interpret a resume value as approve (True) or deny (False).

    Accepts ``True``, an approving word (``"approve"``/``"yes"``/…), or a dict
    carrying ``decision``/``action``. Everything else (including ``None`` and any
    unrecognized value) is a denial — fail closed.
    """
    if decision is True:
        return True
    if isinstance(decision, str):
        return decision.strip().lower() in _APPROVE_WORDS
    if isinstance(decision, dict):
        inner = decision.get("decision") or decision.get("action")
        return isinstance(inner, str) and inner.strip().lower() in _APPROVE_WORDS
    return False


class PolicyGate:
    """Adapts a policy list into hook callables for all four phases.

    Attach to an agent directly::

        from apx_agent import Agent, PolicyGate, FunctionPolicy

        gate = PolicyGate([my_policy, my_prompt_policy])
        agent = Agent(tools=[...], before_tool=gate)

    or compose with existing guards::

        from apx_agent import compose
        agent = Agent(tools=[...], before_tool=compose(rate_limit, gate))

    One gate instance can cover every lifecycle phase — wire the other
    three onto the agent's existing hook surfaces so all phases share the
    gate's labels, decisions and approval store::

        agent = Agent(
            tools=[...],
            before_tool=gate,                        # tool_call phase
            after_tool=gate.check_tool_result,       # tool_result phase
            input_guardrails=[gate.check_input],     # request (input)
            output_guardrails=[gate.check_output],   # response (output)
        )

    On each tool call the gate:

    1. Consumes a matching *granted* approval, if any → ALLOW (skip
       policy evaluation — the human already decided).
    2. Consumes a matching *refused* approval, if any → DENY.
    3. Otherwise evaluates the policies. DENY raises
       :class:`PermissionError`; ASK records a pending approval and
       raises :class:`ApprovalRequired`; ALLOW returns normally.

    ASK is only actionable at the tool-call phase (the approval flow keys
    on tool name + arguments). At the input, tool-result and output
    phases an ASK verdict blocks the content — fail-closed, never a
    silent pass.

    Labels from policy results accumulate on :attr:`labels` — the
    embedding application can flush them to the session/conversation
    store between turns. With a ``label_schema`` the accumulation is
    monotonic per :class:`LabelSchema`; without one it keeps the legacy
    last-write-wins behavior. Policies see the current labels on
    ``PolicyEvent.labels``, so a label set in one phase is visible to
    policies in later phases of the conversation. Every evaluation is
    recorded on :attr:`decisions` (phase, policy, verdict, label
    changes) and non-ALLOW verdicts are stamped on the active trace span.

    :param policies: Policy objects exposing
        ``evaluate(event) -> PolicyResult | None``.
    :param approval_store: Shared approval registry. A private
        :class:`ApprovalStore` is created when omitted.
    :param context: Static context merged into every
        :class:`PolicyEvent` (principal, session id, ...). Empty dict
        when omitted.
    :param label_schema: Optional :class:`LabelSchema` making label
        accumulation monotonic. Omit to keep last-write-wins labels.
    """

    def __init__(
        self,
        policies: Sequence[Any],
        *,
        approval_store: ApprovalStore | None = None,
        context: dict[str, Any] | None = None,
        evaluator: Callable[[Sequence[Any], PolicyEvent], PolicyResult] | None = None,
        label_schema: LabelSchema | None = None,
    ) -> None:
        self.policies = list(policies)
        self.approvals = approval_store if approval_store is not None else ApprovalStore()
        self._context = dict(context) if context else {}
        self._label_schema = label_schema
        self._custom_evaluator = evaluator is not None
        self._evaluator = evaluator if evaluator is not None else self._evaluating_and_recording
        # Accumulated set_labels from policy results; the embedding app
        # reads + clears between turns to persist onto the session.
        self.labels: dict[str, str] = {}
        # Audit trail: one PolicyDecision per non-abstaining policy
        # evaluation, in order. Read-only for consumers; the gate appends.
        self.decisions: list[PolicyDecision] = []
        self._lock = threading.Lock()

    def _evaluating_and_recording(
        self, policies: Sequence[Any], event: PolicyEvent
    ) -> PolicyResult:
        """Default evaluator — compose, recording each policy's decision."""
        return evaluate_policies(
            policies,
            event,
            record=lambda policy, result: self._record(event, policy, result),
        )

    def _record(self, event: PolicyEvent, policy: Any, result: PolicyResult) -> None:
        """Append the audit record and accumulate the result's labels.

        Labels merge per policy (not once per phase) so the schema's
        monotonic rule applies to every individual label change, and a
        DENY still records its labels — "this conversation attempted X"
        is exactly the signal later phases restrict on.
        """
        name = getattr(policy, "name", None) or type(policy).__name__
        with self._lock:
            self.decisions.append(
                PolicyDecision(
                    phase=event.phase,
                    policy=name,
                    action=result.action,
                    reason=result.reason,
                    set_labels=dict(result.set_labels),
                    attrs=dict(result.attrs),
                )
            )
        self._merge_labels(result.set_labels)
        logger.info(
            "Policy decision: phase=%s policy=%s action=%s reason=%r labels=%r",
            event.phase, name, result.action.name, result.reason, result.set_labels,
        )

    def _merge_labels(self, updates: dict[str, str]) -> None:
        if not updates:
            return
        with self._lock:
            if self._label_schema is not None:
                self.labels = self._label_schema.merge(self.labels, updates)
            else:
                self.labels.update(updates)

    def _evaluate_phase(
        self,
        phase: str,
        *,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
        content: str | None = None,
    ) -> PolicyResult:
        """Evaluate policies for one phase; stamp the verdict on the trace.

        The event carries the conversation's current labels so policies
        see what earlier phases marked. Non-ALLOW verdicts land on the
        active span as ``apx.policy.*`` audit attributes.
        """
        with self._lock:
            labels = dict(self.labels)
        event = PolicyEvent(
            phase=phase,
            tool_name=tool_name,
            arguments=arguments,
            content=content,
            context=self._context,
            labels=labels,
        )
        result = self._evaluator(self.policies, event)
        if self._custom_evaluator:
            # The recording seam is bypassed; keep labels accumulating.
            self._merge_labels(result.set_labels)
        if result.action != PolicyAction.ALLOW:
            from ._audit import set_audit_attrs  # noqa: PLC0415
            from ._mlflow_tracing import current_active_span  # noqa: PLC0415

            set_audit_attrs(
                current_active_span(),
                policy_phase=phase,
                policy_action=result.action.name.lower(),
                policy_reason=result.reason,
                **result.attrs,
            )
        return result

    def check_input(self, messages: Any) -> str | None:
        """``input_guardrails`` hook — the input (``request``) phase.

        :param messages: The inbound messages (any shape
            :func:`._guards._texts_from_messages` reads).
        :returns: ``None`` to let the request through; the policy reason
            to block it — the agent replies with that text without
            running. ASK blocks here (approvals exist only at tool-call).
        """
        from ._guards import _texts_from_messages  # noqa: PLC0415

        result = self._evaluate_phase(
            "request", content="\n".join(_texts_from_messages(messages))
        )
        if result.action == PolicyAction.ALLOW:
            return None
        return result.reason or "Request blocked by policy."

    def check_output(self, text: str) -> str | None:
        """``output_guardrails`` hook — the output (``response``) phase.

        :param text: The agent's reply text.
        :returns: ``None`` to pass the reply through; the policy reason
            to replace the reply with. ASK blocks here (approvals exist
            only at tool-call).
        """
        result = self._evaluate_phase("response", content=text)
        if result.action == PolicyAction.ALLOW:
            return None
        return result.reason or "Response blocked by policy."

    def check_tool_result(
        self, tool_name: str, arguments: dict[str, Any], output: Any
    ) -> None:
        """``after_tool`` hook — the tool-result phase.

        :param tool_name: Tool that just ran, e.g. ``"read_table"``.
        :param arguments: The arguments the tool ran with.
        :param output: The tool's return value, rendered into the event's
            ``content`` for policies to judge.
        :raises PermissionError: When the composed verdict is DENY (or
            ASK — approvals exist only at tool-call, so ASK blocks here).
            On the compiled ``LlmAgent`` path the raise is contained as an
            error tool result: the model reads the policy reason instead
            of the tool output.
        """
        content = output if isinstance(output, str) else str(output)
        result = self._evaluate_phase(
            "tool_result", tool_name=tool_name, arguments=arguments, content=content,
        )
        if result.action == PolicyAction.ALLOW:
            return
        raise PermissionError(
            result.reason or f"Policy denied the result of {tool_name!r}."
        )

    def __call__(self, tool_name: str, arguments: dict[str, Any]) -> None:
        """The ``before_tool`` hook body — evaluate policies for one call.

        :param tool_name: Tool the agent is about to invoke,
            e.g. ``"send_email"``.
        :param arguments: The tool's argument dict.
        :raises ApprovalRequired: When the composed verdict is ASK and
            no granted approval matches this call.
        :raises PermissionError: When the composed verdict is DENY, or
            the user refused a previous approval request for this call.
        """
        # 1. Human already granted this exact call — allow, one-shot.
        granted = self.approvals.consume_granted(tool_name, arguments)
        if granted is not None:
            logger.info(
                "PolicyGate: approval %s consumed for %s", granted.id, tool_name,
            )
            return

        # 2. Human refused this exact call — deny instead of re-asking.
        refused = self.approvals.consume_denied(tool_name, arguments)
        if refused is not None:
            raise PermissionError(
                f"The user refused approval for this call to {tool_name!r} "
                f"(approval ID: {refused.id}). Do not retry it."
            )

        result = self._evaluate_phase(
            "tool_call", tool_name=tool_name, arguments=arguments,
        )

        if result.action == PolicyAction.DENY:
            raise PermissionError(
                result.reason or f"Policy denied the call to {tool_name!r}."
            )
        if result.action == PolicyAction.ASK:
            approval = self.approvals.request(
                tool_name, arguments, reason=result.reason,
            )
            # True mid-turn suspension when the run is checkpointed (a thread_id
            # is present): pause EXACTLY here via LangGraph interrupt() and wait
            # for the human decision, delivered as the resume value. Without a
            # checkpointer (no thread_id) fall back to the turn-boundary flow —
            # abort with ApprovalRequired and let the retry-next-turn dance run.
            thread_id = _active_thread_id()
            if thread_id is not None:
                decision = _interrupt_for_approval(
                    approval, tool_name, arguments, result.reason
                )
                if _is_approved(decision):
                    self.approvals.approve(approval.id)
                    logger.info(
                        "PolicyGate: approval %s granted mid-turn for %s",
                        approval.id, tool_name,
                    )
                    return
                self.approvals.deny(approval.id)
                raise PermissionError(
                    f"The user denied approval {approval.id} for the call to "
                    f"{tool_name!r}. Do not retry it."
                )
            raise ApprovalRequired(approval)
        # ALLOW — fall through.
