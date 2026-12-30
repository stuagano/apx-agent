"""Shared cwd-aware ``MODULE:ATTR`` import for the loader call sites (#1788).

``cli._load_agent``, ``cli._load_store``, ``_wiring.resolve_agent`` and
``_eval_monitor.load_scorer`` each duplicated the same mechanics: parse
``module:attr``, put the cwd on ``sys.path`` so a user's local module imports
without packaging, ``importlib.import_module``, then ``getattr``. This module
owns the parse and the import; each caller maps the plain errors
(``ModuleSpecError``, ``ImportError``, ``AttributeError``) to its own
exception type and user-facing wording.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any, NamedTuple


class ModuleSpecError(ValueError):
    """Malformed ``module:variable`` spec.

    ``missing_colon`` separates a spec with no ``:`` from one with an empty
    side, for callers that word the two cases differently.
    """

    def __init__(self, message: str, *, missing_colon: bool = False) -> None:
        super().__init__(message)
        self.missing_colon = missing_colon


class ModuleAttr(NamedTuple):
    """The two halves of a parsed ``module:variable`` spec."""

    module_path: str
    variable: str


def parse_module_spec(spec: str) -> ModuleAttr:
    """Parse ``"module:variable"`` into ``(module, variable)``.

    Raises :class:`ModuleSpecError` on malformed input.
    """
    module_path, sep, variable = spec.partition(":")
    if not sep:
        raise ModuleSpecError(
            f"expected 'module:variable', got {spec!r}", missing_colon=True
        )
    if not module_path or not variable:
        raise ModuleSpecError(
            f"both module and variable must be non-empty, got {spec!r}"
        )
    return ModuleAttr(module_path, variable)


def import_module_attr(module_path: str, variable: str) -> Any:
    """Import *module_path* with the cwd first on ``sys.path`` and return *variable*.

    Lets the module's own ``ImportError`` (module not found, or raised by the
    module body) and ``AttributeError`` (missing *variable*) propagate;
    callers map them to their user-facing exception. Other import-time
    failures, such as a ``SyntaxError`` in the module, propagate too.
    """
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    module = importlib.import_module(module_path)
    return getattr(module, variable)
