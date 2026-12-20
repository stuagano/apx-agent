"""Declarative composition registry (#1465).

A composition registry is a reviewable JSON or YAML declaration that names
agents and composes them by id, so a multi-agent app is data: adding an agent
is a registry entry plus a prompt, with no Python agent classes. Each entry
is one of:

- an agent leaf: ``prompt`` (inline text or ``prompt_file``), optional
  ``tools`` (ids resolved from the registry's ``tools`` map or the caller's
  mapping), optional ``input``/``output`` contracts declared as inline
  JSON Schema (with the matching ``input_key``/``output_key`` state slots),
  and optional ``subscriptions`` — declarative event subscriptions the
  event dispatcher honours (#1541);
- a sequence: ``{"sequence": [ids]}`` — a ``SequentialAgent`` over the ids. A
  step may be an object ``{"id": ..., "input"/"input_key"/"output"/
  "output_key": ...}`` when that one use needs different contracts; the leaf
  is rebuilt with them for that step only;
- a handoff: ``{"handoff": {"start": id, "members": [ids]}}`` — a
  ``HandoffAgent`` whose members are agent entries, optionally declaring
  ``max_handoffs``, ``model``, ``description``, ``transfer_ends_turn`` and
  the per-member ``handoffs`` allowlist.

Composition entries may live in a separate top-level ``compositions`` map,
whose ids may repeat an agent entry's id (a sequence named like one of its
steps); references resolve to the ``agents`` entry first, and a shared-id
composition is built under ``<id>#composition``.

``parse_composition_registry`` validates a decoded registry (unknown fields,
unknown ids, duplicate members, cycles, a handoff start outside its members —
every error names the entry and the field), ``load_composition_registry``
reads one from a JSON or YAML file (rejecting duplicate ids), and
``build_from_registry`` turns a valid registry into ``LlmAgent`` /
``SequentialAgent`` / ``HandoffAgent`` instances by calling the existing
constructors, so declared contracts reach ``input_schema``/``output_schema``
and the construction-time contract checks (#1451) apply unchanged. Its
``agents`` argument supplies prebuilt ``LlmAgent`` leaves by id, replacing
the declared leaf wherever that id is referenced.

Tool declarations share the workflow spec's vocabulary
(:class:`~apx_agent._workflow_spec.ToolSpec`): ``python`` (an importable
``module:function`` entrypoint), ``uc_function``, ``genie_space`` and
``mcp_service`` (wrapped through Unity Gateway, honouring its ``tools``
allowlist). A caller-supplied mapping of tool id to callable takes precedence,
so local ``@tool`` functions need no declaration.

The checked-in JSON Schema artifact at :data:`COMPOSITION_REGISTRY_SCHEMA_PATH`
is generated from the models here; a test keeps them in sync.

See ``docs/agents/composition.md`` and ``python/examples/composition-registry/``.
"""
from __future__ import annotations

import importlib
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    create_model,
    field_validator,
    model_validator,
)

from ._agents import BaseAgent, HandoffAgent, LlmAgent, SequentialAgent
from ._workflow_spec import STEP_ID_PATTERN, JsonSchemaNode, ToolSpec, _error_line

REGISTRY_VERSION = 1
COMPOSITION_REGISTRY_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "composition_registry_v1.schema.json"
)


class CompositionRegistryError(ValueError):
    """A composition registry fails validation or cannot be built.

    The message names the entry and the field, e.g.
    ``agents.pipeline.sequence: unknown id(s): draf`` or
    ``agents.team.handoff: start: 'triage' is not a member``.
    """


# ---------------------------------------------------------------------------
# Registry models (pydantic — the JSON Schema artifact is generated from these)
# ---------------------------------------------------------------------------


class HandoffSpec(BaseModel):
    """A handoff composition: members that may transfer control to each other,
    and the member every conversation starts with.

    The optional fields pass straight to ``HandoffAgent``: ``max_handoffs``,
    ``transfer_ends_turn``, the per-member ``handoffs`` allowlist (#1452),
    and the ``model`` / ``description`` settings.
    """

    model_config = ConfigDict(extra="forbid")

    start: str = Field(min_length=1)
    members: list[str] = Field(min_length=1)
    max_handoffs: int | None = Field(default=None, ge=1)
    transfer_ends_turn: bool | None = None
    handoffs: dict[str, list[str]] | None = None
    model: str | None = Field(default=None, min_length=1)
    description: str | None = None

    @model_validator(mode="after")
    def _start_is_a_member(self) -> "HandoffSpec":
        if self.start not in self.members:
            raise ValueError(f"start: {self.start!r} is not a member; members: {', '.join(self.members)}")
        if len(set(self.members)) != len(self.members):
            raise ValueError("members: lists a member twice")
        return self

    @model_validator(mode="after")
    def _handoffs_reference_members(self) -> "HandoffSpec":
        """The allowlist names members only, mirroring the errors
        ``HandoffAgent`` raises at construction."""
        if self.handoffs is None:
            return self
        problems: list[str] = []
        for source, targets in self.handoffs.items():
            if source not in self.members:
                problems.append(f"handoffs.{source}: is not a member; members: {', '.join(self.members)}")
            for target in targets:
                if target == source:
                    problems.append(f"handoffs.{source}: cannot include the member itself")
                elif target not in self.members:
                    problems.append(f"handoffs.{source}: target {target!r} is not a member")
        if problems:
            raise ValueError("; ".join(problems))
        return self


