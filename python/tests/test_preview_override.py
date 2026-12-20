"""Edge cases for the shared preview override lookup helper."""

from __future__ import annotations

import json

import pytest

from apx_agent._preview_override import _lookup_override

ENV = "APX_TEST_OVERRIDES"


def test_unset_variable_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_empty_variable_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "")
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_malformed_json_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "{not json")
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_non_object_map_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "[1, 2]")
    assert _lookup_override(ENV, "main.thing") == "main.thing"
    monkeypatch.setenv(ENV, "42")
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_missing_key_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, json.dumps({"other.thing": "copy.thing"}))
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_non_string_mapped_value_passes_value_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, json.dumps({"main.thing": 42}))
    assert _lookup_override(ENV, "main.thing") == "main.thing"
    monkeypatch.setenv(ENV, json.dumps({"main.thing": None}))
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_empty_mapped_value_passes_value_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, json.dumps({"main.thing": ""}))
    assert _lookup_override(ENV, "main.thing") == "main.thing"


def test_valid_override_rebinds_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, json.dumps({"main.thing": "copy.thing"}))
    assert _lookup_override(ENV, "main.thing") == "copy.thing"


def test_genie_and_catalog_use_the_one_definition() -> None:
    # Both public entry points resolve to the single shared helper.
    from apx_agent import catalog, genie

    assert genie._lookup_override is _lookup_override
    assert catalog._lookup_override is _lookup_override
