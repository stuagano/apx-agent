"""Edge cases for the shared nearest-rank percentile helper."""

from __future__ import annotations

from apx_agent._percentile import _percentile


def test_empty_list_returns_none() -> None:
    assert _percentile([], 50) is None


def test_single_value_is_always_that_value() -> None:
    assert _percentile([7], 0) == 7
    assert _percentile([7], 50) == 7
    assert _percentile([7], 95) == 7
    assert _percentile([7], 100) == 7


def test_percentile_at_or_below_zero_returns_first_value() -> None:
    assert _percentile([10, 20, 30], 0) == 10
    assert _percentile([10, 20, 30], -5) == 10


def test_percentile_at_or_above_hundred_returns_last_value() -> None:
    assert _percentile([10, 20, 30], 100) == 30
    assert _percentile([10, 20, 30], 150) == 30


def test_p50_and_p95_nearest_rank() -> None:
    values = [100, 200, 300, 400]
    assert _percentile(values, 50) == 200
    assert _percentile(values, 95) == 400


def test_eval_sweep_still_imports_the_shared_helper() -> None:
    from apx_agent._eval_sweep import _percentile as sweep_percentile

    assert sweep_percentile is _percentile