class SequenceStep(BaseModel):
    """One sequence step: an entry id, optionally with per-use contract
    overrides.

    Declared as the id string, or as ``{"id": ..., "input"/"input_key"/
    "output"/"output_key": ...}`` when this one use needs different contracts
    than the leaf declaration (e.g. a typed ``output`` for the sequence step
    while the same leaf stays untyped as a handoff member). The leaf is
    rebuilt with the overrides for that step; every other reference keeps the
    shared instance.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    input: JsonSchemaNode | None = None
    input_key: str | None = None
    output: JsonSchemaNode | None = None
    output_key: str | None = None

    @model_validator(mode="after")
    def _contract_pairs(self) -> "SequenceStep":
        if (self.input is None) != (self.input_key is None):
            raise ValueError("'input' and 'input_key' must be declared together")
        for field, schema in (("input", self.input), ("output", self.output)):
            if schema is not None and schema.type != "object":
                raise ValueError(
                    f"{field}.type: must be 'object' (a contract has named fields), got {schema.type!r}"
                )
        return self


class SubscriptionCondition(BaseModel):
    """One declarative payload condition: a payload ``field`` and exactly one
    comparator.

    ``field`` names a payload field; a dotted path (``a.b.c``) resolves
    through nested payload objects, and a missing segment never matches.

    Comparators — exactly one per condition (an alias pair counts once):
    ``equals``/``eq`` matches the value (booleans only ever equal booleans),
    ``ne`` is its negation, ``greater_than``/``gt``, ``gte``, ``lt`` and
    ``lte`` match a number, ``in`` matches any listed value, ``exists``
    matches the field's presence (``exists: false`` its absence), and
    ``is_true``/``truthy`` matches the boolean exactly. Declaring none or
    more than one comparator is an error naming the field; a missing payload
    field simply never matches (except ``exists``, which is about presence).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    field: str = Field(min_length=1)
    equals: StrictBool | StrictInt | StrictFloat | StrictStr | None = None
    eq: StrictBool | StrictInt | StrictFloat | StrictStr | None = None
    ne: StrictBool | StrictInt | StrictFloat | StrictStr | None = None
    greater_than: StrictInt | StrictFloat | None = None
    gt: StrictInt | StrictFloat | None = None
    gte: StrictInt | StrictFloat | None = None
    lt: StrictInt | StrictFloat | None = None
    lte: StrictInt | StrictFloat | None = None
    in_: list[StrictBool | StrictInt | StrictFloat | StrictStr] | None = Field(default=None, alias="in")
    exists: StrictBool | None = None
    is_true: StrictBool | None = None
    truthy: StrictBool | None = None

    @model_validator(mode="after")
    def _one_comparator(self) -> "SubscriptionCondition":
        declared = [
            name
            for name in ("equals", "eq", "ne", "greater_than", "gt", "gte", "lt", "lte", "in_", "exists", "is_true", "truthy")
            if name in self.model_fields_set
        ]
        if not declared:
            raise ValueError(
                "declare one of 'equals', 'is_true', 'greater_than', 'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'in', 'exists', 'truthy'"
            )
        if len(declared) > 1:
            raise ValueError(
                "declare only one of 'equals', 'is_true', 'greater_than', 'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'in', 'exists', 'truthy'"
                f"; got {', '.join(declared)}"
            )
        return self


