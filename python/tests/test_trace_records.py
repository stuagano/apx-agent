"""Edge cases for the shared trace-search-result normalization helper."""

from __future__ import annotations

from typing import Any

from apx_agent._trace_records import _trace_records


class _RecordsFrame:
    """DataFrame-like stand-in whose ``to_dict`` returns records."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def to_dict(self, orient: str | None = None) -> list[dict[str, Any]]:
        assert orient == "records"
        return self._rows


class _RaisingFrame:
    """DataFrame-like stand-in whose ``to_dict`` raises."""

    def to_dict(self, orient: str | None = None) -> list[dict[str, Any]]:
        raise RuntimeError("boom")


def test_dataframe_like_to_dict_records_wins() -> None:
    rows = [{"trace_id": "t1"}, {"trace_id": "t2"}]
    assert _trace_records(_RecordsFrame(rows)) == rows


def test_to_dict_is_called_with_orient_records() -> None:
    seen: dict[str, str | None] = {}

    class _Spy:
        def to_dict(self, orient: str | None = None) -> list[dict[str, Any]]:
            seen["orient"] = orient
            return []

    _trace_records(_Spy())
    assert seen == {"orient": "records"}


def test_to_dict_failure_falls_back_to_empty() -> None:
    assert _trace_records(_RaisingFrame()) == []


def test_plain_list_passes_through() -> None:
    rows: list[dict[str, Any]] = [{"trace_id": "t1"}]
    assert _trace_records(rows) == rows


def test_empty_list_becomes_empty() -> None:
    assert _trace_records([]) == []


def test_none_becomes_empty() -> None:
    assert _trace_records(None) == []


def test_other_falsy_value_becomes_empty() -> None:
    assert _trace_records("") == []
    assert _trace_records(0) == []


def test_both_callers_use_the_one_definition() -> None:
    # Chain eval and trace export keep no local copy of the normalization;
    # both resolve to the single shared helper.
    from apx_agent._eval_chain import _trace_records as chain_records
    from apx_agent._trace_export import _trace_records as export_records

    assert chain_records is _trace_records
    assert export_records is _trace_records
