"""Declarative workflow spec (v1) and the Omnigent saved-workflow compiler.

A workflow spec is a reviewable YAML/JSON declaration of a governed workflow:
steps and their dependencies, typed inputs and outputs, approval gates, tools
(UC functions, UC MCP services, Genie spaces, Python entrypoints), agent
references, policies, identity mode and a spec version.
:func:`parse_workflow_spec` validates a decoded spec (unknown
fields, missing dependencies, cycles, bad types — every error names the
field and the offending value), and :func:`compile_workflow` lowers a valid
spec to the Omnigent
saved-workflow payload (``POST /v1/workflows``), reporting each declared
field the platform format cannot represent yet instead of dropping it
silently.

The platform format is modelled on Omnigent's public sources
(``omnigent/entities/workflow.py``, ``omnigent/entities/session_journal.py``,
``omnigent/server/schemas.py``): a saved workflow is a name (one line, <= 80
chars), a description (<= 2,000 chars) and at most 100 steps, each step an
``{"id", "name", "goal", "depends_on"}`` object with no other fields, unique
IDs, dependencies inside the graph and no cycles. :func:`parse_saved_workflow`
re-implements that normalization for read-back, so round-trip tests can prove
the platform-supported parts of a spec survive compilation.

See ``docs/design/workflow-spec.md`` for the format reference and the gap
list, and ``python/examples/omnigent-workflow-spec/`` for an example.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

SPEC_VERSION = 1
WORKFLOW_NAME_MAX_CHARS = 80
WORKFLOW_DESCRIPTION_MAX_CHARS = 2000
MAX_STEPS = 100
# The platform caps a plan's normalized JSON at 32 KiB (PLAN_MAX_RAW_BYTES).
PLAN_MAX_RAW_BYTES = 32 * 1024
STEP_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_APPROVER_RE = re.compile(r"(role|user):\S+")

WORKFLOW_SPEC_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "workflow_spec_v1.schema.json"
)

# Top-level fields read-back tolerates beyond the create body: the server's
# workflow object adds them (`GET /v1/workflows/{id}`).
_SERVER_FIELDS = frozenset({
    "id", "object", "created_at", "updated_at", "is_draft", "viewer_role",
    "owner_display_name", "shareable", "planning_session_id", "description_source",
})
_CREATE_FIELDS = frozenset({"name", "description", "steps"})
_STEP_FIELDS = frozenset({"id", "name", "goal", "depends_on"})
_STEP_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class WorkflowSpecError(ValueError):
    """A workflow spec or saved-workflow payload fails validation.

    The message names the offending field, e.g.
    ``steps[2].depends_on: unknown step id(s): fetch`` or
    ``steps: dependencies form a cycle among: a, b``.
    """


# ---------------------------------------------------------------------------
# Spec models (pydantic — the JSON Schema artifact is generated from these)
# ---------------------------------------------------------------------------


class JsonSchemaNode(BaseModel):
    """The JSON-Schema subset the spec uses for typed inputs and outputs."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["string", "number", "integer", "boolean", "array", "object", "null"]
    description: str | None = None
    properties: dict[str, "JsonSchemaNode"] | None = None
    items: "JsonSchemaNode | None" = None
    required: list[str] | None = None
    enum: list[str] | None = None

    @model_validator(mode="after")
    def _check_required_names(self) -> "JsonSchemaNode":
        if self.required is None:
            return self
        if self.properties is None:
            raise ValueError("required lists names but properties is not set")
        missing = [name for name in self.required if name not in self.properties]
        if missing:
            raise ValueError(f"required names not in properties: {', '.join(missing)}")
        return self