class SubscriptionSpec(BaseModel):
    """One event subscription: which events a leaf agent subscribes to, and
    the declarative payload conditions that narrow the match (#1541).

    ``event_type`` matches the event's ``type`` and ``source_agent`` its
    ``agent``; an omitted field matches any value, so at least one must be
    declared. All listed ``conditions`` must hold; a missing payload field
    never matches. ``skipped_event_type`` optionally renames the
    ``subscription.skipped`` event this subscription's skips emit (e.g.
    ``<subscriber>.skipped``). The registry holds data only — no expressions,
    imports or code.
    """

    model_config = ConfigDict(extra="forbid")

    event_type: str | None = Field(default=None, min_length=1)
    source_agent: str | None = Field(default=None, min_length=1)
    conditions: list[SubscriptionCondition] = Field(default_factory=list)
    skipped_event_type: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _names_a_match(self) -> "SubscriptionSpec":
        if self.event_type is None and self.source_agent is None:
            raise ValueError("declare 'event_type' and/or 'source_agent'")
        return self


class DeclaredSubscription(SubscriptionSpec):
    """A top-level subscription: a :class:`SubscriptionSpec` plus the
    ``subscriber`` — an ``agents`` entry id — it dispatches to, declared in
    the registry's top-level ``subscriptions`` list instead of on the leaf."""

    subscriber: str = Field(min_length=1)


class RegistryEntry(BaseModel):
    """One registry entry: an agent leaf, a sequence, or a handoff.

    A leaf declares ``prompt`` or ``prompt_file`` (never both) plus optional
    ``description``, ``tools``, ``input``/``input_key``,
    ``output``/``output_key`` and ``subscriptions``. A composition declares
    exactly one of ``sequence`` or ``handoff`` and no leaf fields; a sequence
    step is an entry id, or an object carrying that step's contract overrides.
    """

    model_config = ConfigDict(extra="forbid")

    # agent leaf
    prompt: str | None = Field(default=None, min_length=1)
    prompt_file: str | None = Field(default=None, min_length=1)
    description: str | None = None
    tools: list[str] = Field(default_factory=list)
    input: JsonSchemaNode | None = None
    input_key: str | None = None
    output: JsonSchemaNode | None = None
    output_key: str | None = None
    subscriptions: list[SubscriptionSpec] | None = None
    # compositions
    sequence: list["str | SequenceStep"] | None = Field(default=None, min_length=1)
    handoff: HandoffSpec | None = None

    @model_validator(mode="after")
    def _exactly_one_shape(self) -> "RegistryEntry":
        if self.sequence is not None and self.handoff is not None:
            raise ValueError("declare only one of 'sequence' or 'handoff'")
        if self.sequence is not None or self.handoff is not None:
            leaf_fields = [
                name
                for name, value in (
                    ("prompt", self.prompt),
                    ("prompt_file", self.prompt_file),
                    ("description", self.description),
                    ("input", self.input),
                    ("input_key", self.input_key),
                    ("output", self.output),
                    ("output_key", self.output_key),
                    ("subscriptions", self.subscriptions),
                )
                if value is not None
            ]
            if self.tools:
                leaf_fields.append("tools")
            if leaf_fields:
                raise ValueError(
                    "a composition entry takes only 'sequence' or 'handoff'; "
                    f"remove: {', '.join(leaf_fields)}"
                )
            if self.sequence is not None:
                step_ids = [step.id if isinstance(step, SequenceStep) else step for step in self.sequence]
                if len(set(step_ids)) != len(step_ids):
                    raise ValueError("sequence: lists a member twice")
            return self
        if self.prompt is not None and self.prompt_file is not None:
            raise ValueError("declare only one of 'prompt' or 'prompt_file'")
        if self.prompt is None and self.prompt_file is None:
            raise ValueError("an agent entry needs 'prompt' or 'prompt_file'")
        if (self.input is None) != (self.input_key is None):
            raise ValueError("'input' and 'input_key' must be declared together")
        for field, schema in (("input", self.input), ("output", self.output)):
            if schema is not None and schema.type != "object":
                raise ValueError(
                    f"{field}.type: must be 'object' (a contract has named fields), got {schema.type!r}"
                )
        return self

    def _is_leaf(self) -> bool:
        return self.sequence is None and self.handoff is None


