"""Audit log attributes — a stable span-attribute schema for every apx-agent trace.

Every framework-emitted MLflow span carries a consistent set of
``apx.*`` attributes so downstream consumers (governance, compliance
dashboards, ad-hoc SQL over the traces table) can query without
parsing agent-specific schemas.

The attribute keys live as constants on ``AuditAttrs`` — code that
writes attributes uses these constants, code that reads them queries
the same strings. No ad-hoc strings sprinkled through the codebase.

Where attributes get set:

  * ``predict`` / ``predict_stream`` (``_chat_agent.py``) — agent name,
    session id, user-token presence, message count, model endpoint.
  * Tool call lifecycle (``_callbacks.py``) — tool name, UC function
    name when set, input keys, output type, duration.
  * Model call lifecycle (``_callbacks.py``) — model endpoint,
    input/output token counts when the LLM returns them.
  * Governance decisions (``_governance.py``) — when a guard rejects or
    redacts, the governance action / policy_id / reason / domain land
    on the active span so the trace records *why* the call was gated.
  * Cross-agent boundary (``_remote.py`` / ``_invocations.py`` / ``_a2a.py``,
    issue #443) — the caller sends ``traceparent`` + ``x-apx-caller`` and
    stamps ``apx.outbound.trace_id``; the served routes stamp
    ``apx.traceparent`` / ``apx.caller`` / ``apx.outbound.trace_id`` from
    those headers, so A's and B's traces join on one tag equality.
  * Resolved artifact versions (#1245, #1247) — ``apx.prompt.key`` /
    ``apx.prompt.uri`` / ``apx.prompt.version`` for the Prompt Registry pins
    loaded at startup, stamped by ``_resolved_versions.stamp_resolved_versions``
    on every AGENT span with MLflow's own ``mlflow.linkedPrompts`` trace tag.

The schema is intentionally narrow: audit attributes describe *what
happened* (operation, identity, scope, decision) without logging raw
inputs or outputs. Use ``hash_for_audit`` to record presence /
fingerprint without exfiltrating content.

Governance (and other consumers) can read these from system tables that
surface MLflow trace attributes — e.g. ``system.access.audit_logs``
or workspace-level trace tables — without needing to know anything
about specific agents.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ._mlflow_tracing import current_active_span, set_span_attribute, set_trace_tags

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolOutputSummary:
    type_name: str
    size: int


# ---------------------------------------------------------------------------
# Standard attribute keys
# ---------------------------------------------------------------------------


class AuditAttrs:
    """Stable attribute-key constants for apx-agent audit logging.

    Grouped by domain. All keys live under the ``apx.`` namespace.
    Add new keys here; never use string literals in the codebase
    when an audit-relevant attribute is being set.
    """

    # Agent identity & scope
    AGENT_NAME = "apx.agent.name"
    HARNESS_VERSION = "apx.harness.version"
    AGENT_VERSION = "apx.agent.version"
    SESSION_ID = "apx.session.id"
    OPERATION = "apx.operation"  # predict | predict_stream | tool_call | model_call | sub_agent_call

    # User / OBO identity (no PII — presence flags + hashes only)
    USER_TOKEN_PROVIDED = "apx.user.token_provided"
    USER_HASH = "apx.user.hash"  # SHA-256(user_id) when known — for correlation without leaking ids

    # The principal a tool call actually executes as (#816). This is a
    # service principal, not a user, so it is recorded in full rather than
    # hashed: "app-service-principal", "service-principal:<name>", or "user"
    # when the call runs on behalf of the caller. The triggering user stays
    # USER_HASH, so the two compose — who ran it, and whose request it was.
    PRINCIPAL = "apx.principal"

    # Mid-turn approval decisions (#469): marks a predict/invoke span as a
    # resume carrying an approve/deny decision, so USER_HASH on that same
    # span reads as "decided by", not just "called by".
    APPROVAL_DECISION = "apx.approval.decision"

    # Tool calls
    TOOL_NAME = "apx.tool.name"
    TOOL_UC_FUNCTION = "apx.tool.uc_function"
    TOOL_INPUT_KEYS = "apx.tool.input_keys"  # comma-separated argument names
    TOOL_INPUT_HASH = "apx.tool.input_hash"
    TOOL_OUTPUT_TYPE = "apx.tool.output_type"
    TOOL_OUTPUT_SIZE = "apx.tool.output_size"
    TOOL_DURATION_MS = "apx.tool.duration_ms"

    # Model / LLM calls
    MODEL_ENDPOINT = "apx.model.endpoint"
    MODEL_INPUT_MESSAGES = "apx.model.input_messages"
    MODEL_INPUT_TOKENS = "apx.model.input_tokens"
    MODEL_OUTPUT_TOKENS = "apx.model.output_tokens"
    MODEL_STREAMING = "apx.model.streaming"

    # Sub-agent dispatch
    SUBAGENT_ENDPOINT = "apx.subagent.endpoint"
    SUBAGENT_NAME = "apx.subagent.name"

    # Resources declared on the agent at call time
    RESOURCE_KINDS = "apx.resources.kinds"
    RESOURCE_COUNT = "apx.resources.count"

    # Governance runtime decisions
    GOVERNANCE_ACTION = "apx.governance.action"  # allow | reject | redact
    GOVERNANCE_POLICY_ID = "apx.governance.policy_id"
    GOVERNANCE_REASON = "apx.governance.reason"
    GOVERNANCE_DOMAIN = "apx.governance.domain"
    # DQX data-quality context from governance-monitoring's decision metadata.
    # Scalar for single-table decisions; JSON map for multi-table allows.
    GOVERNANCE_QUALITY_SCORE = "apx.governance.quality_score"

    # Tool-scope ceiling decisions (ScopeGuard). Mirrors the GOVERNANCE_* pair:
    # names/reasons/object identifiers only — never raw args or SQL bodies.
    SCOPE_ACTION = "apx.scope.action"  # deny
    SCOPE_REASON = "apx.scope.reason"
    SCOPE_OBJECT = "apx.scope.object"  # the out-of-scope UC object / secret scope

    # Policy verdicts (PolicyGate phases, #1405). Stamped on the active span
    # when a phase evaluation composes to ASK or DENY. The reason is
    # policy-authored text, never raw tool arguments or message content.
    POLICY_PHASE = "apx.policy.phase"  # request | tool_call | tool_result | response
    POLICY_ACTION = "apx.policy.action"  # ask | deny
    POLICY_REASON = "apx.policy.reason"
    # The rule behind the verdict (#1434). RULE names the tag condition that
    # fired (e.g. "uc_tag:apx_approval=required", or "uc_tag:unreadable" for
    # the fail-closed path); UC_TAGS carries the owner-declared Unity Catalog
    # tag values the rule was evaluated against — object metadata, never tool
    # arguments or message content.
    POLICY_RULE = "apx.policy.rule"
    POLICY_UC_TAGS = "apx.policy.uc_tags"

    # Service Policy decisions — names, modes, and fingerprints only; never
    # raw prompts, SQL bodies, arguments, or model payloads.
    SERVICE_POLICY_NAME = "apx.service_policy.name"
    SERVICE_POLICY_KIND = "apx.service_policy.kind"
    SERVICE_POLICY_PHASE = "apx.service_policy.phase"
    SERVICE_POLICY_RANK = "apx.service_policy.rank"
    SERVICE_POLICY_MODE = "apx.service_policy.mode"
    SERVICE_POLICY_ACTION = "apx.service_policy.action"
    SERVICE_POLICY_ADAPTER = "apx.service_policy.adapter"
    SERVICE_POLICY_FINGERPRINT = "apx.service_policy.fingerprint"

    # Deploy / version correlation (issue #404). Stamped from the container
    # env (APX_MODEL_VERSION / APX_GIT_SHA — injected at deploy time) so
    # `canary analyze --target apps` can attribute traces per version.
    MODEL_VERSION = "apx.model_version"
    GIT_SHA = "apx.git_sha"

    # The evaluation dataset an eval run scored (#1247): the UC name or file
    # the caller passed, the dataset id (or path), and MLflow's digest.
    # Eval-run tags only, never agent traces.
    EVAL_DATASET_KEY = "apx.eval_dataset.key"
    EVAL_DATASET_URI = "apx.eval_dataset.uri"
    EVAL_DATASET_VERSION = "apx.eval_dataset.version"

    # Prompt Registry pins (#1245). Stamped from the version comment in
    # agent.toml after startup loads that exact version. Comma-joined when
    # more than one prompt is pinned, in key order.
    PROMPT_KEY = "apx.prompt.key"
    PROMPT_URI = "apx.prompt.uri"
    PROMPT_VERSION = "apx.prompt.version"

    # Judge instructions loaded from a pinned Prompt Registry version (#1247).
    # Eval-run tags only, never agent traces: the key is the judge name.
    JUDGE_PROMPT_KEY = "apx.judge_prompt.key"
    JUDGE_PROMPT_URI = "apx.judge_prompt.uri"
    JUDGE_PROMPT_VERSION = "apx.judge_prompt.version"

    # Cross-agent trace correlation (issue #443). When agent A calls agent B,
    # A sends a W3C ``traceparent`` + ``x-apx-caller`` header. Both sides
    # stamp OUTBOUND_TRACE_ID (the traceparent's trace-id) as a trace tag, so
    # A's and B's traces — separate roots in separate experiments — join on
    # one tag equality. TRACEPARENT/CALLER are receiver-side only.
    TRACEPARENT = "apx.traceparent"  # raw incoming traceparent header value
    CALLER = "apx.caller"  # calling agent's name (x-apx-caller)
    OUTBOUND_TRACE_ID = "apx.outbound.trace_id"  # trace-id crossing the boundary

    # Response ↔ trace correlation (issue #1406). A served Responses turn
    # stamps its response id (``resp-<trace-id-hex>``) as a trace tag and a
    # root-span attribute, so the trace is findable from the response even
    # when the turn continued an inbound trace.
    RESPONSE_ID = "apx.response.id"

    # Durable recovery (issue #864). A recovered worker starts a new trace.
    # Both the original turn and the recovery stamp the SDK invocation id as
    # a trace tag so search_traces can join them. The id is the runtime's
    # correlation key, never a credential.
    INVOCATION_ID = "apx.invocation.id"
    RECOVERY = "apx.recovery"  # "true" on a resumed attempt, "false" on the first

    # Genie Conversation API calls (issue #1323). Stamped on the calling span
    # by the genie tools, the agent.toml genie_agent bindings, and the BYO
    # apx_agent.genie_trace helper. Row values are never recorded: SQL has
    # string literals masked by default (APX_GENIE_SQL_TRACE), and the result
    # shape is column names and a row count only. GENIE_TRACE_* are trace
    # tags, not span attributes: a metadata-only search_traces reads them,
    # which is how the eval harvest finds Genie traces.
    GENIE_SPACE_ID = "apx.genie.space_id"
    GENIE_CONVERSATION_ID = "apx.genie.conversation_id"
    GENIE_MESSAGE_ID = "apx.genie.message_id"
    GENIE_MODE = "apx.genie.mode"  # chat | agent | binding
    GENIE_STATUS = "apx.genie.status"  # final message status, or a timeout marker
    GENIE_OUTCOME = "apx.genie.outcome"  # answered | clarification | error
    GENIE_SQL = "apx.genie.sql"  # generated SQL, literals masked, truncated
    GENIE_STATEMENT_ID = "apx.genie.statement_id"
    GENIE_ROW_COUNT = "apx.genie.row_count"
    GENIE_COLUMNS = "apx.genie.columns"  # comma-joined column names, never values
    GENIE_LATENCY_MS = "apx.genie.latency_ms"
    GENIE_ERROR = "apx.genie.error"  # error class and short message
    GENIE_TRACE_SPACE_IDS = "apx.genie.space_ids"  # trace tag, comma-joined
    GENIE_TRACE_TURNS = "apx.genie.turns"  # trace tag, per-trace turn count


# ---------------------------------------------------------------------------
# Short kwarg → standard key mapping
# ---------------------------------------------------------------------------


# Translates set_audit_attrs(tool_name="x") → span.set_attribute("apx.tool.name", "x").
# Keeps call sites readable while the on-wire schema is canonical.
_KWARG_TO_KEY: dict[str, str] = {
    "agent_name": AuditAttrs.AGENT_NAME,
    "agent_version": AuditAttrs.AGENT_VERSION,
    "session_id": AuditAttrs.SESSION_ID,
    "operation": AuditAttrs.OPERATION,
    "user_token_provided": AuditAttrs.USER_TOKEN_PROVIDED,
    "user_hash": AuditAttrs.USER_HASH,
    "principal": AuditAttrs.PRINCIPAL,
    "approval_decision": AuditAttrs.APPROVAL_DECISION,
    "tool_name": AuditAttrs.TOOL_NAME,
    "tool_uc_function": AuditAttrs.TOOL_UC_FUNCTION,
    "tool_input_keys": AuditAttrs.TOOL_INPUT_KEYS,
    "tool_input_hash": AuditAttrs.TOOL_INPUT_HASH,
    "tool_output_type": AuditAttrs.TOOL_OUTPUT_TYPE,
    "tool_output_size": AuditAttrs.TOOL_OUTPUT_SIZE,
    "tool_duration_ms": AuditAttrs.TOOL_DURATION_MS,
    "model_endpoint": AuditAttrs.MODEL_ENDPOINT,
    "model_input_messages": AuditAttrs.MODEL_INPUT_MESSAGES,
    "model_input_tokens": AuditAttrs.MODEL_INPUT_TOKENS,
    "model_output_tokens": AuditAttrs.MODEL_OUTPUT_TOKENS,
    "model_streaming": AuditAttrs.MODEL_STREAMING,
    "subagent_endpoint": AuditAttrs.SUBAGENT_ENDPOINT,
    "subagent_name": AuditAttrs.SUBAGENT_NAME,
    "resource_kinds": AuditAttrs.RESOURCE_KINDS,
    "resource_count": AuditAttrs.RESOURCE_COUNT,
    "governance_action": AuditAttrs.GOVERNANCE_ACTION,
    "governance_policy_id": AuditAttrs.GOVERNANCE_POLICY_ID,
    "governance_reason": AuditAttrs.GOVERNANCE_REASON,
    "governance_domain": AuditAttrs.GOVERNANCE_DOMAIN,
    "governance_quality_score": AuditAttrs.GOVERNANCE_QUALITY_SCORE,
    "scope_action": AuditAttrs.SCOPE_ACTION,
    "scope_reason": AuditAttrs.SCOPE_REASON,
    "scope_object": AuditAttrs.SCOPE_OBJECT,
    "policy_phase": AuditAttrs.POLICY_PHASE,
    "policy_action": AuditAttrs.POLICY_ACTION,
    "policy_reason": AuditAttrs.POLICY_REASON,
    "policy_rule": AuditAttrs.POLICY_RULE,
    "policy_uc_tags": AuditAttrs.POLICY_UC_TAGS,
    "service_policy_name": AuditAttrs.SERVICE_POLICY_NAME,
    "service_policy_kind": AuditAttrs.SERVICE_POLICY_KIND,
    "service_policy_phase": AuditAttrs.SERVICE_POLICY_PHASE,
    "service_policy_rank": AuditAttrs.SERVICE_POLICY_RANK,
    "service_policy_mode": AuditAttrs.SERVICE_POLICY_MODE,
    "service_policy_action": AuditAttrs.SERVICE_POLICY_ACTION,
    "service_policy_adapter": AuditAttrs.SERVICE_POLICY_ADAPTER,
    "service_policy_fingerprint": AuditAttrs.SERVICE_POLICY_FINGERPRINT,
    "model_version": AuditAttrs.MODEL_VERSION,
    "git_sha": AuditAttrs.GIT_SHA,
}


# ---------------------------------------------------------------------------
# Version correlation (issue #404)
# ---------------------------------------------------------------------------


# Env vars the deploy path injects into the App container. The UC manifest
# version is registered AFTER the App is live, so APX_GIT_SHA (known before
# deploy) is the primary correlation key; APX_MODEL_VERSION is honored when a
# caller can resolve a version pre-deploy (e.g. a promote re-deploy).
ENV_MODEL_VERSION = "APX_MODEL_VERSION"
ENV_GIT_SHA = "APX_GIT_SHA"


def version_correlation_attrs() -> dict[str, str]:
    """Read APX_MODEL_VERSION / APX_GIT_SHA from the env → audit attrs.

    Returns ``{AuditAttrs.MODEL_VERSION: ..., AuditAttrs.GIT_SHA: ...}`` for
    whichever env vars are set and non-empty. Absent env → empty dict, so
    callers stamping these attrs are a zero-behavior-change no-op outside a
    deployed App.
    """
    attrs: dict[str, str] = {}
    for env_name, key in (
        (ENV_MODEL_VERSION, AuditAttrs.MODEL_VERSION),
        (ENV_GIT_SHA, AuditAttrs.GIT_SHA),
    ):
        value = os.environ.get(env_name)
        if value:
            attrs[key] = value
    return attrs


@functools.lru_cache(maxsize=1)
def _harness_version() -> str:
    """Installed apx-agent version, cached (FR-5). ``dev`` when not installed."""
    import importlib.metadata

    try:
        return importlib.metadata.version("apx-agent")
    except importlib.metadata.PackageNotFoundError:
        return "dev"


def stamp_harness_version(span: Any) -> None:
    """Stamp the installed apx-agent version on ``span`` (FR-5).

    Applied automatically by ``safe_span`` to every AGENT-typed (top-level)
    span — call sites no longer invoke it by hand. Kept separate from the
    env-gated ``stamp_version_correlation`` so it never perturbs the #404
    no-op-without-env contract.
    """
    set_span_attribute(span, AuditAttrs.HARNESS_VERSION, _harness_version())


def stamp_version_correlation(span: Any) -> None:
    """Stamp version-correlation identity on the current trace (issue #404).

    Sets ``apx.model_version`` / ``apx.git_sha`` (when the corresponding env
    vars are present) both as span attributes on ``span`` (the audit schema)
    and as trace-level tags — the tags are what ``canary analyze`` reads with
    a metadata-only ``search_traces``. No env → no-op. Applied automatically
    by ``safe_span`` to every AGENT-typed span.
    """
    attrs = version_correlation_attrs()
    if not attrs:
        return
    for key, value in attrs.items():
        set_span_attribute(span, key, value)
    set_trace_tags(attrs)


# ---------------------------------------------------------------------------
# Cross-agent trace correlation (issue #443)
# ---------------------------------------------------------------------------


# Headers that cross the agent-to-agent boundary. They carry correlation
# identity only — NOT credentials — so senders attach them regardless of
# trusted-origin credential gating.
TRACEPARENT_HEADER = "traceparent"
CALLER_HEADER = "x-apx-caller"
# Carries the cross-hop conversation id (#1391): stamped as the receiving
# hop's ``mlflow.trace.session`` trace metadata so MLflow groups a whole
# multi-agent conversation. Correlation identity only, never credentials.
CONVERSATION_HEADER = "x-apx-conversation"

# W3C trace-context form: version-traceid-spanid-flags, all lowercase hex.
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")
_TRACE_ID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_HEX_RE = re.compile(r"^[0-9a-f]{16}$")
# A conversation id is a short opaque token: ASCII letters, digits and -_.:,
# 1–128 characters after stripping.
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def valid_conversation_id(value: Any) -> str | None:
    """Return the inbound conversation id when it is a usable token, else None.

    A caller can send anything in ``x-apx-conversation``, so the value is
    never trusted — its only use is a label on traces. Anything that is not a
    short opaque token (ASCII letters, digits and ``-_.:``, 1–128 characters
    after stripping) is ignored: treated as absent, never an error, and never
    truncated into a different valid id.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if _CONVERSATION_ID_RE.fullmatch(stripped) else None


def _span_traceparent(span: Any) -> str | None:
    """W3C ``traceparent`` from a live MLflow span's ids; None when unreadable.

    ``LiveSpan.trace_id`` is ``tr-<32hex>`` and ``.span_id`` is 16 hex — MLflow
    runs its OTel provider isolated from the global OTel context, so the span
    itself is the source of truth. Never raises.
    """
    try:
        trace_hex = str(span.trace_id).removeprefix("tr-").lower()
        span_hex = str(span.span_id).lower()
        if _TRACE_ID_HEX_RE.match(trace_hex) and _SPAN_ID_HEX_RE.match(span_hex):
            return f"00-{trace_hex}-{span_hex}-01"
    except Exception:  # pragma: no cover — unexpected span shape
        logger.debug("traceparent: could not read active span ids", exc_info=True)
    return None


def build_traceparent() -> str:
    """Build a W3C ``traceparent`` value for an outbound agent-to-agent hop.

    When an MLflow span is active, the header carries the caller's live
    trace-id/span-id. Otherwise fresh random ids are generated (16-byte
    trace-id / 8-byte span-id, sampled flag). Stdlib only; never raises.
    """
    span = current_active_span()
    if span is not None:
        derived = _span_traceparent(span)
        if derived is not None:
            return derived
    return f"00-{os.urandom(16).hex()}-{os.urandom(8).hex()}-01"


# Values of ``APX_AGENT_TRACEPARENT`` that turn gateway trace-context
# propagation off (#1483). Unset or any other value keeps it on.
_TRACEPARENT_OFF = frozenset({"0", "false", "no"})


def gateway_traceparent() -> str | None:
    """W3C ``traceparent`` of the active trace, for outbound gateway calls.

    Every apx-agent model call goes through Unity Gateway; sending the active
    span's trace context lets the gateway (with gateway trace linking enabled)
    record the call under the same trace id as the turn's MLflow span tree, so
    the governed gateway rows join the in-app detail. Returns ``None`` — send
    no header — when propagation is off (``APX_AGENT_TRACEPARENT=0``), MLflow
    is absent, or no span is active: unlike ``build_traceparent`` (agent-to-agent
    hops, which fabricate ids so a receiver can correlate), a gateway call with
    no trace has nothing to link to. Never raises — a failure to build the
    header is debug-logged and the call goes out without it.
    """
    try:
        raw = os.environ.get("APX_AGENT_TRACEPARENT")
        if raw is not None and raw.strip().lower() in _TRACEPARENT_OFF:
            return None
        span = current_active_span()
        if span is None:
            return None
        return _span_traceparent(span)
    except Exception:  # pragma: no cover — defensive; tracing never breaks a call
        logger.debug("gateway_traceparent: could not build header", exc_info=True)
        return None


def traceparent_trace_id(traceparent: str) -> str | None:
    """Extract the 32-hex trace-id from a W3C ``traceparent``; None if malformed."""
    match = _TRACEPARENT_RE.match(traceparent.strip().lower())
    return match.group(1) if match else None


def sampled_traceparent(traceparent: str) -> bool:
    """True only for a valid W3C ``traceparent`` with the sampled bit set (#1386).

    Valid means the four-field hex shape, a version other than ``ff``, and
    non-zero trace and parent ids. The hosting proxy injects an unsampled
    header on requests that arrive with none, so an unsampled or malformed
    header must be treated like no header: stamping it would join the turn to
    a trace id the proxy made up.
    """
    normalized = traceparent.strip().lower()
    if not _TRACEPARENT_RE.match(normalized):
        return False
    version, trace_id, parent_id, flags = normalized.split("-")
    if version == "ff" or trace_id == "0" * 32 or parent_id == "0" * 16:
        return False
    return bool(int(flags, 16) & 1)


def stamp_invocation_correlation(invocation_id: str, *, recovery: bool) -> None:
    """Join a durable turn and its recovery on the SDK invocation id (issue #864).

    Recovery runs in a new process and therefore a new trace. The invocation
    id is already the runtime's correlation key, so both attempts stamp it as
    a span attribute and a trace tag. ``apx.recovery`` distinguishes the first
    attempt from a resume. Never stores credentials and never raises.
    """
    if not invocation_id:
        return
    attrs = {
        AuditAttrs.INVOCATION_ID: invocation_id,
        AuditAttrs.RECOVERY: "true" if recovery else "false",
    }
    span = current_active_span()
    for key, value in attrs.items():
        set_span_attribute(span, key, value)
    set_trace_tags(attrs)


def stamp_outbound_trace_id(traceparent: str) -> None:
    """Caller side (issue #443): record the trace-id sent across the boundary.

    Stamps ``apx.outbound.trace_id`` on the caller's active span AND as a
    trace tag — the tag is what a metadata-only ``search_traces`` joins on.
    Malformed traceparent → no-op; never raises (same posture as
    ``stamp_version_correlation``).
    """
    trace_id = traceparent_trace_id(traceparent)
    if trace_id is None:
        return
    set_span_attribute(current_active_span(), AuditAttrs.OUTBOUND_TRACE_ID, trace_id)
    set_trace_tags({AuditAttrs.OUTBOUND_TRACE_ID: trace_id})


def stamp_caller_correlation(span: Any, headers: Mapping[str, str]) -> None:
    """Receiver side (issue #443): stamp incoming cross-agent identity.

    Reads ``traceparent`` / ``x-apx-caller`` from ``headers`` and stamps
    ``apx.traceparent`` (raw value), ``apx.caller``, and
    ``apx.outbound.trace_id`` (the parsed trace-id — the SAME tag the caller
    stamps, so A's and B's traces join on one tag equality) as span
    attributes on ``span`` and as trace tags. Absent headers → strict no-op:
    zero behavior change for non-agent callers. Never raises.
    """
    attrs: dict[str, str] = {}
    traceparent = headers.get(TRACEPARENT_HEADER)
    if traceparent:
        attrs[AuditAttrs.TRACEPARENT] = traceparent
        trace_id = traceparent_trace_id(traceparent)
        if trace_id is not None:
            attrs[AuditAttrs.OUTBOUND_TRACE_ID] = trace_id
    caller = headers.get(CALLER_HEADER)
    if caller:
        attrs[AuditAttrs.CALLER] = caller
    if not attrs:
        return
    for key, value in attrs.items():
        set_span_attribute(span, key, value)
    set_trace_tags(attrs)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def user_hash(user_id: str | None) -> str | None:
    """Audit fingerprint of *user_id*, or ``None`` when absent.

    A thin None-guarding wrapper over :func:`hash_for_audit` so callers can pass
    the result straight to ``set_audit_attrs(user_hash=...)`` (which skips
    ``None``) without hashing the literal string ``"None"``.
    """
    if not user_id:
        return None
    return hash_for_audit(user_id)


def set_audit_attrs(span: Any, **fields: Any) -> None:
    """Set audit attributes on ``span`` using short kwarg names.

    Maps each kwarg to its canonical ``AuditAttrs`` key. Empty / ``None``
    values are skipped so callers can pass optional fields uniformly
    without scattering ``if x: ...`` checks.

    Unknown kwarg names raise ``ValueError`` — typos in attribute names
    are silent killers in real audit pipelines, so this fails loud.

    Args:
        span: The MLflow span to annotate. ``None`` is accepted as a
            no-op (matches the rest of ``_mlflow_tracing`` for the
            case where MLflow isn't installed or no run is active).
        **fields: One or more short-key kwargs. See ``_KWARG_TO_KEY``
            for the supported set.

    Example::

        with safe_span("tool_call") as span:
            set_audit_attrs(
                span,
                operation="tool_call",
                tool_name="classify_intent",
                tool_uc_function="main.tools.classify_intent",
                tool_input_keys="query",
            )
    """
    if span is None:
        return
    for kwarg, value in fields.items():
        if value is None or value == "":
            continue
        if kwarg not in _KWARG_TO_KEY:
            raise ValueError(
                f"set_audit_attrs: unknown kwarg {kwarg!r}. "
                f"Add the key to AuditAttrs and _KWARG_TO_KEY in _audit.py, "
                f"or use set_span_attribute() for one-off non-audit attributes."
            )
        set_span_attribute(span, _KWARG_TO_KEY[kwarg], value)


def hash_for_audit(value: Any, *, length: int = 16) -> str:
    """Hash a value for audit attributes — fingerprint without exfiltrating content.

    SHA-256 of the value's UTF-8 string representation, truncated to
    ``length`` hex chars (default 16 — 64 bits of collision space, enough
    for correlation across traces).

    Used for inputs (so a span records "what input shape was processed"
    without storing the raw input), for user identifiers (when raw user
    ids are too sensitive to log), etc.
    """
    text = str(value).encode("utf-8")
    return hashlib.sha256(text).hexdigest()[:length]


def output_summary(value: Any) -> ToolOutputSummary:
    """Return ``(type_name, size_estimate)`` for a tool output.

    Used to record ``apx.tool.output_type`` and ``apx.tool.output_size``
    without storing the raw output.
    """
    type_name = type(value).__name__
    try:
        size = len(value)  # works for str / list / dict
    except TypeError:
        size = len(str(value))
    return ToolOutputSummary(type_name=type_name, size=size)


def input_keys_summary(arguments: Any) -> str:
    """Return a comma-separated list of input argument names.

    For ``apx.tool.input_keys``. Records the *shape* of the input
    (which keys were passed) without the values themselves.
    """
    if isinstance(arguments, dict):
        return ",".join(sorted(arguments.keys()))
    if isinstance(arguments, str):
        return "<string>"
    return type(arguments).__name__