class GateSpec(BaseModel):
    """An approval gate: a human decision before the gated step's side effect.

    ``approvers`` are generic principals — ``role:<name>`` (e.g.
    ``role:manager``) or ``user:<email>`` — never baked-in identities.
    """

    model_config = ConfigDict(extra="forbid")

    decisions: list[Literal["approve", "deny"]] = Field(min_length=1)
    approvers: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)

    @field_validator("approvers")
    @classmethod
    def _approver_form(cls, value: list[str]) -> list[str]:
        for approver in value:
            if not _APPROVER_RE.fullmatch(approver):
                raise ValueError(f"approver {approver!r} must be 'role:<name>' or 'user:<email>'")
        return value

    @field_validator("decisions")
    @classmethod
    def _unique_decisions(cls, value: list[Literal["approve", "deny"]]) -> list[Literal["approve", "deny"]]:
        if len(set(value)) != len(value):
            raise ValueError("decisions lists a decision twice")
        return value


class ToolSpec(BaseModel):
    """A declared tool: a UC function, a UC MCP service, a Genie space, or a
    Python entrypoint.

    Each kind takes exactly one locator field: ``name`` (three-part UC name),
    ``space_id`` (Genie space) or ``entrypoint`` (``module:function``). A
    ``mcp_service`` also takes an optional ``tools`` allowlist naming which of
    the service's tools the workflow may call.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["uc_function", "genie_space", "python", "mcp_service"]
    description: str | None = None
    name: str | None = None
    space_id: str | None = None
    entrypoint: str | None = None
    tools: list[str] | None = None

    @model_validator(mode="after")
    def _locator_for_kind(self) -> "ToolSpec":
        required = {
            "uc_function": "name",
            "genie_space": "space_id",
            "python": "entrypoint",
            "mcp_service": "name",
        }[self.kind]
        locators = {"name": self.name, "space_id": self.space_id, "entrypoint": self.entrypoint}
        if locators[required] is None:
            raise ValueError(f"kind {self.kind!r} requires {required!r}")
        extras = [field for field, value in locators.items() if field != required and value is not None]
        if extras:
            raise ValueError(f"kind {self.kind!r} does not take: {', '.join(extras)}")
        if self.tools is not None and self.kind != "mcp_service":
            raise ValueError(f"kind {self.kind!r} does not take: tools")
        if self.kind == "mcp_service" and self.name is not None:
            parts = self.name.split(".")
            if len(parts) != 3 or not all(part.strip() for part in parts):
                raise ValueError(
                    f"name {self.name!r} must be a three-part UC name (catalog.schema.service)"
                )
        return self


class PolicySpec(BaseModel):
    """A declarative policy over steps, in the apx PolicyGate vocabulary."""

    model_config = ConfigDict(extra="forbid")

    effect: Literal["allow", "ask", "deny"]
    steps: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)


class IdentitySpec(BaseModel):
    """Who the workflow's steps act as.

    ``session_owner`` is the managed-platform behaviour today; ``per_hop_obo``
    declares per-hop on-behalf-of identity, which the platform cannot yet
    represent (the compiler reports it).
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["session_owner", "per_hop_obo"]