class CompositionRegistry(BaseModel):
    """A declarative composition registry (v1).

    ``agents`` declares the entries. ``compositions`` optionally declares
    compositions whose ids may repeat an agent entry's id — a sequence named
    like one of its steps. References resolve to the ``agents`` entry first,
    and a shared-id composition builds under ``<id>#composition``.
    ``subscriptions`` optionally declares event subscriptions at the top
    level, each naming its subscriber — an alternative to per-leaf
    ``subscriptions``.
    """

    model_config = ConfigDict(extra="forbid")

    version: int
    tools: dict[str, ToolSpec] = Field(default_factory=dict)
    agents: dict[str, RegistryEntry] = Field(min_length=1)
    compositions: dict[str, RegistryEntry] = Field(default_factory=dict)
    subscriptions: list[DeclaredSubscription] | None = None

    @field_validator("version")
    @classmethod
    def _known_version(cls, value: int) -> int:
        if value != REGISTRY_VERSION:
            raise ValueError(f"version must be {REGISTRY_VERSION}, got {value}")
        return value

    def _declares(self, ref_id: str) -> bool:
        return ref_id in self.agents or ref_id in self.compositions

    def _resolves_to_composition(self, ref_id: str) -> bool:
        """Whether a reference to ``ref_id`` resolves to a composition (the
        ``agents`` entry wins when both maps declare the id)."""
        if ref_id in self.agents:
            return not self.agents[ref_id]._is_leaf()
        return ref_id in self.compositions

    @model_validator(mode="after")
    def _cross_field(self) -> "CompositionRegistry":
        errors: list[str] = []
        for namespace, entries in (("agents", self.agents), ("compositions", self.compositions)):
            for entry_id in entries:
                if re.fullmatch(STEP_ID_PATTERN, entry_id) is None:
                    errors.append(f"{namespace}.{entry_id}: id must match {STEP_ID_PATTERN}")
        for composition_id, entry in self.compositions.items():
            if entry._is_leaf():
                errors.append(
                    f"compositions.{composition_id}: entries must declare 'sequence' or 'handoff'; "
                    "agent entries belong in 'agents'"
                )
            elif composition_id in self.agents and not self.agents[composition_id]._is_leaf():
                errors.append(f"compositions.{composition_id}: id already declares a composition in 'agents'")
        for declared in self.subscriptions or ():
            if self._resolves_to_composition(declared.subscriber):
                errors.append(
                    f"subscriptions.{declared.subscriber}: subscriber must be an agent entry, not a composition"
                )
            elif declared.subscriber not in self.agents:
                errors.append(
                    f"subscriptions.{declared.subscriber}: unknown id (must name an 'agents' entry)"
                )
        for prefix, entry in (
            *((f"agents.{entry_id}", entry) for entry_id, entry in self.agents.items()),
            *((f"compositions.{entry_id}", entry) for entry_id, entry in self.compositions.items()),
        ):
            if entry.sequence is not None:
                step_ids = [step.id if isinstance(step, SequenceStep) else step for step in entry.sequence]
                missing = [ref for ref in step_ids if not self._declares(ref)]
                if missing:
                    errors.append(f"{prefix}.sequence: unknown id(s): {', '.join(missing)}")
                for step in entry.sequence:
                    if isinstance(step, SequenceStep) and self._resolves_to_composition(step.id):
                        errors.append(
                            f"{prefix}.sequence: per-use overrides apply only to agent entries; "
                            f"step {step.id!r} is a composition"
                        )
            if entry.handoff is not None:
                missing = [ref for ref in entry.handoff.members if not self._declares(ref)]
                if missing:
                    errors.append(f"{prefix}.handoff.members: unknown id(s): {', '.join(missing)}")
                compositions = [ref for ref in entry.handoff.members if self._resolves_to_composition(ref)]
                if compositions:
                    errors.append(
                        f"{prefix}.handoff.members: handoff members must be agent entries, "
                        f"not compositions: {', '.join(compositions)}"
                    )
        cycle = _composition_cycle(self.agents, self.compositions)
        if cycle:
            errors.append(f"agents: compositions form a cycle: {' -> '.join(cycle)}")
        if errors:
            raise ValueError("\n".join(errors))
        return self


def _composition_cycle(
    agents: dict[str, RegistryEntry], compositions: dict[str, RegistryEntry]
) -> list[str]:
    """One cycle among composition entries, e.g. ``[a, b, a]``; empty when acyclic.

    A reference resolves to the ``agents`` entry first, so a leaf ends the
    walk and only a composition continues it. Composition ids are unique
    across both maps, so the walk is keyed by id.
    """
    visiting: list[str] = []
    active: set[str] = set()
    done: set[str] = set()

    def composition_at(ref_id: str) -> RegistryEntry | None:
        if ref_id in agents:
            entry = agents[ref_id]
            return None if entry._is_leaf() else entry
        return compositions.get(ref_id)

    def refs(entry: RegistryEntry) -> list[str]:
        if entry.sequence is not None:
            return [step.id if isinstance(step, SequenceStep) else step for step in entry.sequence]
        if entry.handoff is not None:
            return list(entry.handoff.members)
        return []

    def visit(entry_id: str, entry: RegistryEntry) -> list[str]:
        if entry_id in done:
            return []
        if entry_id in active:
            return visiting[visiting.index(entry_id):] + [entry_id]
        active.add(entry_id)
        visiting.append(entry_id)
        for ref in refs(entry):
            target = composition_at(ref)
            if target is not None:
                cycle = visit(ref, target)
                if cycle:
                    return cycle
        active.discard(entry_id)
        visiting.pop()
        done.add(entry_id)
        return []

    for entry_id, entry in {**agents, **compositions}.items():
        if entry.sequence is not None or entry.handoff is not None:
            cycle = visit(entry_id, entry)
            if cycle:
                return cycle
    return []


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------


