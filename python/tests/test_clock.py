"""Tests for the shared _now/_new_id helpers (#1507)."""

import re
from datetime import datetime

import apx_agent._a2a as a2a
import apx_agent._event_dispatch as event_dispatch
import apx_agent._policy as policy
import apx_agent._sub_agent_tasks as sub_agent_tasks
import apx_agent.workflow.engine as workflow_engine
import apx_agent.workflow.engine_memory as engine_memory
from apx_agent import _clock
from apx_agent._clock import _new_id, _now


def test_now_is_parseable_utc_isoformat() -> None:
    value = _now()
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset().total_seconds() == 0
    assert value.endswith("+00:00")


def test_new_id_is_32_lowercase_hex_chars() -> None:
    assert re.fullmatch(r"[0-9a-f]{32}", _new_id())


def test_new_ids_are_unique() -> None:
    assert len({_new_id() for _ in range(64)}) == 64


def test_modules_import_the_shared_helpers() -> None:
    # workflow/engine.py stamps step-record timestamps for both workflow
    # engines, so the Delta engine no longer touches the clock directly.
    for module in (a2a, sub_agent_tasks, workflow_engine, engine_memory):
        assert module._now is _clock._now
    for module in (a2a, sub_agent_tasks):
        assert module._new_id is _clock._new_id


def test_event_dispatch_and_policy_use_the_shared_helper() -> None:
    assert event_dispatch._now is _clock._now
    assert policy._utc_now_iso is _clock._now
    assert policy._utc_now_iso().endswith("+00:00")