class StepSpec(BaseModel):
    """One workflow step: the platform graph fields plus apx declarations.

    ``id``/``name``/``goal``/``depends_on`` map to the platform step format;
    ``tools``/``gate``/``output``/``agent`` are declarations the compiler
    reports as unrepresentable on the platform today. ``agent`` names a
    registered agent (Agent Registry) to run the step, resolved at runtime.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=STEP_ID_PATTERN)
    name: str = Field(min_length=1, max_length=WORKFLOW_NAME_MAX_CHARS)
    goal: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    gate: GateSpec | None = None
    output: JsonSchemaNode | None = None
    agent: str | None = Field(default=None, min_length=1)


class WorkflowSpec(BaseModel):
    """A declarative workflow spec (v1)."""

    model_config = ConfigDict(extra="forbid")

    spec_version: int
    name: str = Field(min_length=1, max_length=WORKFLOW_NAME_MAX_CHARS)
    description: str = Field(min_length=1, max_length=WORKFLOW_DESCRIPTION_MAX_CHARS)
    identity: IdentitySpec | None = None
    inputs: JsonSchemaNode | None = None
    outputs: JsonSchemaNode | None = None
    tools: dict[str, ToolSpec] = Field(default_factory=dict)
    policies: dict[str, PolicySpec] = Field(default_factory=dict)
    steps: list[StepSpec] = Field(min_length=1, max_length=MAX_STEPS)

    @field_validator("spec_version")
    @classmethod
    def _known_version(cls, value: int) -> int:
        if value != SPEC_VERSION:
            raise ValueError(f"spec_version must be {SPEC_VERSION}, got {value}")
        return value

    @model_validator(mode="after")
    def _cross_field(self) -> "WorkflowSpec":
        errors: list[str] = []
        for field, schema in (("inputs", self.inputs), ("outputs", self.outputs)):
            if schema is not None and schema.type != "object":
                errors.append(f"{field}.type: must be 'object' (a workflow takes named values), got {schema.type!r}")
        ids = [step.id for step in self.steps]
        duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
        if duplicates:
            errors.append(f"steps: duplicate step id(s): {', '.join(duplicates)}")
        known = set(ids)
        for index, step in enumerate(self.steps):
            missing = [dep for dep in step.depends_on if dep not in known]
            if missing:
                errors.append(f"steps[{index}].depends_on: unknown step id(s): {', '.join(missing)}")
            if len(set(step.depends_on)) != len(step.depends_on):
                errors.append(f"steps[{index}].depends_on: lists a dependency twice")
            undeclared = [tool for tool in step.tools if tool not in self.tools]
            if undeclared:
                errors.append(f"steps[{index}].tools: not declared in tools: {', '.join(undeclared)}")
        for policy_name, policy in self.policies.items():
            missing = [step_id for step_id in policy.steps if step_id not in known]
            if missing:
                errors.append(f"policies.{policy_name}.steps: unknown step id(s): {', '.join(missing)}")
        cycle = _cyclic_steps(self.steps)
        if cycle:
            errors.append(f"steps: dependencies form a cycle among: {', '.join(cycle)}")
        if errors:
            raise ValueError("\n".join(errors))
        return self


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------


def _error_path(loc: tuple[Any, ...]) -> str:
    """Render a pydantic error location as a field path: steps[2].depends_on."""
    parts: list[str] = []
    for part in loc:
        if isinstance(part, int):
            parts.append(f"[{part}]")
        else:
            parts.append("." if parts else "")
            parts.append(str(part))
    path = "".join(parts).replace(".[", "[")
    return path if path else "spec"


def _error_line(error: Mapping[str, Any]) -> str:
    """One error line: the field path, the message, and the offending value.

    The value is appended only when it is a scalar the message does not
    already quote — e.g. ``tools.t.kind: Input should be ... (got 'webhook')``.
    """
    line = f"{_error_path(tuple(error['loc']))}: {error['msg']}"
    value = error.get("input")
    if isinstance(value, (str, int, float, bool)) and repr(value) not in line:
        line += f" (got {value!r})"
    return line


def parse_workflow_spec(data: Any) -> WorkflowSpec:
    """Validate a decoded spec mapping and return the spec.

    :raises WorkflowSpecError: If any field is invalid — unknown fields,
        missing dependencies, cycles or bad types — with every error naming
        the field.
    """
    if not isinstance(data, Mapping):
        raise WorkflowSpecError(f"spec must be a mapping at the top level, got {type(data).__name__}")
    try:
        return WorkflowSpec.model_validate(data)
    except ValidationError as exc:
        lines = [_error_line(error) for error in exc.errors()]
        raise WorkflowSpecError("invalid workflow spec:\n" + "\n".join(lines)) from exc


def load_workflow_spec(path: Path) -> WorkflowSpec:
    """Load a workflow spec from a YAML or JSON file and validate it.

    :raises FileNotFoundError: If the file does not exist.
    :raises WorkflowSpecError: If the file does not parse or fails validation.
    """
    if not path.exists():
        raise FileNotFoundError(f"workflow spec not found: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WorkflowSpecError(f"invalid JSON in {path}: {exc}") from exc
    else:
        from ruamel.yaml import YAML

        try:
            data = YAML(typ="safe").load(text)
        except Exception as exc:
            raise WorkflowSpecError(f"invalid YAML in {path}: {exc}") from exc
    return parse_workflow_spec(data)


# ---------------------------------------------------------------------------
# Compilation to the Omnigent saved-workflow payload
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnsupportedField:
    """One declared spec field the platform saved-workflow format cannot represent.

    :param path: The spec field, e.g. ``steps[2].gate`` or ``policies``.
    :param reason: What the platform lacks.
    """

    path: str
    reason: str


@dataclass(frozen=True)
class WorkflowCompile:
    """The compiler output: the platform payload and the gap report.

    :param payload: The ``POST /v1/workflows`` body — ``name``,
        ``description`` and ``steps``, each step ``{"id", "name", "goal",
        "depends_on"}``.
    :param unsupported: Every declared field with no platform representation.
    """

    payload: dict[str, Any]
    unsupported: list[UnsupportedField]


def _collapse(text: str) -> str:
    """Collapse whitespace the way the platform normalizes one-line fields."""
    return " ".join(text.split())


def compile_workflow(spec: WorkflowSpec) -> WorkflowCompile:
    """Compile a valid spec to an Omnigent saved-workflow payload.

    Maps what the platform supports (name, description, the step graph) and
    reports every other declared field in ``unsupported`` rather than
    dropping it silently.

    :raises WorkflowSpecError: If the compiled plan would exceed the
        platform's 32 KiB raw limit.
    """
    steps = [
        {
            "id": step.id,
            "name": _collapse(step.name),
            "goal": step.goal.strip() if step.goal is not None else None,
            "depends_on": list(step.depends_on),
        }
        for step in spec.steps
    ]
    payload: dict[str, Any] = {
        "name": _collapse(spec.name),
        "description": spec.description.strip(),
        "steps": steps,
    }
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > PLAN_MAX_RAW_BYTES:
        raise WorkflowSpecError(
            f"compiled payload is {size} bytes, over the platform's {PLAN_MAX_RAW_BYTES}-byte "
            "plan limit; shorten step goals"
        )
    unsupported: list[UnsupportedField] = []
    if spec.identity is not None and spec.identity.mode != "session_owner":
        unsupported.append(UnsupportedField(
            "identity.mode",
            "the platform runs every step as the session owner; per-hop identity is not "
            "represented in a saved workflow",
        ))
    if spec.inputs is not None:
        unsupported.append(UnsupportedField(
            "inputs",
            "a saved workflow has no typed input declaration; a run starts from the "
            "workflow description and the step goals",
        ))
    if spec.outputs is not None:
        unsupported.append(UnsupportedField(
            "outputs",
            "a saved workflow has no typed output declaration; a run's result is the "
            "session's journal",
        ))
    for tool_name in spec.tools:
        unsupported.append(UnsupportedField(
            f"tools.{tool_name}",
            "a saved workflow declares no tools; the executing agent picks tools itself",
        ))
    for policy_name in spec.policies:
        unsupported.append(UnsupportedField(
            f"policies.{policy_name}",
            "the platform has no policy declarations on saved workflows",
        ))
    for index, step in enumerate(spec.steps):
        if step.tools:
            unsupported.append(UnsupportedField(
                f"steps[{index}].tools",
                "a platform step is a prose goal; it cannot declare the tools it may call",
            ))
        if step.gate is not None:
            unsupported.append(UnsupportedField(
                f"steps[{index}].gate",
                "a platform step has no structured approval gate; approval is the "
                "session's elicitation flow, not part of the plan",
            ))
        if step.output is not None:
            unsupported.append(UnsupportedField(
                f"steps[{index}].output",
                "a platform step has no typed output declaration",
            ))
        if step.agent is not None:
            unsupported.append(UnsupportedField(
                f"steps[{index}].agent",
                "a platform step has no agent binding; the named agent is resolved "
                "from the Agent Registry when the workflow runs",
            ))
    return WorkflowCompile(payload=payload, unsupported=unsupported)


# ---------------------------------------------------------------------------
# Read-back: the platform-supported view (round-trip target)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SavedWorkflowStep:
    """A platform step: ``{"id", "name", "goal", "depends_on"}`` and nothing else."""

    id: str
    name: str
    goal: str | None
    depends_on: list[str]


@dataclass(frozen=True)
class SavedWorkflow:
    """The platform-supported view of a spec or payload: what read-back preserves."""

    name: str
    description: str
    steps: list[SavedWorkflowStep]


def platform_view(spec: WorkflowSpec) -> SavedWorkflow:
    """The part of a spec the platform format carries; the round-trip expectation."""
    return SavedWorkflow(
        name=_collapse(spec.name),
        description=spec.description.strip(),
        steps=[
            SavedWorkflowStep(
                id=step.id,
                name=_collapse(step.name),
                goal=step.goal.strip() if step.goal is not None else None,
                depends_on=list(step.depends_on),
            )
            for step in spec.steps
        ],
    )


def _line(field: str, value: Any, max_chars: int | None = None) -> str:
    """The platform's one-line normalization: collapse whitespace, bound length."""
    if not isinstance(value, str):
        raise WorkflowSpecError(f"{field} must be a string")
    collapsed = " ".join(value.split())
    if not collapsed:
        raise WorkflowSpecError(f"{field} must not be empty")
    if max_chars is not None and len(collapsed) > max_chars:
        raise WorkflowSpecError(f"{field} must be at most {max_chars} characters")
    return collapsed