def parse_composition_registry(data: Any) -> CompositionRegistry:
    """Validate a decoded registry mapping and return the registry.

    :raises CompositionRegistryError: If any field is invalid — unknown
        fields, unknown ids, cycles, a handoff start outside its members —
        with every error naming the entry and the field.
    """
    if not isinstance(data, Mapping):
        raise CompositionRegistryError(
            f"registry must be a mapping at the top level, got {type(data).__name__}"
        )
    try:
        return CompositionRegistry.model_validate(data)
    except ValidationError as exc:
        lines = [_error_line(error) for error in exc.errors()]
        raise CompositionRegistryError("invalid composition registry:\n" + "\n".join(lines)) from exc


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CompositionRegistryError(f"duplicate key {key!r}: ids must be unique")
        result[key] = value
    return result


def load_composition_registry(path: Path) -> CompositionRegistry:
    """Load a composition registry from a JSON or YAML file and validate it.

    :raises FileNotFoundError: If the file does not exist.
    :raises CompositionRegistryError: If the file does not parse, repeats a
        key, or fails validation.
    """
    if not path.exists():
        raise FileNotFoundError(f"composition registry not found: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        try:
            data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
        except json.JSONDecodeError as exc:
            raise CompositionRegistryError(f"invalid JSON in {path}: {exc}") from exc
    else:
        from ruamel.yaml import YAML

        try:
            data = YAML(typ="safe").load(text)
        except Exception as exc:
            raise CompositionRegistryError(f"invalid YAML in {path}: {exc}") from exc
    return parse_composition_registry(data)


# ---------------------------------------------------------------------------
# Contract schemas → Pydantic models
# ---------------------------------------------------------------------------

_SCALAR_TYPES: dict[str, type[Any]] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "null": type(None),
}

# Cache keyed by the canonical schema text: two entries declaring the same
# contract share one model class, so the structural contract checks treat
# them as the same type.
_CONTRACT_MODELS: dict[str, type[BaseModel]] = {}


def contract_model(node: JsonSchemaNode, *, name_hint: str = "contract") -> type[BaseModel]:
    """Build a Pydantic model from a declared JSON-Schema object node.

    Properties listed in ``required`` are required; the rest default to
    ``None``. The model forbids extra fields, matching the runtime contract
    validation. ``enum`` fields become ``Literal`` types, nested objects
    nested models, and free-form objects (``{"type": "object"}`` without
    ``properties``) become ``dict[str, Any]`` fields.
    """
    canonical = json.dumps(node.model_dump(mode="json", exclude_none=True), sort_keys=True)
    model = _CONTRACT_MODELS.get(canonical)
    if model is not None:
        return model
    model = _build_contract_model(node, name_hint)
    _CONTRACT_MODELS[canonical] = model
    return model


def _model_name(hint: str) -> str:
    name = re.sub(r"[^0-9a-zA-Z_]", "_", hint)
    return f"Contract_{name}" if name[0].isdigit() else name


def _build_contract_model(node: JsonSchemaNode, name_hint: str) -> type[BaseModel]:
    fields: dict[str, tuple[Any, Any]] = {}
    required = set(node.required) if node.required is not None else set()
    properties = node.properties if node.properties is not None else {}
    for field_name, field_node in properties.items():
        annotation = _annotation_for(field_node, f"{name_hint}_{field_name}")
        if field_name in required:
            fields[field_name] = (annotation, Field(description=field_node.description))
        else:
            fields[field_name] = (annotation | None, Field(default=None, description=field_node.description))
    field_definitions: Any = fields  # create_model takes (type, FieldInfo) pairs as kwargs
    return create_model(
        _model_name(name_hint),
        __config__=ConfigDict(extra="forbid"),
        **field_definitions,
    )


def _annotation_for(node: JsonSchemaNode, name_hint: str) -> Any:
    if node.enum is not None:
        return Literal[tuple(node.enum)]  # type: ignore[valid-type]
    if node.type == "array":
        if node.items is not None:
            return list[_annotation_for(node.items, f"{name_hint}_item")]
        return list[Any]
    if node.type == "object":
        if node.properties is not None:
            return contract_model(node, name_hint=name_hint)
        return dict[str, Any]
    return _SCALAR_TYPES[node.type]


