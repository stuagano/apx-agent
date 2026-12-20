import logging

import pytest

from apx_agent._native_input import NATIVE_ARTIFACTS_KEY
from apx_agent._session_state import _warned_scoped_keys
from apx_agent._state_proxy import StateProxy


def test_reads_pass_through_and_clean_by_default():
    p = StateProxy({"a": 1})
    assert p["a"] == 1
    assert p.get("missing") is None
    assert "a" in p
    assert p.dirty is False
    assert p.delta == {}


def test_setitem_tracked_into_delta():
    p = StateProxy({"a": 1})
    p["b"] = 2
    assert p["b"] == 2          # readable after write
    assert p.dirty is True
    assert p.delta == {"b": 2}


def test_last_write_wins_within_delta():
    p = StateProxy({})
    p["k"] = 1
    p["k"] = 2
    assert p.delta == {"k": 2}


def test_update_and_setdefault_and_pop_tracked():
    p = StateProxy({"x": 0})
    p.update({"y": 9})
    assert p.setdefault("z", 7) == 7
    assert p.setdefault("x", 100) == 0      # existing key unchanged, not tracked
    assert p.delta == {"y": 9, "z": 7}


def test_missing_key_raises_keyerror():
    p = StateProxy({})
    import pytest
    with pytest.raises(KeyError):
        _ = p["nope"]


def test_scoped_write_warns_once(caplog):
    _warned_scoped_keys.clear()
    proxy = StateProxy({})
    with caplog.at_level(logging.WARNING, logger="apx_agent._session_state"):
        proxy["user:pref"] = "en"
        proxy["keep"] = 1
    assert proxy.delta == {"user:pref": "en", "keep": 1}
    assert "user:pref" in caplog.text
    assert "recall" in caplog.text
    caplog.clear()
    proxy["user:pref"] = "fr"
    assert caplog.records == []


def test_none_source_behaves_as_empty():
    p = StateProxy(None)
    assert p.get("a") is None
    p["a"] = 1
    assert p.delta == {"a": 1}


def test_reserved_native_artifact_key_rejected_on_write_and_delete():
    p = StateProxy({NATIVE_ARTIFACTS_KEY: {"a": 1}})
    with pytest.raises(
        ValueError, match="Native artifact state is reserved for the framework"
    ):
        p[NATIVE_ARTIFACTS_KEY] = {"a": 2}
    with pytest.raises(
        ValueError, match="Native artifact state is reserved for the framework"
    ):
        del p[NATIVE_ARTIFACTS_KEY]
    assert p.dirty is False


def test_app_scoped_key_rejected_on_write_and_delete():
    p = StateProxy({"app:name": "x"})
    with pytest.raises(ValueError, match="cannot be written at runtime"):
        p["app:name"] = "y"
    with pytest.raises(ValueError, match="cannot be written at runtime"):
        del p["app:name"]


def test_ordinary_key_write_and_delete_recorded():
    p = StateProxy({"a": 1})
    p["b"] = 2
    del p["a"]
    assert p.delta == {"b": 2, "a": None}