def _parse_step(raw: Any, index: int) -> SavedWorkflowStep:
    if not isinstance(raw, Mapping):
        raise WorkflowSpecError(f"steps[{index}] must be an object")
    unknown = sorted(set(raw) - _STEP_FIELDS)
    if unknown:
        raise WorkflowSpecError(f"steps[{index}] has unknown fields: {', '.join(unknown)}")
    step_id = raw.get("id")
    if not isinstance(step_id, str) or not _STEP_ID_RE.fullmatch(step_id.strip()):
        raise WorkflowSpecError(
            f"steps[{index}].id must be a short ID like 'propose': lowercase letters, digits, "
            "'-' and '_', starting with a letter or digit, at most 64 characters"
        )
    name = _line(f"steps[{index}].name", raw.get("name"))
    goal_value = raw.get("goal")
    goal: str | None = None
    if goal_value is not None:
        if not isinstance(goal_value, str) or not goal_value.strip():
            raise WorkflowSpecError(f"steps[{index}].goal must be non-empty text or null")
        goal = goal_value.strip()
    depends_value = raw.get("depends_on", [])
    if not isinstance(depends_value, list):
        raise WorkflowSpecError(f"steps[{index}].depends_on must be a list of step IDs")
    dependencies: list[str] = []
    for dependency in depends_value:
        if not isinstance(dependency, str) or not _STEP_ID_RE.fullmatch(dependency.strip()):
            raise WorkflowSpecError(f"steps[{index}].depends_on entries must be step IDs")
        dependencies.append(dependency.strip())
    if len(set(dependencies)) != len(dependencies):
        raise WorkflowSpecError(f"step {step_id!r} lists a dependency twice")
    return SavedWorkflowStep(id=step_id.strip(), name=name, goal=goal, depends_on=dependencies)


