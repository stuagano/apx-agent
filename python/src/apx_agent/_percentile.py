"""Shared nearest-rank latency percentile helper used by eval sweeps, canary analysis, the dev UI and handoff comparison."""

from __future__ import annotations


def _percentile(values: list[int], percentile: int) -> int | None:
    """Compute the requested percentile from a sorted list (or return None)."""
    if not values:
        return None
    if percentile <= 0:
        return values[0]
    if percentile >= 100:
        return values[-1]
    # Nearest-rank — fine for the small samples (~hundreds) we expect.
    idx = max(0, min(len(values) - 1, int(round(len(values) * percentile / 100)) - 1))
    return values[idx]
