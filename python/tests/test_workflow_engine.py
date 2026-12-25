"""Tests for the Python WorkflowEngine primitives."""
from __future__ import annotations

import asyncio
import copy
import re
from typing import Any

import pytest

from apx_agent.workflow import (
    InMemoryEngine,
    RunFilter,
    StepFailedError,
)
from apx_agent.workflow.engine import (
    StepRecord,
    _execute_uncached_step,
    _replay_cached_step,
)
from apx_agent.workflow.engine_delta import DeltaEngine, _esc


@pytest.fixture
def engine() -> InMemoryEngine:
    return InMemoryEngine()


# ---------------------------------------------------------------------------
# start_run
# ---------------------------------------------------------------------------


class TestStartRun:
    @pytest.mark.asyncio
    async def test_creates_run_and_returns_run_id(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {"seed": 1})
        assert run_id

        snap = await engine.get_run(run_id)
        assert snap is not None
        assert snap.workflow_name == "wf"
        assert snap.status == "running"
        assert snap.input == {"seed": 1}

    @pytest.mark.asyncio
    async def test_reuses_provided_run_id(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {}, run_id="custom-id")
        assert run_id == "custom-id"

    @pytest.mark.asyncio
    async def test_reopens_existing_run(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})
        await engine.finish_run(run_id, "paused")

        resumed = await engine.start_run("wf", {}, run_id=run_id)
        assert resumed == run_id

        snap = await engine.get_run(run_id)
        assert snap.status == "running"


# ---------------------------------------------------------------------------
# step
# ---------------------------------------------------------------------------


class TestStep:
    @pytest.mark.asyncio
    async def test_invokes_handler_on_cache_miss(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})
        invocations = 0

        async def handler():
            nonlocal invocations
            invocations += 1
            return {"value": 42}

        result = await engine.step(run_id, "a", handler)
        assert result == {"value": 42}
        assert invocations == 1

        snap = await engine.get_run(run_id)
        assert len(snap.steps) == 1
        assert snap.steps[0].step_key == "a"
        assert snap.steps[0].status == "completed"
        assert snap.steps[0].output == {"value": 42}

    @pytest.mark.asyncio
    async def test_returns_cached_output_on_replay(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})
        invocations = 0

        async def handler():
            nonlocal invocations
            invocations += 1
            return {"count": invocations}

        first = await engine.step(run_id, "a", handler)
        second = await engine.step(run_id, "a", handler)

        assert first == {"count": 1}
        assert second == {"count": 1}
        assert invocations == 1

    @pytest.mark.asyncio
    async def test_persists_failures_and_raises_step_failed_error_on_replay(
        self, engine: InMemoryEngine
    ):
        run_id = await engine.start_run("wf", {})

        async def failing():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await engine.step(run_id, "a", failing)

        # Second call with the same key: replay the failure without invoking.
        async def never_called():
            raise AssertionError("handler should not be invoked on replay")

        with pytest.raises(StepFailedError):
            await engine.step(run_id, "a", never_called)

    @pytest.mark.asyncio
    async def test_distinguishes_steps_by_key(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})
        a = await engine.step(run_id, "a", _returning(1))
        b = await engine.step(run_id, "b", _returning(2))
        assert (a, b) == (1, 2)

        snap = await engine.get_run(run_id)
        assert sorted(s.step_key for s in snap.steps) == ["a", "b"]

    @pytest.mark.asyncio
    async def test_isolates_runs(self, engine: InMemoryEngine):
        r1 = await engine.start_run("wf", {})
        r2 = await engine.start_run("wf", {})

        await engine.step(r1, "shared", _returning("one"))
        result = await engine.step(r2, "shared", _returning("two"))
        assert result == "two"

    @pytest.mark.asyncio
    async def test_raises_for_unknown_run_id(self, engine: InMemoryEngine):
        with pytest.raises(ValueError, match="Unknown run_id"):
            await engine.step("ghost", "a", _returning(1))

    @pytest.mark.asyncio
    async def test_returns_cloned_output(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})

        async def produce():
            return {"count": 1}

        first = await engine.step(run_id, "a", produce)
        first["count"] = 99  # mutate returned value

        second = await engine.step(run_id, "a", produce)
        assert second == {"count": 1}


# ---------------------------------------------------------------------------
# finish_run / list_runs
# ---------------------------------------------------------------------------