def _cyclic_steps(steps: list[StepSpec] | list[SavedWorkflowStep]) -> list[str]:
    """Return the step IDs caught in a dependency cycle (Kahn's), or []."""
    waiting = {step.id: len(step.depends_on) for step in steps}
    dependents: dict[str, list[str]] = {step.id: [] for step in steps}
    for step in steps:
        for dependency in step.depends_on:
            if dependency in dependents:
                dependents[dependency].append(step.id)
    ready = [step_id for step_id, count in waiting.items() if count == 0]
    done = 0
    while ready:
        step_id = ready.pop()
        done += 1
        for dependent in dependents[step_id]:
            waiting[dependent] -= 1
            if waiting[dependent] == 0:
                ready.append(dependent)
    if done == len(steps):
        return []
    return sorted(step_id for step_id, count in waiting.items() if count > 0)


def parse_saved_workflow(data: Any) -> SavedWorkflow:
    """Validate a saved-workflow payload the way the platform does, and normalize it.

    Accepts a create body (``name``, ``description``, ``steps``) or the
    server's workflow object (server fields are ignored). Rejects unknown
    step fields, malformed step IDs, duplicate IDs, dependencies outside the
    graph, cycles, more than 100 steps and plans over the 32 KiB raw limit —
    each error naming the field.

    :raises WorkflowSpecError: If the payload is not a valid saved workflow.
    """
    if not isinstance(data, Mapping):
        raise WorkflowSpecError(f"a saved workflow must be an object, got {type(data).__name__}")
    unknown = sorted(set(data) - _CREATE_FIELDS - _SERVER_FIELDS)
    if unknown:
        raise WorkflowSpecError(f"unknown fields: {', '.join(unknown)}")
    name = _line("name", data.get("name"), WORKFLOW_NAME_MAX_CHARS)
    description_value = data.get("description")
    if not isinstance(description_value, str):
        raise WorkflowSpecError("description must be a string")
    description = description_value.strip()
    if not description:
        raise WorkflowSpecError("description must not be empty")
    if len(description) > WORKFLOW_DESCRIPTION_MAX_CHARS:
        raise WorkflowSpecError(
            f"description must be at most {WORKFLOW_DESCRIPTION_MAX_CHARS} characters"
        )
    raw_steps = data.get("steps")
    if raw_steps is None:
        raw_steps = []
    if not isinstance(raw_steps, list):
        raise WorkflowSpecError("steps must be a list")
    if len(raw_steps) > MAX_STEPS:
        raise WorkflowSpecError(f"a saved workflow has at most {MAX_STEPS} steps")
    steps = [_parse_step(raw, index) for index, raw in enumerate(raw_steps)]
    ids = [step.id for step in steps]
    duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
    if duplicates:
        raise WorkflowSpecError(f"step IDs must be unique: {', '.join(duplicates)}")
    known = set(ids)
    for step in steps:
        missing = [dep for dep in step.depends_on if dep not in known]
        if missing:
            raise WorkflowSpecError(
                f"step {step.id!r} depends on steps not in the workflow: {', '.join(missing)}"
            )
    cycle = _cyclic_steps(steps)
    if cycle:
        raise WorkflowSpecError(f"the workflow's dependencies form a cycle among: {', '.join(cycle)}")
    content = {"name": name, "description": description, "steps": [
        {"id": s.id, "name": s.name, "goal": s.goal, "depends_on": s.depends_on} for s in steps
    ]}
    size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > PLAN_MAX_RAW_BYTES:
        raise WorkflowSpecError(
            f"the workflow is {size} bytes, over the {PLAN_MAX_RAW_BYTES}-byte limit"
        )
    return SavedWorkflow(name=name, description=description, steps=steps)


# ---------------------------------------------------------------------------
# JSON Schema artifact
# ---------------------------------------------------------------------------


def workflow_spec_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) for the v1 spec, generated from the models.

    The checked-in artifact at :data:`WORKFLOW_SPEC_SCHEMA_PATH` is exactly
    this dict serialized; a test keeps them in sync.
    """
    schema = WorkflowSpec.model_json_schema()
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://github.com/stuagano/apx-agent/blob/main/python/src/apx_agent/schemas/workflow_spec_v1.schema.json",
        "title": "apx-agent declarative workflow spec, v1",
        **schema,
    }
