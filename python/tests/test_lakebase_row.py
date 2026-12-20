"""Focused unit tests for the shared Lakebase row column parser."""

from __future__ import annotations

import pytest

from apx_agent._lakebase_row import _parse_row_columns


# ===========================================================================
# missing / None columns
# ===========================================================================


def test_parse_row_columns_empty_row() -> None:
    parsed = _parse_row_columns({})
    assert parsed.tags == ()
    assert parsed.metadata == {}
    assert parsed.embedding is None


def test_parse_row_columns_none_columns() -> None:
    parsed = _parse_row_columns(
        {"tags": None, "metadata": None, "embedding": None}
    )
    assert parsed.tags == ()
    assert parsed.metadata == {}
    assert parsed.embedding is None


# ===========================================================================
# tags
# ===========================================================================


def test_parse_row_columns_tags_list_and_tuple() -> None:
    from_list = _parse_row_columns({"tags": ["a", "b"]})
    assert from_list.tags == ("a", "b")
    from_tuple = _parse_row_columns({"tags": ("a", 2)})
    assert from_tuple.tags == ("a", "2")


def test_parse_row_columns_tags_string_and_other_scalar() -> None:
    from_string = _parse_row_columns({"tags": "solo"})
    assert from_string.tags == ("solo",)
    from_number = _parse_row_columns({"tags": 7})
    assert from_number.tags == ("7",)


def test_parse_row_columns_tags_falsy_scalar_is_empty() -> None:
    assert _parse_row_columns({"tags": ""}).tags == ()
    assert _parse_row_columns({"tags": 0}).tags == ()


# ===========================================================================
# metadata
# ===========================================================================


def test_parse_row_columns_metadata_json_string() -> None:
    parsed = _parse_row_columns({"metadata": '{"k": 1}'})
    assert parsed.metadata == {"k": 1}


def test_parse_row_columns_metadata_invalid_json_is_empty() -> None:
    parsed = _parse_row_columns({"metadata": "not-json"})
    assert parsed.metadata == {}


def test_parse_row_columns_metadata_dict_is_copied() -> None:
    source = {"a": 2}
    parsed = _parse_row_columns({"metadata": source})
    assert parsed.metadata == {"a": 2}
    assert parsed.metadata is not source


def test_parse_row_columns_metadata_other_value_is_empty() -> None:
    parsed = _parse_row_columns({"metadata": 5})
    assert parsed.metadata == {}


def test_parse_row_columns_metadata_json_string_pins_current_list_shape() -> None:
    # Pins existing behavior: a JSON string that parses to a non-dict is
    # returned as-is rather than replaced with {}.
    parsed = _parse_row_columns({"metadata": '["a"]'})
    assert parsed.metadata == ["a"]


# ===========================================================================
# embedding
# ===========================================================================


def test_parse_row_columns_embedding_pgvector_string() -> None:
    parsed = _parse_row_columns({"embedding": "[0.1,0.2,0.3]"})
    assert parsed.embedding == (0.1, 0.2, 0.3)


def test_parse_row_columns_embedding_empty_string_is_empty_tuple() -> None:
    parsed = _parse_row_columns({"embedding": ""})
    assert parsed.embedding == ()


def test_parse_row_columns_embedding_list_and_tuple() -> None:
    from_list = _parse_row_columns({"embedding": [0.1, 0.2]})
    assert from_list.embedding == (0.1, 0.2)
    from_tuple = _parse_row_columns({"embedding": (0.5,)})
    assert from_tuple.embedding == (0.5,)


def test_parse_row_columns_embedding_other_value_is_none() -> None:
    parsed = _parse_row_columns({"embedding": {"v": 1}})
    assert parsed.embedding is None


def test_parse_row_columns_embedding_malformed_string_raises_value_error() -> None:
    with pytest.raises(ValueError):
        _parse_row_columns({"embedding": "[0.1,not-a-float]"})


def test_parse_row_columns_embedding_non_numeric_list_raises_value_error() -> None:
    with pytest.raises(ValueError):
        _parse_row_columns({"embedding": [0.1, "x"]})