# ---------------------------------------------------------------------------
# Building agents
# ---------------------------------------------------------------------------


def build_from_registry(
    registry: "CompositionRegistry | Mapping[str, Any] | str | Path",
    *,
    tools: "Mapping[str, Callable[..., Any]] | None" = None,
    agents: "Mapping[str, LlmAgent] | None" = None,
    base_dir: Path | None = None,
) -> dict[str, BaseAgent]:
    """Build every registry entry into an agent, keyed by entry id.

    ``registry`` is a parsed :class:`CompositionRegistry`, a decoded mapping,
    or a path to a JSON/YAML registry file. With a path, relative
    ``prompt_file`` values resolve against the file's directory; with the
    other forms they resolve against ``base_dir``.

    ``tools`` maps tool ids to callables and takes precedence over the
    registry's declared ``tools`` map, so local ``@tool`` functions need no
    declaration. Declared kinds build offline: ``python`` imports its
    ``module:function`` entrypoint, ``uc_function`` and ``genie_space`` wrap
    the governed resource (the workspace client is injected per call), and
    ``mcp_service`` wraps the service through Unity Gateway — honouring the
    declared ``tools`` allowlist, and discovering the service's tools with one
    live call when the allowlist is omitted.

    ``agents`` maps an agent entry's id to a prebuilt :class:`LlmAgent` — one
    with its own tools, callbacks or ``model`` that a declaration cannot
    express. The supplied instance replaces the declared leaf for that id,
    everywhere it is referenced (handoff member, sequence step), so its entry
    may declare only ``prompt``/``prompt_file``; an unknown id, a composition
    id, a non-``LlmAgent`` instance, or an entry that also declares tools or
    contracts fails with an error naming the id.

    A composition entry may share its id with an agent entry (declared in the
    top-level ``compositions`` map): the agent keeps the plain id and the
    composition builds under ``<id>#composition``. A sequence step object
    (``{"id": ..., "output": ...}``) builds a separate leaf instance for that
    step with the declared contract overrides.

    Compositions may reference other compositions within the nesting the
    Python classes support (a ``HandoffAgent`` can be a sequence step; handoff
    members are agent entries). Construction-time contract checks apply to
    built compositions unchanged.
    """
    if isinstance(registry, (str, Path)):
        path = Path(registry)
        spec = load_composition_registry(path)
        if base_dir is None:
            base_dir = path.parent
    elif isinstance(registry, Mapping):
        spec = parse_composition_registry(registry)
    else:
        spec = registry
    supplied_agents = _validate_supplied_agents(spec, agents)
    cache: dict[str, BaseAgent] = {}
    for entry_id in spec.agents:
        _build_entry(entry_id, False, spec, supplied_agents, tools, base_dir, cache)
    for composition_id in spec.compositions:
        _build_entry(composition_id, True, spec, supplied_agents, tools, base_dir, cache)
    built: dict[str, BaseAgent] = {entry_id: cache[entry_id] for entry_id in spec.agents}
    for composition_id in spec.compositions:
        # The agent entry keeps the plain id; a composition sharing it is
        # reachable under the suffix.
        key = f"{composition_id}#composition" if composition_id in spec.agents else composition_id
        built[key] = cache[f"compositions.{composition_id}"]
    return built


def _validate_supplied_agents(
    spec: CompositionRegistry,
    supplied: "Mapping[str, LlmAgent] | None",
) -> dict[str, LlmAgent]:
    """Check caller-supplied leaves and return them keyed by id.

    A supplied agent replaces the declared leaf for its id, so the entry
    carries only ``prompt``/``prompt_file``; tools and contracts live on the
    supplied agent.
    """
    if not supplied:
        return {}
    checked: dict[str, LlmAgent] = {}
    for agent_id, agent in supplied.items():
        entry = spec.agents.get(agent_id)
        if entry is None or not entry._is_leaf():
            detail = (
                "names a composition id; only agent entries can be supplied"
                if agent_id in spec.compositions or entry is not None
                else "is not a declared agent id"
            )
            raise CompositionRegistryError(f"agents.{agent_id}: supplied agent {detail}")
        if not isinstance(agent, LlmAgent):
            raise CompositionRegistryError(
                f"agents.{agent_id}: supplied agent must be an LlmAgent, got {type(agent).__name__}"
            )
        declared = [
            name
            for name, value in (
                ("description", entry.description),
                ("input", entry.input),
                ("input_key", entry.input_key),
                ("output", entry.output),
                ("output_key", entry.output_key),
            )
            if value is not None
        ]
        if entry.tools:
            declared.append("tools")
        if declared:
            raise CompositionRegistryError(
                f"agents.{agent_id}: the supplied agent replaces the declared leaf; "
                f"remove: {', '.join(declared)}"
            )
        checked[agent_id] = agent
    return checked


