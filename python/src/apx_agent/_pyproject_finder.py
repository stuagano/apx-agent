"""Shared nearest-pyproject.toml lookup used by tools discovery and agent-config resolution."""

from __future__ import annotations

from pathlib import Path


def _find_pyproject_upward(start: Path) -> Path | None:
    """Nearest pyproject.toml walking up from *start*; None if absent."""
    for directory in [start, *start.parents]:
        candidate = directory / "pyproject.toml"
        if candidate.exists():
            return candidate
    return None
