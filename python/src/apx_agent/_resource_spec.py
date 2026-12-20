"""Shared static ``ResourceSpec`` identifier reader for the preview providers."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any


def _resource_spec_identifiers(agent_py: Path, kind: str) -> list[str]:
    """Statically read ``ResourceSpec(kind, "<identifier>")`` literals from agent.py.

    Never imports: preview runs before the deploy path loads the agent, and a
    static read cannot run another project's import-time code (same contract
    as ``_inspection.static_agent_setting``), so ``--dry-run`` stays
    side-effect free. A missing, unreadable or unparseable ``agent.py`` yields
    ``[]``. Positional and keyword ``kind``/``identifier`` constants are both
    read (keywords win); only string identifiers of ``kind`` are kept,
    deduplicated in first-seen order. Specs attached dynamically (DataAgent
    grounding) are not visible — declare those in ``[tool.apx.preview]``.
    """
    if not agent_py.is_file():
        return []
    try:
        tree = ast.parse(agent_py.read_text())
    except (OSError, SyntaxError, ValueError):
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name != "ResourceSpec":
            continue
        args: dict[str, Any] = {}
        for position, key in enumerate(("kind", "identifier")):
            if position >= len(node.args):
                continue
            arg = node.args[position]
            if isinstance(arg, ast.Constant):
                args[key] = arg.value
        for keyword in node.keywords:
            value = keyword.value
            if keyword.arg in ("kind", "identifier") and isinstance(value, ast.Constant):
                args[keyword.arg] = value.value
        if args.get("kind") == kind and isinstance(args.get("identifier"), str):
            found.append(args["identifier"])
    return list(dict.fromkeys(found))