def _build_entry(
    entry_id: str,
    from_compositions: bool,
    spec: CompositionRegistry,
    supplied_agents: dict[str, LlmAgent],
    supplied_tools: "Mapping[str, Callable[..., Any]] | None",
    base_dir: Path | None,
    cache: dict[str, BaseAgent],
) -> BaseAgent:
    cache_key = f"compositions.{entry_id}" if from_compositions else entry_id
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    entry = spec.compositions[entry_id] if from_compositions else spec.agents[entry_id]
    if entry.sequence is not None:
        agent: BaseAgent = SequentialAgent(
            agents=[
                _build_step(step, entry_id, spec, supplied_agents, supplied_tools, base_dir, cache)
                for step in entry.sequence
            ],
            name=entry_id,
        )
    elif entry.handoff is not None:
        members = {
            # Parse-time validation guarantees handoff members are leaf
            # entries, which always build LlmAgent.
            member_id: cast(
                LlmAgent,
                _build_step(member_id, entry_id, spec, supplied_agents, supplied_tools, base_dir, cache),
            )
            for member_id in entry.handoff.members
        }
        agent = _build_handoff(entry_id, entry, members)
    elif entry_id in supplied_agents:
        agent = supplied_agents[entry_id]
    else:
        agent = _build_leaf(entry_id, entry, spec, supplied_tools, base_dir)
    cache[cache_key] = agent
    return agent


def _build_step(
    step: "str | SequenceStep",
    owner_id: str,
    spec: CompositionRegistry,
    supplied_agents: dict[str, LlmAgent],
    supplied_tools: "Mapping[str, Callable[..., Any]] | None",
    base_dir: Path | None,
    cache: dict[str, BaseAgent],
) -> BaseAgent:
    """Build one sequence step or handoff member reference."""
    if isinstance(step, str):
        return _build_ref(step, spec, supplied_agents, supplied_tools, base_dir, cache)
    step_id = step.id
    if step.input is None and step.input_key is None and step.output is None and step.output_key is None:
        return _build_ref(step_id, spec, supplied_agents, supplied_tools, base_dir, cache)
    # Parse-time validation limits overrides to agent entries; a supplied
    # agent cannot be rebuilt with different contracts.
    if step_id in supplied_agents:
        raise CompositionRegistryError(
            f"agents.{owner_id}.sequence: step {step_id!r} declares per-use overrides, "
            "but it is a supplied agent"
        )
    overrides_key = f"{step_id}|{json.dumps(step.model_dump(mode='json', exclude_none=True), sort_keys=True)}"
    if overrides_key not in cache:
        cache[overrides_key] = _build_leaf(
            step_id, spec.agents[step_id], spec, supplied_tools, base_dir, overrides=step
        )
    return cache[overrides_key]


def _build_ref(
    ref_id: str,
    spec: CompositionRegistry,
    supplied_agents: dict[str, LlmAgent],
    supplied_tools: "Mapping[str, Callable[..., Any]] | None",
    base_dir: Path | None,
    cache: dict[str, BaseAgent],
) -> BaseAgent:
    """Build the entry a reference resolves to (the ``agents`` entry first)."""
    if ref_id in spec.agents:
        return _build_entry(ref_id, False, spec, supplied_agents, supplied_tools, base_dir, cache)
    return _build_entry(ref_id, True, spec, supplied_agents, supplied_tools, base_dir, cache)


def _build_handoff(entry_id: str, entry: RegistryEntry, members: dict[str, LlmAgent]) -> HandoffAgent:
    handoff = cast(HandoffSpec, entry.handoff)  # shape validation guarantees it is set here
    options: dict[str, Any] = {}
    for field in ("max_handoffs", "transfer_ends_turn", "handoffs", "model", "description"):
        value = getattr(handoff, field)
        if value is not None:
            options[field] = value
    return HandoffAgent(agents=members, start=handoff.start, **options)


