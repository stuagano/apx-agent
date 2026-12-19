"""Agent protocol models, type aliases, and context objects."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictInt, ValidationInfo, field_validator, model_validator

from ._service_policies import ServicePoliciesConfig

if TYPE_CHECKING:
    from ._agents import BaseAgent

logger = logging.getLogger(__name__)


class _ToolFn(Protocol):
    """Minimal protocol for tool functions — carries __name__ and __doc__."""

    __name__: str
    __doc__: str | None

    def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


# Hook callables — sync or async, both accepted
BeforeToolHook: TypeAlias = Callable[[str, dict[str, Any]], Any]
"""Called before each tool dispatch: ``hook(tool_name, arguments)``.
Return value is ignored; raising aborts the tool call and propagates."""
AfterToolHook: TypeAlias = Callable[[str, dict[str, Any], Any], Any]
"""Called after each tool dispatch: ``hook(tool_name, arguments, result)``.
Return value is ignored; raising propagates after the tool has run."""
BeforeModelHook: TypeAlias = Callable[[list[Any]], Any]
"""Called before each LLM invocation: ``hook(prompt_messages)``.
``prompt_messages`` is the langchain message list passed to the model.
Return value is ignored; raising aborts the model call."""
AfterModelHook: TypeAlias = Callable[[Any], Any]
"""Called after each LLM invocation: ``hook(response)``.
``response`` is the langchain LLMResult/AIMessage produced by the model.
Return value is ignored; raising propagates after the response is in hand."""

# Agent-level callbacks (ADK-compatible naming)
BeforeAgentCallback: TypeAlias = Callable[[list["Message"]], Any]
"""Called before the agent processes a request: ``callback(messages)``.
Return value is ignored; raising prevents the agent from running."""
AfterAgentCallback: TypeAlias = Callable[[str], Any]
"""Called after the agent produces its final response: ``callback(text)``.
Return value is ignored."""
OnModelErrorCallback: TypeAlias = Callable[[Exception], Any]
"""Called when the model invocation raises: ``callback(exception)``.
Return value is ignored; the original exception still propagates."""
OnToolErrorCallback: TypeAlias = Callable[[str, Exception], Any]
"""Called when a tool call raises: ``callback(tool_name, exception)``.
Return value is ignored; the original exception still propagates."""

# Guardrail callables — return None to pass, or a string to short-circuit
InputGuardrailFn: TypeAlias = Callable[[list["Message"]], "str | None"]
"""Called with the incoming messages before the LLM sees them.
Return ``None`` to let the request through, or a non-empty string to reject it
(the string is returned as the agent's response)."""
OutputGuardrailFn: TypeAlias = Callable[[str], "str | None"]
"""Called with the agent's final text response.
Return ``None`` to pass through, or a non-empty string to replace the output."""

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class GuardrailsConfig(BaseModel):
    """Data-only declaration of built-in guards.

    Declared as ``guardrails=`` on the agent in agent.py.  All guards
    produced here are *additive* over code-defined guards — code hooks run
    first, then config gates.  See ``_guards.build_config_guards``.

    ``extra="forbid"`` is intentional: a typo'd guard key that silently
    disables protection is a security regression; fail loud at startup.
    """

    model_config = ConfigDict(extra="forbid")

    allowed_tools: list[str] | None = None
    """Tool allowlist — ``ToolAllowlist(allowed_tools)``.  ``None`` = no
    allowlist (all tools permitted).  Applied as a ``before_tool`` gate."""

    blocked_tools: list[str] = []
    """Tool denylist — ``ToolDenylist(blocked_tools)``.  Applied as a
    ``before_tool`` gate.  Empty list = no denylist."""

    rate_limit: int | None = None
    """Global calls-per-minute cap — ``RateLimit(per_minute=rate_limit)``.
    ``None`` = no rate limit.  A single bucket shared across all callers
    (per-principal limiting requires a code-defined ``principal_key``)."""

    rate_limit_burst: int | None = None
    """Burst cap for the rate limiter — ``RateLimit(burst=rate_limit_burst)``.
    ``None`` defaults to ``rate_limit`` (one token per interval, no burst).
    Ignored when ``rate_limit`` is ``None``."""

    injection_detection: bool = False
    """When ``True``, appends ``prompt_injection_heuristic()`` to the agent's
    ``input_guardrails`` list to flag common injection attempts at message
    ingestion time."""


class GatewayConfig(BaseModel):
    """Legacy settings for the explicit external-endpoint payload helpers.

    Retained for compatibility; agent deployment does not apply these settings
    to chat. Configure chat credentials and policies on the Gateway service.
    """

    model_config = ConfigDict(extra="forbid")

    credential: str | None = None
    """UC service credential name carrying the external provider's auth."""
    secret_scope: str | None = None
    secret_key: str | None = None
    usage_tracking: bool = True
    guardrails: bool = True
    aws_region: str | None = None
    """AWS region for ``bedrock:`` endpoints (provider config)."""


StoreType = Literal["inmemory", "lakebase", "managed"]
RuntimeTarget = Literal["responses_agent", "durable_agent_server", "omnigent"]
"""``durable_agent_server`` is the native default; ``responses_agent`` (MLflow ResponsesAgent on Apps) is deprecated (ADR 0001).
``omnigent`` (spike) compiles to a managed-Omnigent custom-agent bundle — see docs/running/runtime-targets.md."""
DeployBackend = Literal["agentbricks", "apps_api"]

# Default embedding endpoint for the "persistent" knob's Lakebase memory —
# a Databricks Foundation Model API pay-per-token endpoint present in every
# workspace (no provisioning needed). Dim confirmed against docs/agents/coworker.md.
_DEFAULT_EMBEDDING_MODEL = "databricks-bge-large-en"
_DEFAULT_EMBEDDING_DIM = 1024


class _BackendConfig(BaseModel):
    """Base for the three backend configs — ``extra="forbid"`` plus tolerance
    for the obsolete ``instance_name`` key (dropped in #349, but still present
    in pre-#349 scaffolds, which must keep booting rather than crash at parse)."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _drop_obsolete_instance_name(cls, data: Any) -> Any:
        if isinstance(data, dict) and "instance_name" in data:
            logger.warning(
                "'instance_name' in a memory=/session=/example= backend is obsolete "
                "since #349 (Lakebase connects via host + OAuth token, not the "
                "instance name) — ignoring it. Remove the key to silence this."
            )
            return {k: v for k, v in data.items() if k != "instance_name"}
        return data


REMOVED_EXTRACTION_KEYS = frozenset({"extraction", "strategies", "strategy_prompts", "extract_every_n_turns"})
MEMORY_PIPELINE_HINT = (
    "Distill sessions into memory with an Agent Bricks memory pipeline: "
    "`agentbricks memory pipeline create --session-store <sessions> --memory-store <memory> "
    "--instructions @memory-instructions.md --trigger scheduled`. "
    "See docs/running/managed-stores.md#memory-pipeline."
)


class MemoryRetention(BaseModel):
    """Declared memory retention in days, keyed by namespace (#1090).

    A row older than its namespace's limit (by ``updated_at``) is deleted by the
    Lakebase delete pass. ``default_days`` covers namespaces not listed; when it
    is absent, unlisted namespaces are kept. A future typed strategy maps to a
    namespace, so its retention is declared here under that namespace.
    """

    model_config = ConfigDict(extra="forbid")

    default_days: int | None = Field(default=None, gt=0)
    namespaces: dict[str, int] = {}

    @model_validator(mode="after")
    def _declares_something(self) -> "MemoryRetention":
        if self.default_days is None and not self.namespaces:
            raise ValueError("memory.retention needs default_days or at least one namespace")
        if any(days <= 0 for days in self.namespaces.values()):
            raise ValueError("memory.retention.namespaces days must be positive")
        return self


class MemoryBackendConfig(_BackendConfig):
    """Declarative memory backend — maps to ``memory=``."""

    type: StoreType = "inmemory"
    embedding_model: str | None = None
    embedding_dim: int | None = None
    table_name: str | None = None
    index_name: str | None = None
    auto_create: bool = True
    database: str | None = None
    host: str | None = None
    ensure_extension: bool = True
    store_name: str | None = None
    """Managed memory display name; AgentConfig derives it from the agent name when omitted."""
    namespace_default: str = "default"
    tool_prefix: str = ""
    include: list[str] | None = None
    validate_at_boot: bool = True
    auto_recall: bool = True
    """Recall the caller's top memories into the system prompt each turn (#1087)."""
    recall_k: int = 5
    """Top-k memories auto-recalled per turn."""
    recall_min_score: float = 0.0
    """Relevance threshold: auto-recalled memories scoring below it are dropped."""
    retention: MemoryRetention | None = None
    """Days to keep memories per namespace. Lakebase only: enforced by a delete pass at app start."""
    recall_namespaces: list[str] | None = None
    """Extra namespaces auto-recall searches, added after ``namespace_default``."""

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_extraction(cls, data: Any) -> Any:
        if isinstance(data, dict) and (removed := sorted(REMOVED_EXTRACTION_KEYS & data.keys())):
            raise ValueError(
                f"memory.{', memory.'.join(removed)} {'was' if len(removed) == 1 else 'were'} removed "
                f"(ADR 0001). {MEMORY_PIPELINE_HINT}"
            )
        return data

    def recalled_namespaces(self) -> list[str]:
        """The namespaces auto-recall searches each turn, in order."""
        listed = self.recall_namespaces if self.recall_namespaces is not None else []
        return list(dict.fromkeys([self.namespace_default, *listed]))

    @model_validator(mode="after")
    def _validate_recall_namespaces(self) -> "MemoryBackendConfig":
        if self.recall_namespaces is not None:
            if not self.recall_namespaces or any(not n.strip() for n in self.recall_namespaces):
                raise ValueError("memory.recall_namespaces must list non-blank namespaces")
        return self

    @model_validator(mode="after")
    def _validate_managed_store(self) -> "MemoryBackendConfig":
        if self.retention is not None and self.type != "lakebase":
            raise ValueError(
                f"memory.retention requires type='lakebase'; type={self.type!r} cannot "
                "enforce it (in-memory rows end with the process; the managed "
                "platform states no retention)."
            )
        if self.type == "managed" and self.store_name is not None:
            from ._memory_managed import validate_memory_store_name  # noqa: PLC0415

            validate_memory_store_name(self.store_name)
        return self


class ExampleBackendConfig(_BackendConfig):
    """Declarative example backend — maps to ``example=``."""

    type: StoreType = "inmemory"
    embedding_model: str | None = None
    embedding_dim: int | None = None
    table_name: str | None = None
    index_name: str | None = None
    auto_create: bool = True
    database: str | None = None
    host: str | None = None
    ensure_extension: bool = True
    agent_id: str | None = None
    """Partition key for example rows — defaults to ``config.name`` at attach time."""
    tool_prefix: str = ""
    include: list[str] | None = None
    validate_at_boot: bool = True


class SessionBackendConfig(_BackendConfig):
    """Declarative session backend — maps to ``session=``."""

    type: StoreType = "inmemory"
    table_name: str | None = None
    auto_create: bool = True
    database: str | None = None
    host: str | None = None
    warehouse_id: str | None = None
    validate_at_boot: bool = True
    store_name: str | None = None
    """Managed Session Store name; AgentConfig derives it from the agent name when omitted."""

    @model_validator(mode="after")
    def _managed_binding(self) -> "SessionBackendConfig":
        if self.type == "managed":
            if self.store_name is not None and not self.store_name.strip():
                raise ValueError("session.store_name must be non-empty when supplied")
            if any((self.host, self.database, self.table_name, self.warehouse_id)):
                raise ValueError("Managed sessions use store_name, not Lakebase connection fields")
            if self.auto_create and "auto_create" in self.model_fields_set:
                raise ValueError("Managed sessions are provisioned during deployment; runtime auto_create must be false")
            self.auto_create = False
        elif self.store_name is not None:
            raise ValueError("session.store_name requires type='managed'")
        return self


class DataTagConfig(BaseModel):
    """One governed tag to apply to agent-owned tables — maps to entries in
    ``data= governed_tags``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    """Tag key, e.g. ``apx.agent.owner``. Must be non-empty."""
    values: list[str] | None = None
    """Allowed values for the tag. ``None`` = free-form (no VALUES clause)."""

    @model_validator(mode="after")
    def _non_empty(self) -> "DataTagConfig":
        if not self.name.strip():
            raise ValueError("data= governed_tags name must be non-empty")
        if self.values is not None:
            for v in self.values:
                if not v.strip():
                    raise ValueError(
                        f"data= governed_tags {self.name!r} has an empty value"
                    )
        return self


class DataPolicyConfig(BaseModel):
    """One row-filter or column-mask policy on a table — maps to entries in
    ``data= tables[].policies``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    """Policy name (UC identifier)."""
    type: Literal["row_filter", "column_mask"]
    function: str
    """SQL function body for the policy, e.g. ``region = current_user()``."""
    to: str
    """Principal to grant the policy to (user, group, or service principal)."""
    when: str | None = None
    """Optional WHEN condition for row filters."""
    match_columns: dict[str, str] | None = None
    """For column masks: ``{tag_key: tag_value}`` to match tagged columns."""
    using_columns: list[str] | None = None
    """For column masks: columns to pass to the mask function."""

    @model_validator(mode="after")
    def _non_empty(self) -> "DataPolicyConfig":
        for field_name in ("name", "function", "to"):
            val = getattr(self, field_name)
            if not val.strip():
                raise ValueError(
                    f"data= tables[].policies {field_name} must be non-empty"
                )
        if self.type == "column_mask" and self.match_columns is None and self.using_columns is None:
            raise ValueError(
                f"data= tables[].policies {self.name!r}: "
                "column_mask requires match_columns or using_columns"
            )
        return self


class DataTableConfig(BaseModel):
    """One agent-owned table to tag + optionally policy-protect — maps to
    entries in ``data= tables``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    """Three-part UC name ``catalog.schema.table``."""
    tags: dict[str, str]
    """Tag key→value pairs to set via ``ALTER TABLE ... SET TAGS``."""
    policies: list[DataPolicyConfig] = []
    """Row-filter / column-mask policies on this table."""

    @model_validator(mode="after")
    def _non_empty(self) -> "DataTableConfig":
        if not self.name.strip():
            raise ValueError("data= tables name must be non-empty")
        parts = self.name.split(".")
        if len(parts) != 3 or not all(p.strip() for p in parts):
            raise ValueError(
                f"data= tables {self.name!r} must be a "
                "three-part UC name (catalog.schema.table)"
            )
        if not self.tags:
            raise ValueError(
                f"data= tables {self.name!r} must have at least one tag"
            )
        for k, v in self.tags.items():
            if not k.strip() or not v.strip():
                raise ValueError(
                    f"data= tables {self.name!r} has an empty tag key or value"
                )
        return self


class DataConfig(BaseModel):
    """Declared data governance — maps to ``data=``.

    Compiles to UC ABAC DDL at deploy time: governed tags, table tags, and
    row-filter / column-mask policies."""

    model_config = ConfigDict(extra="forbid")

    governed_tags: list[DataTagConfig] = []
    """Governed tags to create (``CREATE GOVERNED TAG``)."""
    tables: list[DataTableConfig] = []
    """Tables to tag + policy-protect."""


class AutoscaleConfig(BaseModel):
    """Databricks Apps autoscale bounds — maps to ``[tool.apx.deploy] autoscale``."""

    model_config = ConfigDict(extra="forbid")

    min: StrictInt = Field(ge=1, le=5)
    max: StrictInt = Field(ge=1, le=5)

    @model_validator(mode="after")
    def _min_le_max(self) -> "AutoscaleConfig":
        if self.min > self.max:
            raise ValueError("[tool.apx.deploy] autoscale min must be <= max")
        return self


class DeployResourceConfig(BaseModel):
    """Explicit service attachment; never contributes tool identity or user scopes."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["experiment", "sql_warehouse", "serving_endpoint"]
    identifier: str
    permission: Literal["CAN_MANAGE", "CAN_USE", "CAN_QUERY"]

    @model_validator(mode="after")
    def _literal_grant(self) -> "DeployResourceConfig":
        patterns = {
            "experiment": r"[0-9]+",
            "sql_warehouse": r"[a-fA-F0-9]+",
            "serving_endpoint": r"[A-Za-z0-9][A-Za-z0-9_-]*",
        }
        permissions = {"experiment": "CAN_MANAGE", "sql_warehouse": "CAN_USE", "serving_endpoint": "CAN_QUERY"}
        if not re.fullmatch(patterns[self.kind], self.identifier):
            raise ValueError(f"deploy.resources requires a literal {self.kind} identifier")
        if self.permission != permissions[self.kind]:
            raise ValueError(f"deploy.resources {self.kind} requires {permissions[self.kind]}")
        return self


class DeployConfig(_BackendConfig):
    """Declared Apps horizontal scaling — maps to ``[tool.apx.deploy]``.

    ``instances`` (fixed count) XOR ``autoscale`` (min/max); each in 1-5. Drives
    the compile/runtime scaled-in-memory guard, the emitted ``APX_DECLARED_INSTANCES``
    env, and native Apps ``compute_min_instances`` / ``compute_max_instances``
    bundle fields when apx renders ``databricks.yml``.

    ``backend`` selects the durable deploy path. Absent or ``agentbricks`` keeps
    today's Agent Bricks CLI. ``apps_api`` uses the Apps API path and requires
    ``entrypoint``. ``include`` lists extra source paths either durable deploy
    copies into the staged tree; it is empty unless declared."""

    instances: StrictInt | None = Field(default=None, ge=1, le=5)
    autoscale: AutoscaleConfig | None = None
    space: str | None = None
    """Existing App Space destination; its platform controls instance scaling."""
    backend: DeployBackend = "agentbricks"
    entrypoint: str | None = None
    """Module run as ``python -m <entrypoint>``. Required for ``backend = apps_api``."""
    include: list[str] = Field(default_factory=list)
    """Extra project-relative paths staged by the Agent Bricks or Apps API deploy. Not a glob."""
    env: dict[str, str] = Field(default_factory=dict)
    """Literal env merged into the Apps API ``app.yaml``. Empty unless declared."""
    resources: list[DeployResourceConfig] = Field(default_factory=list)
    """Deploy-owned service attachments for dedicated Apps API apps, additional to real tool resources.

    Explicit declarations replace legacy attachments; existing grants are never imported.
    These do not change compiled runtime authorization or forwarded user scopes.
    """

    @field_validator("entrypoint")
    @classmethod
    def _entrypoint_module(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or "${" in value or not re.fullmatch(r"[A-Za-z_][\w.]*", value):
            raise ValueError("deploy.entrypoint must be a Python module name")
        return value

    @field_validator("include")
    @classmethod
    def _include_paths(cls, value: list[str]) -> list[str]:
        for path in value:
            if not path.strip() or path.startswith(("/", "\\")) or ".." in Path(path).parts:
                raise ValueError(f"deploy.include path must stay inside the project: {path!r}")
        return value

    @field_validator("env")
    @classmethod
    def _env_names(cls, value: dict[str, str]) -> dict[str, str]:
        owned = {
            "APX_MODEL", "MLFLOW_TRACKING_URI", "MLFLOW_EXPERIMENT_ID",
            "AGENT_MEMORY_STORE", "AGENT_SESSION_STORE",
        }
        for name in value:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in owned or name.startswith(
                "DATABRICKS_AGENTBRICKS_RUNTIME_STORE_"
            ):
                raise ValueError(f"deploy.env cannot set owned or invalid name {name!r}")
        return value

    @model_validator(mode="after")
    def _exclusive(self) -> "DeployConfig":
        if self.resources:
            if self.backend != "apps_api" or self.space is not None:
                raise ValueError("deploy.resources requires a dedicated backend='apps_api' app")
            keys = [(item.kind, item.identifier) for item in self.resources]
            if len(keys) != len(set(keys)):
                raise ValueError("Duplicate deploy.resources attachment")
        if self.space is not None:
            if not self.space.strip() or "${" in self.space:
                raise ValueError("deploy.space must be a literal non-empty App Space name")
            if self.instances is not None or self.autoscale is not None:
                raise ValueError("App Space selects compute; omit deploy.instances and deploy.autoscale")
        if self.instances is not None and self.autoscale is not None:
            raise ValueError(
                "[tool.apx.deploy] set at most one of 'instances' or 'autoscale', not both"
            )
        if self.backend == "apps_api":
            if self.entrypoint is None:
                raise ValueError("backend='apps_api' requires deploy.entrypoint")
        elif self.entrypoint is not None or self.env:
            raise ValueError("deploy.entrypoint and deploy.env require backend='apps_api'")
        return self


# Memory-knob helpers — shared by LlmAgent (base) and CoworkerAgent (default "persistent")
_KNOB_TO_TYPE: dict[str, StoreType | None] = {
    "off": None,
    "inmemory": "inmemory",
    "local": "inmemory",
    "persistent": "lakebase",
    "managed": "managed",
}


def _managed_store_name(name: str, suffix: Literal["memory", "sessions"]) -> str:
    """Keep the existing memory naming convention within managed-store limits."""
    slug = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-") or "agent"
    # Both resources use the conservative 56-character memory-store name limit.
    limit = 56 - len("apx--") - len(suffix)
    return f"apx-{slug[:limit].rstrip('-')}-{suffix}"


def normalize_memory_knob(
    value: str,
    *,
    catalog: str | None = None,
    schema: str | None = None,
    name: str | None = None,
) -> "tuple[MemoryBackendConfig | None, SessionBackendConfig | None]":
    """Map a one-word memory tier to ``(MemoryBackendConfig, SessionBackendConfig)``.

    Returns ``(None, None)`` for ``"off"``.  Raises for ``"lakebase"`` typed
    literally (needs explicit TOML blocks) and for unknown values.

    When *catalog* and *schema* are provided (DataAgent / CoworkerAgent), the
    table/database names are derived from them so memory lands in the same UC
    location as the agent's data.  Falls back to ``main.default`` for bare
    ``LlmAgent(memory="persistent")`` callers that have no catalog/schema.

    ``"persistent"`` resolves to a Lakebase-backed config pointed at the
    ``LAKEBASE_HOST`` env var. Lakebase requires an embedding endpoint for
    semantic recall (unlike the retired delta store, where it was optional),
    so this defaults to the always-available FMAPI endpoint
    ``databricks-bge-large-en``. If ``LAKEBASE_HOST`` is unset at build time,
    the store fails open (memory disabled, agent still boots) rather than
    crashing — see ``_memory_wiring.py``.
    """
    v = (value or "").strip().lower()
    if v == "lakebase":
        raise ValueError(
            "memory='lakebase' needs connection details the one-word knob can't "
            "carry — pass memory=MemoryBackendConfig(type='lakebase', host=..., database=..., "
            "table_name=..., embedding_model=..., embedding_dim=...) and "
            "session=SessionBackendConfig(type='lakebase', host=..., database=...) on the agent "
            "(a dict works too)."
        )
    if v not in _KNOB_TO_TYPE:
        raise ValueError(
            f"memory={value!r} is not a valid tier; use one of: off, inmemory "
            "(alias local), persistent, managed, or an explicit "
            "memory= block for lakebase."
        )
    tier = _KNOB_TO_TYPE[v]
    if tier is None:
        return (None, None)
    if tier == "managed":
        # Workspace-scoped long-term memory; sessions are declared separately.
        raw = "-".join(part for part in (catalog, schema, name) if part) or "agent"
        store_name = _managed_store_name(raw, "memory")
        return (MemoryBackendConfig(type="managed", store_name=store_name), None)
    if catalog and schema:
        raw = (name or schema).lower()
        slug = re.sub(r"[^a-z0-9_]", "_", raw).strip("_") or "agent"
        table_name: str | None = f"{catalog}.{schema}.apx_{slug}_memory"
        session_table: str | None = f"{catalog}.{schema}.apx_{slug}_sessions"
        database = f"apx_{slug}"
    else:
        table_name = "main.default.apx_memories"
        session_table = "main.default.apx_sessions"
        database = "apx_agent"
    return (
        MemoryBackendConfig(
            type=tier,
            table_name=table_name,
            host="${LAKEBASE_HOST}",
            database=database,
            embedding_model=_DEFAULT_EMBEDDING_MODEL,
            embedding_dim=_DEFAULT_EMBEDDING_DIM,
        ),
        SessionBackendConfig(
            type=tier,
            table_name=session_table,
            host="${LAKEBASE_HOST}",
            database=database,
        ),
    )


class SkillConfig(BaseModel):
    """A loadable skill — a markdown procedure file surfaced as an on-demand tool.

    Skills are declared in the ``skills:`` block of a YAML spec and compiled
    into Python tool declarations by ``generate_project``. At runtime
    the agent can call the skill by name to retrieve its markdown content.

    :param name: Tool name the LLM will call, e.g. ``"sql_analysis"``.
    :param description: One-sentence description shown in the tool schema,
        e.g. ``"Best practices for writing SQL against the sales schema"``.
    :param path: Path to the markdown file relative to the YAML spec,
        e.g. ``"skills/sql_analysis.md"``.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    path: str


def _validate_nonblank_strings(value: Any) -> Any:
    """Reject blank strings in workflow declarations, including list items."""
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("must not be blank")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_nonblank_strings(item)
    return value


class WorkflowHandoff(BaseModel):
    """A declared contract between two stages of an example workflow."""

    model_config = ConfigDict(extra="forbid")

    source: str
    target: str
    input_contract: str
    output_contract: str
    explanation: str

    @field_validator("*", mode="before")
    @classmethod
    def _require_nonblank_strings(cls, value: Any) -> Any:
        return _validate_nonblank_strings(value)


class ExampleWorkflow(BaseModel):
    """A declarative, app-neutral workflow shown in the example experience."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    question: str
    purpose: str
    route: list[str] = Field(min_length=1)
    handoffs: list[WorkflowHandoff] = Field(default_factory=list)
    outcome: str = ""
    follow_ups: list[str] = Field(default_factory=list)

    @field_validator("*", mode="before")
    @classmethod
    def _require_nonblank_strings(cls, value: Any, info: ValidationInfo) -> Any:
        if info.field_name == "outcome" and value == "":
            return value
        return _validate_nonblank_strings(value)


def normalize_workflows(value: Any) -> list[ExampleWorkflow]:
    """Normalize config or app-attached workflow declarations into models."""
    if value is None:
        return []
    if isinstance(value, ExampleWorkflow):
        return [value]
    if isinstance(value, dict):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        raise TypeError("workflows must be a workflow object or a list of workflows")
    return [
        item if isinstance(item, ExampleWorkflow) else ExampleWorkflow.model_validate(item)
        for item in values
    ]


class NativeBinding(BaseModel):
    """Explicit SDK-native remote; legacy string bindings retain A2A transport."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    transport: Literal["native"]
    url: str
    timeout_s: float = Field(default=60, gt=0, le=600)


CUSTOM_CLAIM_PROVIDER = "apx:custom_claim"
"""Reserved ``TenantSqlConfig.provider`` value: the built-in OAuth custom
identity claim provider, which mints the app service principal's token with
``custom_claim=<tenant_id>`` (https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims)."""


def _three_part_uc_names(names: list[str]) -> list[str]:
    """Validate ``catalog.schema.name`` entries (shared by tenant and identity configs)."""
    for name in names:
        parts = name.split(".")
        if len(parts) != 3 or not all(p.strip() for p in parts):
            raise ValueError(f"{name!r} must be a three-part UC name (catalog.schema.name)")
    return names


class TenantSqlConfig(BaseModel):
    """Bring-your-own per-tenant SQL credentials for row-level filtering.

    The app supplies ``provider``, a ``"module:function"`` path to a callable
    that turns a tenant id into a token (a ``str`` or a
    :class:`~apx_agent.TenantToken`), or the reserved value
    ``"apx:custom_claim"`` for the built-in provider that mints the app
    service principal's OAuth token with ``custom_claim=<tenant_id>``.
    SQL tools that opt in run as that token on the pinned warehouse, so
    warehouse views can filter rows per tenant. The tenant id is read from the
    request only when the authenticated upstream caller is in
    ``trusted_callers``; it never comes from the model.
    """

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
    """Import path of the token provider, for example ``"myapp.tokens:for_tenant"``,
    or the reserved ``"apx:custom_claim"`` for the built-in custom-claim provider."""
    warehouse_id: str = Field(min_length=1)
    """Pinned SQL warehouse; tenant mode never auto-selects one."""
    trusted_callers: list[str] = Field(min_length=1)
    """Upstream callers (user id, user name, or email) allowed to name a tenant."""
    tenant_field: str = Field(default="tenant_id", min_length=1)
    """Request field (``custom_inputs`` or the native invocation input) carrying the tenant id."""
    tenant_header: str | None = None
    """Optional HTTP header carrying the tenant id, honored only from a trusted caller."""
    tenant_pattern: str = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
    """Full-match pattern every tenant id must satisfy."""
    refresh_before_s: float = Field(default=60, ge=0)
    """Fetch a new token when a cached one has less than this much lifetime left."""
    default_ttl_s: float = Field(default=300, gt=0)
    """Cache lifetime for a provider that returns a bare token without an expiry."""
    max_tenants: int = Field(default=1024, ge=1)
    """LRU bound on the process-local token cache."""
    views: list[str] = []
    """Tenant-filtered views (``catalog.schema.view``) the tenant credentials read; doctor checks their grants."""
    base_tables: list[str] = []
    """Tables behind ``views`` (``catalog.schema.table``). Doctor flags any direct read grant on them."""
    tenant_principal: str | None = None
    """UC principal the tenant credentials act as (user, service principal application id, or group).

    Optional; when set, doctor checks its grants as well as the app service principal's."""
    claim_grant: Literal["client_credentials", "token_exchange"] = "client_credentials"
    """OAuth grant the built-in custom-claim provider uses to mint the app service
    principal's token with ``custom_claim=<tenant_id>``. ``token_exchange`` first
    mints a plain service-principal token, then exchanges it with the claim.
    Applies only to ``provider="apx:custom_claim"``."""

    @field_validator("tenant_pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"tenant_pattern is not a valid regular expression: {exc}") from exc
        return value

    @field_validator("views", "base_tables")
    @classmethod
    def _three_part(cls, names: list[str]) -> list[str]:
        return _three_part_uc_names(names)

    @model_validator(mode="after")
    def _views_are_not_base_tables(self) -> "TenantSqlConfig":
        both = sorted(set(self.views) & set(self.base_tables))
        if both:
            raise ValueError(f"listed as both a view and a base table: {', '.join(both)}")
        return self

    @model_validator(mode="after")
    def _claim_grant_needs_builtin_provider(self) -> "TenantSqlConfig":
        if self.provider != CUSTOM_CLAIM_PROVIDER and self.claim_grant != "client_credentials":
            raise ValueError(f"claim_grant applies only to provider {CUSTOM_CLAIM_PROVIDER!r}")
        return self


class QueryIdentityConfig(BaseModel):
    """One identity setting: the query identity resolves per request (#1448).

    Resolution order, per request:

    1. The request names an external user or tenant (``claim_field`` /
       ``claim_header``) and the authenticated upstream caller is in
       ``trusted_callers``: SQL tools run as the app service principal with
       that value as the OAuth custom identity claim, so a dynamic view or
       ABAC policy on ``current_oauth_custom_identity_claim()`` filters rows.
       A claim value from any other caller is refused, never ignored.
    2. A Databricks user calls (an Apps OBO token is present): tools run as
       that user, the same as with no setting at all.
    3. Neither is present: tools run as the app service principal.

    With no ``trusted_callers`` the claim path is off and only cases 2 and 3
    apply — the default behavior, declared explicitly.
    """

    model_config = ConfigDict(extra="forbid")

    trusted_callers: list[str] = []
    """Upstream callers (user id, user name, or email) allowed to name an external user or tenant."""
    claim_field: str = Field(default="tenant_id", min_length=1)
    """Request field (``custom_inputs`` or the native invocation input) carrying the external user or tenant."""
    claim_header: str | None = None
    """Optional HTTP header carrying the value, honored only from a trusted caller."""
    claim_pattern: str = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
    """Full-match pattern every claim value must satisfy."""
    warehouse_id: str | None = None
    """Pinned SQL warehouse for the claim path; required when ``trusted_callers`` is set. Never auto-selected."""
    views: list[str] = []
    """Claim-filtered views (``catalog.schema.view``) the app service principal reads; doctor checks their grants."""
    base_tables: list[str] = []
    """Tables behind ``views`` (``catalog.schema.table``). Doctor flags any direct read grant on them."""
    claim_grant: Literal["client_credentials", "token_exchange"] = "client_credentials"
    """OAuth grant used to mint the app service principal's token with the custom identity claim."""

    @field_validator("claim_pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"claim_pattern is not a valid regular expression: {exc}") from exc
        return value

    @field_validator("views", "base_tables")
    @classmethod
    def _three_part(cls, names: list[str]) -> list[str]:
        return _three_part_uc_names(names)

    @model_validator(mode="after")
    def _claim_path_needs_a_warehouse(self) -> "QueryIdentityConfig":
        if self.trusted_callers and not self.warehouse_id:
            raise ValueError(
                "query_identity.warehouse_id is required when trusted_callers enables the custom-claim path"
            )
        both = sorted(set(self.views) & set(self.base_tables))
        if both:
            raise ValueError(f"listed as both a view and a base table: {', '.join(both)}")
        return self

    def _as_tenant_sql(self) -> "TenantSqlConfig":
        """The equivalent tenant config the runtime enforces: the built-in custom-claim provider."""
        if not self.trusted_callers or not self.warehouse_id:
            raise ValueError("the custom-claim path needs trusted_callers and warehouse_id")
        return TenantSqlConfig(
            provider=CUSTOM_CLAIM_PROVIDER,
            warehouse_id=self.warehouse_id,
            trusted_callers=self.trusted_callers,
            tenant_field=self.claim_field,
            tenant_header=self.claim_header,
            tenant_pattern=self.claim_pattern,
            views=self.views,
            base_tables=self.base_tables,
            claim_grant=self.claim_grant,
        )


class AgentConfig(BaseModel):
    """Agent configuration — declared as agent constructor arguments in agent.py or constructed directly."""

    _from_agent_py: frozenset[str] = PrivateAttr(default_factory=frozenset)
    """Fields read statically from agent.py literals rather than the TOML (named in conflicts)."""

    name: str
    target: RuntimeTarget = "durable_agent_server"
    """Compilation contract. Omitted ``target`` means the native durable
    server. ``responses_agent`` (the MLflow ResponsesAgent runtime) is
    deprecated and will be removed after one release."""
    host: Literal["apps"] | None = None
    """Where the compiled agent executes: Databricks Apps (Model Serving was removed)."""

    @field_validator("host", mode="before")
    @classmethod
    def _host_model_serving_removed(cls, value: Any) -> Any:
        if value == "model_serving":
            raise ValueError("host: Model Serving was removed: apx deploys agents to Databricks Apps. "
                             "Set host = \"apps\" (or drop it) in [tool.apx.deploy].")
        return value
    identity: str | None = None
    """The agent's own principal — its default execution identity (#816).

    ``"sp"`` is the App's service principal, ``"obo"`` runs every undeclared
    tool as the calling user, and ``"named-sp:<name>"`` names the service
    principal those tools run as. A tool that declares its own ``identity``
    overrides this. A named principal is only honest when it *is* the App's
    own service principal: Databricks Apps injects one set of credentials,
    and deploy rejects a name the App record does not carry.
    """

    @field_validator("identity")
    @classmethod
    def _validate_agent_identity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from ._tool_scope import _validate_identity

        try:
            _validate_identity(value)
        except ValueError as exc:
            raise ValueError(
                f"identity: {exc}"
            ) from exc
        return value
    recovery: bool = False
    """Opt into checkpoint recovery; tools must tolerate replay of uncommitted work."""
    description: str = ""
    model: str = "databricks-meta-llama-3-3-70b-instruct"

    @field_validator("model")
    @classmethod
    def _validate_chat_model(cls, value: str) -> str:
        from ._llm import validate_chat_model

        # Tool-only/dev configurations use an empty model to disable chat.
        return validate_chat_model(value) if value else value

    instructions: str = ""  # system prompt prepended to every conversation
    temperature: float | None = None  # None = use model default
    max_tokens: int | None = None  # None = use model default
    max_iterations: int = 10  # safety cap on the tool-calling loop
    vector_search_index: str | None = None  # FQ index name; wired as a vector_search_tool by finalize_agent
    sub_agents: list[str] = []  # URLs (or $ENV_VAR refs) of remote agents to consume as tools
    bindings: dict[str, str | NativeBinding] = Field(default_factory=dict)
    """Logical leaf to A2A card URL / `$ENV_VAR`, or explicit native App binding."""
    url: str | None = None  # Public URL of this agent (supports $ENV_VAR); used for registry self-announcement
    registry: str | None = None  # URL of an agent registry to auto-register with on startup (supports $ENV_VAR)
    api_prefix: str = "/api"  # route prefix for tool endpoints
    examples: list[str] = []
    """Starter prompts shown on the dev-UI landing page (the ``examples=`` agent keyword).

    UI-only metadata: surfaced to the chat landing as clickable starter chips;
    does not affect runtime agent behavior. Distinct from ``example`` (the
    declarative example *backend* config)."""
    workflows: list[ExampleWorkflow] = Field(default_factory=list)
    """Declarative example workflows shown alongside starter prompts."""

    @field_validator("workflows", mode="before")
    @classmethod
    def _normalize_workflows(cls, value: Any) -> list[ExampleWorkflow]:
        return normalize_workflows(value)

    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    """Built-in guard configuration — see ``guardrails=``."""
    gateway: GatewayConfig | None = None
    """Legacy external-endpoint settings; not applied to the chat model.
    Configure chat providers and policies on the AI Gateway model service."""
    service_policies: ServicePoliciesConfig = Field(default_factory=ServicePoliciesConfig)
    """Portable Service Policy declaration and native/local lifecycle mode."""
    template: dict[str, Any] | None = None
    """YAML spec only: ``template: {name: data, catalog: main, schema: sales}``.

    ``generate_project`` renders it into ``agent.py`` (``DataAgent(...)`` /
    ``CoworkerAgent(...)``); the ``name`` key selects the registered template and
    the other keys become its spec. A pyproject cannot set it, and ``resolve_agent``
    always imports the agent from ``agent.py``.
    """
    agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """YAML graph leaf declarations keyed by local agent name.

    Each value declares one leaf agent, for example
    ``{"type": "data", "catalog": "main", "schema": "sales"}`` or
    ``{"type": "agent", "instructions": "..."}``. ``generate_project``
    materializes these into explicit Python constructors in ``agent.py``.
    """

    root: dict[str, Any] | None = None
    """YAML graph root declaration.

    Examples: ``{"type": "router", "agents": ["sales", "support"]}`` or
    ``{"type": "sequential", "agents": ["plan", "answer"]}``.
    """

    knowledge: str | None = None
    """Path to an OKF bundle directory used to ground this agent.

    Declared with ``knowledge="./.apx/okf"`` on the agent. When set, grounding loads
    directly from this bundle (highest-priority baked source) instead of the
    cwd upward-walk. Relative to the project root."""

    memory: MemoryBackendConfig | None = None
    """Declarative memory backend — see ``memory=``."""

    example: ExampleBackendConfig | None = None
    """Declarative example backend — see ``example=``."""

    app_state: dict[str, Any] = Field(default_factory=dict)
    """Deploy-time constants seeded as ``app:<key>`` on every invoke (#1233).

    Keys may be written with or without the ``app:`` prefix. Values are JSON
    scalars or nested arrays and objects. A coworker YAML spec sets this as
    ``app_state:``; ``generate_project`` writes it onto the root agent.
    ``agent.toml`` and ``[tool.apx]`` do not hold it.
    """

    @field_validator("app_state", mode="before")
    @classmethod
    def _normalize_app_state(cls, value: Any) -> Any:
        if value is None:
            return {}
        from ._app_state import normalize_app_state

        return normalize_app_state(value)

    session: SessionBackendConfig | None = None
    """Declarative session backend — see ``session=``.

    Native durable agents receive a managed Session Store when this is omitted.
    Declare ``store_name`` only to override that derived binding. Long-term
    memory stays a separate, explicit opt-in.
    """

    deploy: DeployConfig | None = None
    """Declared Apps horizontal scaling — see ``[tool.apx.deploy]``."""

    data: DataConfig | None = None
    """Declared data governance (ABAC tags + policies) — see ``data=``."""

    tenant_sql: TenantSqlConfig | None = None
    """Bring-your-own per-tenant SQL credentials — see ``tenant_sql=``.

    Deprecated (#1448): use ``query_identity=``. ``tenant_sql=`` keeps its
    strict behavior — every request must name a tenant — as the documented
    escape hatch for bring-your-own token providers."""

    query_identity: QueryIdentityConfig | None = None
    """One identity setting — the query identity resolves per request (#1448).

    Replaces ``tenant_sql=``: declare ``trusted_callers`` to enable the
    custom-claim path; with none, requests run as the OBO user or the app
    service principal. See ``docs/safety/identity-passthrough.md``."""

    tools: list[dict[str, Any]] = []
    """Tool declarations from a YAML spec ``tools:`` block.

    Each entry selects an existing factory:
    ``{"type": "genie", "space_id": "abc", "name": "ask_sales"}``.
    ``generate_project`` compiles these into explicit Python factory calls
    in ``tools/``, imported by ``agent.py``. Tool declarations are not loaded
    from pyproject.toml at runtime.
    """

    skills: list[SkillConfig] = []
    """Skill declarations from a YAML spec ``skills:`` block.

    Each entry names a markdown file that the agent can load on demand.
    ``generate_project`` copies the file into the project and emits a
    Python ``skill_tool`` declaration in the tools package.
    """

    executor: str = "langgraph"
    """Harness to use for this agent.

    ``'langgraph'`` (default) compiles the agent to a LangGraph
    ``CompiledStateGraph`` via :func:`~apx_agent._compile.compile_to_langgraph`.
    This supports all agent topologies (SequentialAgent, LoopAgent, etc.).

    ``'openai-compat'`` uses :class:`~apx_agent._claude_sdk_executor.OpenAICompatExecutor`
    — a native OpenAI-compatible agentic loop with no LangGraph dependency.
    Suitable for :class:`~apx_agent._agents.LlmAgent` instances with a flat
    tool list.  Agents with composite topologies fall back to ``'langgraph'``
    automatically with a warning.  This is **not** Anthropic's Agent SDK; the
    legacy name ``'claude-sdk'`` is accepted as an alias with a
    ``FutureWarning``.
    """

    @field_validator("executor")
    @classmethod
    def _resolve_executor_alias(cls, v: str) -> str:
        from ._executor_factory import resolve_executor_name  # noqa: PLC0415

        return resolve_executor_name(v)

    @model_validator(mode="after")
    def _query_identity_derives_tenant_sql(self) -> "AgentConfig":
        if self.query_identity is None:
            return self
        if "tenant_sql" in self.model_fields_set:
            raise ValueError("declare identity once: query_identity= replaces tenant_sql=; set one, not both")
        if self.query_identity.trusted_callers:
            # The runtime already knows how to enforce this exact shape; the
            # per-request leniency lives in the served handlers, keyed off
            # query_identity itself.
            self.tenant_sql = self.query_identity._as_tenant_sql()
            # A derivation is not a declaration: assigning above marked the
            # field as set, and resolve_settings must not read it as a
            # conflicting tenant_sql= declaration.
            self.__pydantic_fields_set__.discard("tenant_sql")
        return self

    @model_validator(mode="after")
    def _runtime_contract(self) -> "AgentConfig":
        session_declared = "session" in self.model_fields_set
        if self.recovery and self.target != "durable_agent_server":
            raise ValueError("recovery requires target='durable_agent_server'")
        if self.target == "durable_agent_server":
            if self.session is not None and self.session.type != "managed":
                # Omitted target means durable since #938, so a pre-#938 config
                # with a non-managed session lands here; name the one-line fix.
                raise ValueError(
                    f"Declared durable sessions require type='managed' (got {self.session.type!r}); "
                    "switch to session.type = \"managed\", or add target = \"responses_agent\" "
                    "(deprecated) to keep this session backend. Explicit checkpointers remain available "
                    "through compile_agent"
                )
            # Agent Bricks provisions this store. Customers override the name;
            # they do not opt into the managed session itself.
            if self.session is None:
                self.session = SessionBackendConfig(type="managed")
        else:
            if self.deploy is not None and (self.deploy.space is not None or self.deploy.backend == "apps_api"):
                raise ValueError("deploy.space and backend='apps_api' require target='durable_agent_server'")
            if self.session is not None and self.session.type == "managed":
                raise ValueError("Managed Session Store binding currently requires target='durable_agent_server'")
        # Copy nested models so reusing a backend declaration in another agent
        # does not accidentally reuse the first agent's derived store name.
        if self.memory is not None and self.memory.type == "managed" and self.memory.store_name is None:
            self.memory = self.memory.model_copy(update={"store_name": _managed_store_name(self.name, "memory")})
        if self.session is not None and self.session.type == "managed" and self.session.store_name is None:
            self.session = self.session.model_copy(update={"store_name": _managed_store_name(self.name, "sessions")})
        if not session_declared:
            # A filled-in default is not a declaration: resolve_settings must let an agent's own
            # session= fill this gap (3b-3a). Assigning above marked the field as set.
            self.__pydantic_fields_set__.discard("session")
        return self


def is_native_durable_project(config: AgentConfig) -> bool:
    """A durable project deployed without a Bundle: dedicated, or any Apps API deploy.

    Apps API apps deploy without a ``databricks.yml`` whether or not they
    declare an App Space (#1356, #1361); only Bundle-managed space deploys
    (the Agent Bricks backend) keep the Bundle shape. Generation and teardown
    share this predicate so the two never disagree about a project's shape.
    """
    return config.target == "durable_agent_server" and (
        config.deploy is None
        or config.deploy.space is None
        or config.deploy.backend == "apps_api"
    )


def workflow_prompts(
    config: AgentConfig, workflows: list[ExampleWorkflow] | None = None
) -> list[str]:
    """Merge configured starter prompts with unique workflow questions."""
    workflows = config.workflows if workflows is None else workflows
    prompts: list[str] = []
    seen: set[str] = set()
    for prompt in [*config.examples, *(workflow.question for workflow in workflows)]:
        if prompt not in seen:
            seen.add(prompt)
            prompts.append(prompt)
    return prompts


class AgentTool(BaseModel):
    """A tool derived from a plain Python function or a remote sub-agent."""

    name: str
    description: str
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    sub_agent_url: str | None = None  # set for sub-agent tools, None for local tools
    # Caller allowlist (#831) — MCP list_tools filters on it. Never serialized:
    # the card must not publish who may call a tool.
    callers: tuple[str, ...] = Field(default=(), exclude=True)


# ---------------------------------------------------------------------------
# Remote tool schema helpers (#442)
# ---------------------------------------------------------------------------


def message_input_schema() -> dict[str, Any]:
    """The free-text fallback input schema for delegating to a remote agent.

    Used when a remote card advertises no usable structured ``inputSchema``
    (absent, null, or the #439 zero-argument empty-object schema) — the
    delegate then takes a single ``message`` string.
    """
    return {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "Message to send"},
        },
        "required": ["message"],
    }


def sanitize_tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy *schema*, dropping any ``additionalProperties`` that is not ``False``.

    FMAPI rejects tool schemas whose ``additionalProperties`` is anything but
    ``False`` or absent, 500-ing every conversation at the first LLM call
    (#439). A remote agent card is untrusted input — it must not be able to
    smuggle a schema through the descriptor that breaks the orchestrator's
    own LLM calls (#442).
    """

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                k: _walk(v)
                for k, v in node.items()
                if not (k == "additionalProperties" and v is not False)
            }
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    return _walk(schema)


def structured_input_schema(schema: Any) -> dict[str, Any] | None:
    """Sanitized copy of a card skill's ``inputSchema`` when it can drive a
    typed delegate; ``None`` means "fall back to the ``message`` wrapper".

    Usable means: a non-empty object schema whose property names are safe
    Python identifiers — they become real function parameters on the delegate,
    so keywords, non-identifiers, ``model_``-prefixed names (pydantic
    ``create_model`` collisions), and ``headers`` (the delegate's dependency
    parameter) all disqualify the schema. The #439 zero-argument empty-object
    schema has no properties and therefore also falls back (#442).
    """
    import keyword

    if not isinstance(schema, dict) or schema.get("type") != "object":
        return None
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return None
    for prop in properties:
        if (
            not isinstance(prop, str)
            or not prop.isidentifier()
            or keyword.iskeyword(prop)
            or prop.startswith("model_")
            or prop == "headers"
        ):
            return None
    return sanitize_tool_schema(schema)


# ---------------------------------------------------------------------------
# ResponsesAgent protocol models (MLflow/Databricks)
# ---------------------------------------------------------------------------


class Message(BaseModel):
    """A single message in the conversation history."""

    role: str  # "user" | "assistant" | "system" | "tool"
    content: str
    id: str | None = None
    name: str | None = None
    tool_call_id: str | None = None


# ---------------------------------------------------------------------------
# A2A discovery card models
# ---------------------------------------------------------------------------


class A2ACapabilities(BaseModel):
    a2aVersion: str = "0.3.0"
    streaming: bool = True
    multiTurn: bool = True


class A2AProvider(BaseModel):
    name: str = "Databricks"
    url: str = "https://databricks.com"


class A2AAuthScheme(BaseModel):
    type: str = "bearer"
    name: str = "Databricks OBO token"


class A2ASkill(BaseModel):
    id: str
    name: str
    description: str
    inputSchema: dict[str, Any] | None = None
    outputSchema: dict[str, Any] | None = None


FLOW_GRAPH_SCHEMA_VERSION = "apx.flow_graph.digest.v1"
FLOW_GRAPH_DIGEST_ENDPOINT = "/_apx/topology/digest"
FLOW_GRAPH_FULL_GRAPH_ENDPOINT = "/_apx/topology.json"
FLOW_GRAPH_LAST_ROUTE_ENDPOINT = "/_apx/traces/last-route"
FLOW_GRAPH_TOOL_NAME = "get_agent_flow_graph"


class A2AFlowGraph(BaseModel):
    """Flow-graph discovery metadata on ``/.well-known/agent.json``."""

    schemaVersion: str = FLOW_GRAPH_SCHEMA_VERSION
    digestEndpoint: str = FLOW_GRAPH_DIGEST_ENDPOINT
    fullGraphEndpoint: str = FLOW_GRAPH_FULL_GRAPH_ENDPOINT
    lastRouteEndpoint: str = FLOW_GRAPH_LAST_ROUTE_ENDPOINT
    toolName: str = FLOW_GRAPH_TOOL_NAME
    toolEndpoint: str


class AgentCard(BaseModel):
    """A2A discovery card served at /.well-known/agent.json."""

    schemaVersion: str = "1.0"
    name: str
    description: str
    url: str = ""  # populated at request time from request.base_url
    protocolVersion: str = "0.3.0"
    capabilities: A2ACapabilities = A2ACapabilities()
    provider: A2AProvider = A2AProvider()
    authSchemes: list[A2AAuthScheme] = [A2AAuthScheme()]
    skills: list[A2ASkill] = []
    # A card we did not author can carry the prompt and tools the mesh should
    # use. Empty on cards we serve; read by RemoteDatabricksAgent (#834).
    instructions: str = ""
    tools: list[dict[str, Any]] = []
    mcpEndpoint: str | None = None  # SSE URL for MCP clients; populated at request time
    # Set by a DurableAgentServer host: peers post the durable contract here
    # instead of MLflow's /invocations (#980). Populated at request time.
    invocationsEndpoint: str | None = None
    flowGraph: A2AFlowGraph | None = None


class AgentContext:
    """Provides agent config, tool registry, and root agent to route handlers."""

    def __init__(
        self,
        config: AgentConfig,
        tools: list[AgentTool],
        card: AgentCard,
        agent: "BaseAgent",
        schema: "dict | None" = None,
    ):
        self.config = config
        self.tools = tools
        self.card = card
        self.agent = agent
        self.schema = schema
        self._tool_map: dict[str, AgentTool] = {t.name: t for t in tools}

    def get_tool(self, name: str) -> AgentTool | None:
        return self._tool_map.get(name)
def workflows_for_context(ctx: AgentContext) -> list[ExampleWorkflow]:
    """Resolve configured workflows, then an optional app-owned metadata hook."""
    if ctx.config.workflows:
        return ctx.config.workflows
    return normalize_workflows(getattr(ctx.agent, "__apx_workflows__", None))