class TestFinishAndList:
    @pytest.mark.asyncio
    async def test_finish_run_updates_status_and_output(self, engine: InMemoryEngine):
        run_id = await engine.start_run("wf", {})
        await engine.finish_run(run_id, "completed", {"final": True})
        snap = await engine.get_run(run_id)
        assert snap.status == "completed"
        assert snap.output == {"final": True}

    @pytest.mark.asyncio
    async def test_list_runs_filters_by_workflow_and_status(self, engine: InMemoryEngine):
        r1 = await engine.start_run("wf-a", {})
        r2 = await engine.start_run("wf-b", {})
        await engine.finish_run(r1, "completed")

        completed = await engine.list_runs(RunFilter(status="completed"))
        assert [r.run_id for r in completed] == [r1]

        wf_b = await engine.list_runs(RunFilter(workflow_name="wf-b"))
        assert [r.run_id for r in wf_b] == [r2]

    @pytest.mark.asyncio
    async def test_list_runs_respects_limit(self, engine: InMemoryEngine):
        for _ in range(5):
            await engine.start_run("wf", {})

        subset = await engine.list_runs(RunFilter(limit=2))
        assert len(subset) == 2

    @pytest.mark.asyncio
    async def test_get_run_returns_none_for_unknown_id(self, engine: InMemoryEngine):
        assert await engine.get_run("ghost") is None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _returning(value):
    async def inner():
        return value
    return inner


def _raising():
    async def inner():
        raise RuntimeError("boom")
    return inner


# ---------------------------------------------------------------------------
# DeltaEngine — fake WorkspaceClient over the SQL Statements API
# ---------------------------------------------------------------------------


def _unesc(s: str) -> str:
    """Inverse of engine_delta._esc — undo '' → ' and \\\\ → \\.

    Used by the fake to reconstruct the originally stored value, so the
    round-trip through _esc (escape) and back (this) is genuinely exercised.
    """
    return s.replace("''", "\x00").replace("\\\\", "\\").replace("\x00", "'")


def _extract_literals(select_clause: str) -> list[str]:
    """Pull the inline single-quoted string literals out of a USING SELECT.

    Returns the un-escaped values in source order. Quotes inside a literal are
    represented as '' (SQL doubling), which _unesc collapses; a literal value
    can therefore itself contain escaped quotes/backslashes.
    """
    # Match '...' where an embedded quote is doubled ('') — standard SQL literal.
    raw = re.findall(r"'((?:[^']|'')*)'", select_clause)
    return [_unesc(r) for r in raw]


class _FakeResult:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    @property
    def data_array(self):
        return [list(r.values()) for r in self._rows] if self._rows else None

    @property
    def _cols(self):
        return list(self._rows[0].keys()) if self._rows else []


class _FakeManifestSchema:
    def __init__(self, cols: list[str]):
        self.columns = [type("Col", (), {"name": c})() for c in cols]


class _FakeManifest:
    def __init__(self, cols: list[str]):
        self.schema = _FakeManifestSchema(cols)


class _FakeStatus:
    def __init__(self):
        from databricks.sdk.service.sql import StatementState
        self.state = StatementState.SUCCEEDED
        self.error = None


class _FakeResponse:
    def __init__(self, rows: list[dict]):
        cols = list(rows[0].keys()) if rows else []
        self.status = _FakeStatus()
        self.result = _FakeResult(rows) if rows else None
        self.manifest = _FakeManifest(cols)