def _build_leaf(
    entry_id: str,
    entry: RegistryEntry,
    spec: CompositionRegistry,
    supplied_tools: "Mapping[str, Callable[..., Any]] | None",
    base_dir: Path | None,
    overrides: SequenceStep | None = None,
) -> LlmAgent:
    prompt = _resolve_prompt(entry_id, entry, base_dir)
    agent_tools: list[Any] = []
    for tool_id in entry.tools:
        agent_tools.extend(_resolve_tool(entry_id, tool_id, spec, supplied_tools))
    input_node = entry.input if overrides is None or overrides.input is None else overrides.input
    input_key = entry.input_key if overrides is None or overrides.input_key is None else overrides.input_key
    output_node = entry.output if overrides is None or overrides.output is None else overrides.output
    output_key = entry.output_key if overrides is None or overrides.output_key is None else overrides.output_key
    return LlmAgent(
        name=entry_id,
        instructions=prompt,
        description=entry.description if entry.description is not None else "",
        tools=agent_tools,
        input_schema=contract_model(input_node, name_hint=f"{entry_id}_input") if input_node is not None else None,
        input_key=input_key,
        output_schema=contract_model(output_node, name_hint=f"{entry_id}_output") if output_node is not None else None,
        output_key=output_key,
    )


def _resolve_prompt(entry_id: str, entry: RegistryEntry, base_dir: Path | None) -> str:
    if entry.prompt is not None:
        return entry.prompt
    prompt_file = cast(str, entry.prompt_file)  # shape validation guarantees it is set here
    path = Path(prompt_file)
    if not path.is_absolute():
        if base_dir is None:
            raise CompositionRegistryError(
                f"agents.{entry_id}.prompt_file: relative path {prompt_file!r} needs base_dir "
                "(or pass the registry file path to build_from_registry)"
            )
        path = base_dir / path
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise CompositionRegistryError(f"agents.{entry_id}.prompt_file: not found: {path}") from None


def _resolve_tool(
    entry_id: str,
    tool_id: str,
    spec: CompositionRegistry,
    supplied: "Mapping[str, Callable[..., Any]] | None",
) -> list[Any]:
    if supplied is not None and tool_id in supplied:
        tool = supplied[tool_id]
        if not callable(tool):
            raise CompositionRegistryError(
                f"agents.{entry_id}.tools: supplied tool {tool_id!r} is not callable"
            )
        return [tool]
    declared = spec.tools.get(tool_id)
    if declared is None:
        raise CompositionRegistryError(
            f"agents.{entry_id}.tools: unknown tool id {tool_id!r} "
            "(declare it in the registry's tools map or pass it to build_from_registry)"
        )
    if declared.kind == "python":
        return [_import_entrypoint(entry_id, tool_id, declared)]
    if declared.kind == "uc_function":
        from .catalog import uc_function_tool  # noqa: PLC0415

        function_name = cast(str, declared.name)  # ToolSpec guarantees the locator for the kind
        return [uc_function_tool(function_name, name=tool_id, description=declared.description)]
    if declared.kind == "genie_space":
        from .genie import genie_tool  # noqa: PLC0415

        space_id = cast(str, declared.space_id)  # ToolSpec guarantees the locator for the kind
        return [genie_tool(space_id, name=tool_id, description=declared.description)]
    from ._unity_gateway_mcp import unity_gateway_mcp  # noqa: PLC0415

    service = cast(str, declared.name)  # ToolSpec guarantees the locator for the kind
    return list(unity_gateway_mcp(service, tools=declared.tools))


def _import_entrypoint(entry_id: str, tool_id: str, declared: ToolSpec) -> Any:
    entrypoint = cast(str, declared.entrypoint)  # ToolSpec guarantees the locator for the kind
    module_name, sep, func_name = entrypoint.partition(":")
    if not sep or not module_name or not func_name:
        raise CompositionRegistryError(
            f"agents.{entry_id}.tools: tool {tool_id!r} entrypoint {entrypoint!r} must be 'module:function'"
        )
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise CompositionRegistryError(
            f"agents.{entry_id}.tools: tool {tool_id!r}: cannot import {module_name!r}: {exc}"
        ) from exc
    tool = module.__dict__.get(func_name)
    if not callable(tool):
        raise CompositionRegistryError(
            f"agents.{entry_id}.tools: tool {tool_id!r}: {entrypoint!r} does not name a callable"
        )
    return tool


# ---------------------------------------------------------------------------
# JSON Schema artifact
# ---------------------------------------------------------------------------


def composition_registry_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) for the v1 registry, generated from the models.

    The checked-in artifact at :data:`COMPOSITION_REGISTRY_SCHEMA_PATH` is
    exactly this dict serialized; a test keeps them in sync. The artifact
    cannot express the one-of-three entry shape or the cross-entry checks
    (unknown ids, cycles, handoff membership) — ``parse_composition_registry``
    enforces those.
    """
    schema = CompositionRegistry.model_json_schema()
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://github.com/stuagano/apx-agent/blob/main/python/src/apx_agent/schemas/composition_registry_v1.schema.json",
        "title": "apx-agent declarative composition registry, v1",
        **schema,
    }
