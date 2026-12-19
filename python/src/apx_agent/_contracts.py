"""Declared input/output contracts between composed agents (#1451).

An agent used in a ``SequentialAgent`` or ``HandoffAgent`` may declare what it
accepts (``input_schema``/``input_key``) and what it produces
(``output_schema``/``output_key``). The composite checks at construction that
each step's output contract satisfies the next step's input contract; the
compiled runtime validates outputs before they are passed on.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

# Keyed-state slot carrying the visited handoff path: one record per member
# run, ``{"agent": name}`` plus ``"output"`` when the member declared an
# output contract. Reset by the start member on every invocation.
HANDOFF_PATH_KEY = "_apx_handoff_path"


def _accepts(produced: Any, consumed: Any) -> bool:
    """True when every value of annotation ``produced`` satisfies ``consumed``."""
    if consumed is Any or produced == consumed:
        return True
    if get_origin(consumed) is Union:
        return any(_accepts(produced, arg) for arg in get_args(consumed))
    if get_origin(produced) is Union:
        return all(_accepts(arg, consumed) for arg in get_args(produced))
    return isinstance(produced, type) and isinstance(consumed, type) and issubclass(produced, consumed)


def check_contract_edge(
    producer_name: str,
    producer: Any,
    consumer_name: str,
    consumer: Any,
    *,
    check_keys: bool,
) -> None:
    """Raise when ``producer``'s output contract does not satisfy ``consumer``'s
    input contract. Untyped ends declare nothing and skip the check.

    ``check_keys`` (sequential steps): typed data flows step to step only
    through the keyed slot, so the check applies when the producer publishes
    the slot the consumer reads. With different slots the consumer's typed
    input arrives from the caller's data part or an earlier step — there is
    no direct contract to check. Handoff members exchange validated outputs
    directly (``check_keys=False``), so every declared edge is checked.
    """
    out_schema = getattr(producer, "_output_schema", None)
    in_schema = getattr(consumer, "_input_schema", None)
    if out_schema is None or in_schema is None:
        return
    if check_keys and getattr(producer, "_output_key", None) != getattr(consumer, "_input_key", None):
        return
    problems: list[str] = []
    fields = out_schema.model_fields
    for field_name, field in in_schema.model_fields.items():
        if not field.is_required():
            continue
        got = fields.get(field_name)
        if got is None:
            problems.append(f"missing required field {field_name!r}")
        elif not _accepts(got.annotation, field.annotation):
            problems.append(f"field {field_name!r}: {got.annotation} does not satisfy {field.annotation}")
    if problems:
        raise ValueError(
            f"Contract mismatch: {producer_name!r} output does not satisfy {consumer_name!r} input: "
            + "; ".join(problems)
        )


def resolve_contract_switches(agents: list[Any]) -> list[Any]:
    """Resolve ``{ContractType: agent}`` steps against the previous step's
    declared output contract, so routing can select the next agent by output
    contract type instead of agent name. Resolution is static: the producer
    validates its output against the declared schema before handing on, so the
    type chosen here is the type seen at runtime."""
    resolved: list[Any] = []
    for index, step in enumerate(agents):
        if not isinstance(step, dict):
            resolved.append(step)
            continue
        produced = getattr(resolved[-1], "_output_schema", None) if resolved else None
        if produced is None:
            raise ValueError(f"contract-type switch at step {index} requires a previous step with output_schema")
        match = next((klass for klass in produced.__mro__ if klass in step), None)
        if match is None:
            declared = ", ".join(sorted(key.__name__ for key in step))
            raise ValueError(
                f"no route for output contract {produced.__name__!r} at step {index}; declared: {declared}"
            )
        resolved.append(step[match])
    return resolved


def resolve_contract_refs(steps: list[Any]) -> None:
    """Replace ``agent:<id>`` / ``tool:<id>`` contract refs with the referenced
    contract, in place, before the edge checks run (#1466).

    ``agent:<id>`` names a sibling step's published output contract;
    ``tool:<id>`` names a Python tool declared on a sibling step, whose
    published contract is its input model. Refs resolve against the sibling
    steps of the declaring composite only. Unknown and circular refs raise
    ``ValueError`` naming the ref.
    """
    agents: dict[str, Any] = {}
    tools: dict[str, type[BaseModel]] = {}
    for step in steps:
        name = getattr(step, "_name", None)
        if isinstance(name, str):
            agents.setdefault(name, step)
        for fn, _plain, _deps, input_model in getattr(step, "_analyzed", []) or []:
            if isinstance(input_model, type) and issubclass(input_model, BaseModel):
                tools.setdefault(fn.__name__, input_model)

    def resolve(ref: str, visiting: frozenset[str]) -> type[BaseModel]:
        if ref in visiting:
            raise ValueError(f"circular contract ref {ref!r}")
        kind, sep, ident = ref.partition(":")
        target: Any = None
        if sep and ident:
            if kind == "agent":
                step = agents.get(ident)
                if step is not None:
                    target = getattr(step, "_output_schema", None)
                    if target is None:
                        target = getattr(step, "_output_schema_ref", None)
            elif kind == "tool":
                target = tools.get(ident)
        if isinstance(target, str):
            return resolve(target, visiting | {ref})
        if not (isinstance(target, type) and issubclass(target, BaseModel)):
            raise ValueError(
                f"unknown contract ref {ref!r}: no sibling agent publishes an output "
                f"contract and no sibling tool declares an input model named {ident!r}"
            )
        return target

    for step in steps:
        for slot in ("_output_schema", "_input_schema"):
            ref = getattr(step, f"{slot}_ref", None)
            if isinstance(ref, str):
                setattr(step, slot, resolve(ref, frozenset()))
                setattr(step, f"{slot}_ref", None)


def nested_upstream_outputs(output: Any, upstream: Mapping[str, Any]) -> list[str]:
    """Keyed slots whose earlier output ``output`` nests a copy of (#1466).

    A step's output carries only its own findings — the framework forwards
    earlier outputs — so a nested copy duplicates data that can drift from it.
    """
    def copies(node: Any, target: dict[str, Any], depth: int) -> bool:
        if depth > 8:
            return False
        if isinstance(node, dict):
            return node == target or any(copies(child, target, depth + 1) for child in node.values())
        if isinstance(node, list):
            return any(copies(child, target, depth + 1) for child in node)
        return False

    return sorted(
        key for key, value in upstream.items()
        if isinstance(value, dict) and copies(output, value, 0)
    )