class _FakeStatementExecution:
    """Emulates runs/steps Delta tables backing DeltaEngine, by parsing the
    inline SQL it issues. Stores values via _unesc so that what the engine
    escapes with _esc is recovered exactly on read."""

    def __init__(self):
        self.runs: dict[str, dict] = {}
        self.steps: dict[tuple[str, str], dict] = {}
        self.executed: list[str] = []

    def execute_statement(self, *, warehouse_id, statement, wait_timeout):
        self.executed.append(statement)
        sql = statement.strip()
        upper = sql.upper()

        if upper.startswith("CREATE TABLE"):
            return _FakeResponse([])

        if "MERGE INTO" in upper and "_RUNS" in upper:
            vals = _extract_literals(sql)
            run_id, workflow_name, input_json = vals[0], vals[1], vals[2]
            existing = self.runs.get(run_id)
            if existing:
                existing["status"] = "running"
            else:
                self.runs[run_id] = {
                    "run_id": run_id,
                    "workflow_name": workflow_name,
                    "status": "running",
                    "input": input_json,
                    "output": None,
                    "started_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            return _FakeResponse([])

        if "MERGE INTO" in upper and "_STEPS" in upper:
            # USING (SELECT 'run_id', 'step_key', 'status', <output>, <error>, <dur>)
            vals = _extract_literals(sql)
            run_id, step_key, status = vals[0], vals[1], vals[2]
            # output / error literals (if present) follow in source order
            output = vals[3] if len(vals) > 3 else None
            # Distinguish output vs error by NULL markers in the statement.
            after = sql.split("AS status,", 1)[1]
            output_is_null = bool(re.match(r"\s*NULL\s+AS output", after))
            dur = re.search(r"(\d+) AS duration_ms", sql)
            self.steps[(run_id, step_key)] = {
                "run_id": run_id,
                "step_key": step_key,
                "status": status,
                "output": None if output_is_null else _step_output_literal(sql),
                "error": _step_error_literal(sql),
                "duration_ms": int(dur.group(1)) if dur else 0,
                "recorded_at": "2026-01-01T00:00:00Z",
            }
            return _FakeResponse([])

        if upper.startswith("UPDATE") and "_RUNS" in upper:
            vals = _extract_literals(sql)
            # SET status = '<status>' [, output = '<output>'] WHERE run_id = '<id>'
            run_id = vals[-1]
            status = vals[0]
            if run_id in self.runs:
                self.runs[run_id]["status"] = status
                if "output =" in sql:
                    self.runs[run_id]["output"] = vals[1]
            return _FakeResponse([])

        if upper.startswith("SELECT") and "_STEPS" in upper:
            vals = _extract_literals(sql)
            if "STEP_KEY =" in upper:
                run_id, step_key = vals[0], vals[1]
                rec = self.steps.get((run_id, step_key))
                rows = [_step_row(rec)] if rec else []
            else:
                run_id = vals[0]
                rows = [
                    _step_row(r) for (rid, _), r in self.steps.items() if rid == run_id
                ]
            return _FakeResponse(rows)

        if upper.startswith("SELECT") and "_RUNS" in upper:
            vals = _extract_literals(sql)
            run_id = vals[0]
            run = self.runs.get(run_id)
            return _FakeResponse([dict(run)] if run else [])

        return _FakeResponse([])


def _step_output_literal(sql: str) -> str | None:
    m = re.search(r"AS status,\s*'((?:[^']|'')*)'\s*AS output", sql, re.DOTALL)
    return _unesc(m.group(1)) if m else None


def _step_error_literal(sql: str) -> str | None:
    m = re.search(r"AS output,\s*'((?:[^']|'')*)'\s*AS error", sql, re.DOTALL)
    return _unesc(m.group(1)) if m else None


def _step_row(rec: dict) -> dict:
    return {
        "step_key": rec["step_key"],
        "status": rec["status"],
        "output": rec["output"],
        "error": rec["error"],
        "duration_ms": rec["duration_ms"],
        "recorded_at": rec["recorded_at"],
    }


class _FakeWorkspaceClient:
    def __init__(self):
        self.statement_execution = _FakeStatementExecution()


def _delta_engine() -> DeltaEngine:
    # cache_enabled=False so the SQL persist/lookup path is exercised — with the
    # cache on, a replayed step would hit the in-process dict and never touch
    # the (untested) Delta SQL path that this suite exists to cover.
    return DeltaEngine(
        _FakeWorkspaceClient(),
        table_prefix="t.s.wf",
        warehouse_id="wh",
        cache_enabled=False,
    )


class TestDeltaEsc:
    def test_doubles_single_quotes(self):
        assert _esc("o'brien") == "o''brien"

    def test_escapes_backslashes_before_quotes(self):
        # A trailing backslash must be doubled so it can't escape the closing
        # quote of the inline literal.
        assert _esc("path\\") == "path\\\\"

    def test_quote_and_backslash_round_trip(self):
        original = "a'b\\c\\'d"
        assert _unesc(_esc(original)) == original


class TestDeltaEngine:
    @pytest.mark.asyncio
    async def test_completed_step_returns_stored_output_without_rehandler(self):
        engine = _delta_engine()
        run_id = await engine.start_run("wf", {"seed": 1})
        invocations = 0

        async def handler():
            nonlocal invocations
            invocations += 1
            return {"value": 42}

        first = await engine.step(run_id, "a", handler)
        # Fresh engine view of the same Delta tables: cache is off and a new
        # instance has an empty cache anyway, so replay must read from SQL.
        second = await engine.step(run_id, "a", handler)

        assert first == {"value": 42}
        assert second == {"value": 42}
        assert invocations == 1

    @pytest.mark.asyncio
    async def test_failed_step_reraises_step_failed_error_on_replay(self):
        engine = _delta_engine()
        run_id = await engine.start_run("wf", {})

        async def failing():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await engine.step(run_id, "a", failing)

        async def never_called():
            raise AssertionError("handler must not run on replay of a failed step")

        with pytest.raises(StepFailedError):
            await engine.step(run_id, "a", never_called)

    @pytest.mark.asyncio
    async def test_idempotent_run_reopen(self):
        ws = _FakeWorkspaceClient()
        engine = DeltaEngine(ws, table_prefix="t.s.wf", warehouse_id="wh", cache_enabled=False)

        run_id = await engine.start_run("wf", {}, run_id="custom-id")
        assert run_id == "custom-id"
        await engine.finish_run(run_id, "paused")
        assert ws.statement_execution.runs["custom-id"]["status"] == "paused"

        reopened = await engine.start_run("wf", {}, run_id="custom-id")
        assert reopened == "custom-id"

        snap = await engine.get_run("custom-id")
        assert snap is not None
        assert snap.status == "running"
        # Reopen must not create a duplicate run row.
        assert len(ws.statement_execution.runs) == 1

    @pytest.mark.asyncio
    async def test_step_output_round_trips_quotes_and_backslashes(self):
        engine = _delta_engine()
        run_id = await engine.start_run("wf", {})
        payload = {"path": "C:\\users\\o'brien\\", "note": "it's a \\ test"}

        async def handler():
            return payload

        await engine.step(run_id, "tricky", handler)
        # Replay reads the persisted JSON back through _esc / _unesc.
        replayed = await engine.step(run_id, "tricky", lambda: _fail())
        assert replayed == payload

    @pytest.mark.asyncio
    async def test_step_rejects_injection_in_run_id(self):
        engine = _delta_engine()
        with pytest.raises(ValueError, match="run_id"):
            await engine.step("a'; DROP TABLE x; --", "k", _returning(1))

    @pytest.mark.asyncio
    async def test_step_rejects_injection_in_step_key(self):
        engine = _delta_engine()
        run_id = await engine.start_run("wf", {})
        with pytest.raises(ValueError, match="step_key"):
            await engine.step(run_id, "k'; DROP TABLE x; --", _returning(1))


async def _fail():
    raise AssertionError("handler must not run on replay of a completed step")


class TestReplayCachedStep:
    """Focused tests for the shared cached-step replay helper."""

    @staticmethod
    def _record(status: str, output: Any = None, error: str | None = None) -> StepRecord:
        return StepRecord(step_key="k", status=status, output=output, error=error, recorded_at="t")

    def test_completed_step_returns_deep_copy_of_output(self):
        stored = {"nested": [1, 2]}
        replayed = _replay_cached_step("k", self._record("completed", output=stored))
        assert replayed == {"nested": [1, 2]}
        # A deep copy, not the stored object: mutating the replay must not
        # touch the record.
        assert replayed is not stored
        replayed["nested"].append(3)
        assert stored["nested"] == [1, 2]

    def test_completed_step_with_none_output_returns_none(self):
        assert _replay_cached_step("k", self._record("completed", output=None)) is None

    def test_failed_step_raises_with_stored_error(self):
        with pytest.raises(StepFailedError) as excinfo:
            _replay_cached_step("k", self._record("failed", error="boom"))
        assert excinfo.value.step_key == "k"
        assert "boom" in str(excinfo.value)

    def test_failed_step_without_error_raises_default_message(self):
        with pytest.raises(StepFailedError, match="step failed"):
            _replay_cached_step("k", self._record("failed", error=None))

    @pytest.mark.asyncio
    async def test_no_cached_step_runs_handler_in_each_engine(self):
        # Cache miss: neither engine reaches the replay helper; the handler
        # runs and its result is recorded.
        for engine in (InMemoryEngine(), _delta_engine()):
            run_id = await engine.start_run("wf", {})
            calls = 0

            async def handler():
                nonlocal calls
                calls += 1
                return {"n": calls}

            assert await engine.step(run_id, "k", handler) == {"n": 1}
            assert calls == 1


class TestExecuteUncachedStep:
    """Focused tests for the shared cache-miss step-execution helper."""

    @pytest.mark.asyncio
    async def test_success_persists_completed_record_and_returns_result(self):
        persisted: list[StepRecord] = []

        async def persist(record: StepRecord) -> None:
            persisted.append(record)

        async def handler():
            await asyncio.sleep(0.001)
            return {"v": 1}

        result = await _execute_uncached_step("k", handler, persist)
        assert result == {"v": 1}
        assert len(persisted) == 1
        rec = persisted[0]
        assert rec.step_key == "k"
        assert rec.status == "completed"
        assert rec.output == {"v": 1}
        assert rec.error is None
        # Monotonic timing wraps the handler await, so a >=1ms sleep shows up.
        assert rec.duration_ms >= 1
        assert rec.recorded_at

    @pytest.mark.asyncio
    async def test_failure_persists_failed_record_then_reraises(self):
        persisted: list[StepRecord] = []

        async def persist(record: StepRecord) -> None:
            persisted.append(record)

        async def handler():
            await asyncio.sleep(0.001)
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await _execute_uncached_step("k", handler, persist)
        # The failed record is persisted before the exception propagates.
        assert len(persisted) == 1
        rec = persisted[0]
        assert rec.step_key == "k"
        assert rec.status == "failed"
        assert rec.error == "boom"
        assert rec.output is None
        assert rec.duration_ms >= 1
        assert rec.recorded_at

    @pytest.mark.asyncio
    async def test_transform_output_shapes_the_completed_record(self):
        persisted: list[StepRecord] = []

        async def persist(record: StepRecord) -> None:
            persisted.append(record)

        async def handler():
            return {"v": [1]}

        result = await _execute_uncached_step("k", handler, persist, copy.deepcopy)
        assert result == {"v": [1]}
        # The record stores a deep copy, independent of the returned value.
        assert persisted[0].output == {"v": [1]}
        assert persisted[0].output is not result


class TestStepRecordPersistence:
    """Pins the shared step-execution flow for both engines: records built with
    timing stamps on both outcomes and persisted on both the failure and
    success paths, plus the in-memory backend's own record semantics."""

    @pytest.mark.asyncio
    async def test_completed_record_is_persisted_with_timing(self):
        for engine in (InMemoryEngine(), _delta_engine()):
            run_id = await engine.start_run("wf", {})
            result = await engine.step(run_id, "k", _returning({"v": 1}))
            assert result == {"v": 1}

            snap = await engine.get_run(run_id)
            assert len(snap.steps) == 1
            rec = snap.steps[0]
            assert rec.step_key == "k"
            assert rec.status == "completed"
            assert rec.output == {"v": 1}
            assert rec.error is None
            assert isinstance(rec.duration_ms, int)
            assert rec.recorded_at

    @pytest.mark.asyncio
    async def test_failed_record_is_persisted_before_reraise(self):
        for engine in (InMemoryEngine(), _delta_engine()):
            run_id = await engine.start_run("wf", {})
            with pytest.raises(RuntimeError, match="boom"):
                await engine.step(run_id, "k", _raising())

            snap = await engine.get_run(run_id)
            assert len(snap.steps) == 1
            rec = snap.steps[0]
            assert rec.status == "failed"
            assert rec.error == "boom"
            assert rec.output is None
            assert isinstance(rec.duration_ms, int)
            assert rec.recorded_at

            # The persisted failure replays without invoking the handler.
            with pytest.raises(StepFailedError, match="boom"):
                await engine.step(run_id, "k", _raising())

    @pytest.mark.asyncio
    async def test_inmemory_step_updates_run_timestamp_on_both_paths(self):
        engine = InMemoryEngine()
        run_id = await engine.start_run("wf", {})

        await engine.step(run_id, "ok", _returning(1))
        snap = await engine.get_run(run_id)
        assert snap.updated_at == snap.steps[0].recorded_at

        with pytest.raises(RuntimeError, match="boom"):
            await engine.step(run_id, "bad", _raising())
        snap = await engine.get_run(run_id)
        assert snap.updated_at == snap.steps[1].recorded_at

    @pytest.mark.asyncio
    async def test_inmemory_records_deep_copy_of_output(self):
        engine = InMemoryEngine()
        run_id = await engine.start_run("wf", {})
        payload = {"v": [1]}

        result = await engine.step(run_id, "k", _returning(payload))
        result["v"].append(2)  # mutate what the handler returned

        # The stored record holds its own copy of the handler's output.
        snap = await engine.get_run(run_id)
        assert snap.steps[0].output == {"v": [1]}
