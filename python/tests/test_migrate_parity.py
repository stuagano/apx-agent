"""Migrate parity (`handoff compare --parity`, `migrate parity`) (#1520).

Fake workspace and callable targets, plus a fake migrated-app server on an
ephemeral localhost port. No live workspace calls, no network beyond
localhost; the source is only ever invoked on its serving endpoint.
"""

from __future__ import annotations

import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent._handoff_compare import HandoffCompareError
from apx_agent.cli import main
from apx_agent.migrate.parity import (
    _parse_case,
    _run_case,
    _supervisor_invoker,
    _tool_names,
    _url_invoker,
    echo_parity_report,
    run_parity_compare,
)

SUPERVISOR_RECORD = SimpleNamespace(
    supervisor_agent_id="sup-1", display_name="Support supervisor", endpoint_name="sup-endpoint",
)


def _reply(text: str, tools: list[str] | None = None) -> dict[str, Any]:
    """A Responses-style invocation payload with tool calls and a final message."""
    output: list[dict[str, Any]] = [
        {"type": "function_call", "name": name, "arguments": "{}"} for name in (tools or [])
    ]
    output.append({"type": "message", "content": [{"text": text}]})
    return {"output": output}


def _supervisor_ws(replies: dict[str, Any]) -> Any:
    """Fake workspace: the supervisor resolves, and each POST is answered by turn text."""
    calls: list[dict[str, Any]] = []

    def do(method: str, path: str, body: Any = None) -> Any:
        turn = body["input"][-1]["content"]
        calls.append({"method": method, "path": path, "body": body})
        return replies[turn]

    ws = SimpleNamespace(
        supervisor_agents=SimpleNamespace(get_supervisor_agent=lambda name: SUPERVISOR_RECORD),
        serving_endpoints=SimpleNamespace(
            get=lambda name: SimpleNamespace(state=SimpleNamespace(ready="READY"))
        ),
        api_client=SimpleNamespace(do=do),
    )
    ws.calls = calls
    return ws


class _Handler(BaseHTTPRequestHandler):
    """Routes each POST to the fake app the server carries."""

    def do_POST(self) -> None:
        server = self.server
        assert isinstance(server, _AppServer)
        server.app.handle_post(self)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass  # keep test output quiet


class _AppServer(HTTPServer):
    """HTTPServer with a back-reference to its fake app."""

    def __init__(self, app: _FakeAppServer) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.app = app


class _FakeAppServer:
    """A fake migrated-app ``/invocations`` server on an ephemeral localhost port."""

    def __init__(self) -> None:
        self.bodies: list[Any] = []
        self.headers: list[dict[str, str]] = []
        self.replies: list[dict[str, Any]] = []
        self._server = _AppServer(self)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def handle_post(self, request: BaseHTTPRequestHandler) -> None:
        length = int(request.headers.get("Content-Length", "0"))
        self.bodies.append(json.loads(request.rfile.read(length) or b"{}"))
        self.headers.append({key: value for key, value in request.headers.items()})
        reply = self.replies.pop(0) if self.replies else _reply("migrated answer", ["lookup_order"])
        payload = json.dumps(reply).encode()
        request.send_response(200)
        request.send_header("Content-Type", "application/json")
        request.send_header("Content-Length", str(len(payload)))
        request.end_headers()
        request.wfile.write(payload)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def fake_app() -> Any:
    server = _FakeAppServer()
    yield server
    server.stop()


# ---------------------------------------------------------------------------
# Expectations: tool extraction and case checks
# ---------------------------------------------------------------------------


def test_tool_names_reads_the_common_call_shapes() -> None:
    payload = {
        "output": [
            {"type": "function_call", "name": "lookup_order", "arguments": "{}"},
            {"type": "function_call", "name": "lookup_order", "arguments": "{}"},
            {"choices": [{"message": {"tool_calls": [
                {"function": {"name": "check_refund"}},
                {"name": "bare_name_call"},
            ]}}]},
        ],
    }
    assert _tool_names(payload) == ["lookup_order", "check_refund", "bare_name_call"]
    assert _tool_names({"answer": "nothing here"}) == []


def test_parse_case_reads_question_turns_route_and_expectations() -> None:
    case = _parse_case(
        {"inputs": {"question": "q", "route": "billing",
                    "forbidden": ["cannot"], "expected_tools": ["lookup_order"]}},
        1,
    )
    assert case.route == "billing"
    assert case.turns == ("q",)
    assert case.forbidden == ("cannot",)
    assert case.expected_tools == ("lookup_order",)
    multi = _parse_case({"inputs": {"turns": ["a", "b"]}}, 2)
    assert multi.route == "default"
    assert multi.turns == ("a", "b")


def test_parse_case_rejects_impossible_shapes() -> None:
    with pytest.raises(HandoffCompareError, match="either question or turns"):
        _parse_case({"inputs": {"question": "q", "turns": ["a"]}}, 1)
    with pytest.raises(HandoffCompareError, match="no question and no turns"):
        _parse_case({"inputs": {"route": "billing"}}, 2)
    with pytest.raises(HandoffCompareError, match="forbidden must be a list of strings"):
        _parse_case({"inputs": {"question": "q", "forbidden": "cannot"}}, 3)


def _invoke_turn(text: str, tools: tuple[str, ...] = ()) -> Any:
    def invoke(turn: str, history: list[dict[str, str]]) -> Any:
        history.append({"role": "user", "content": turn})
        return SimpleNamespace(answer=text, tools=tools)

    return invoke


def test_run_case_fails_on_forbidden_text_and_missing_tools() -> None:
    case = _parse_case(
        {"inputs": {"question": "q", "forbidden": ["cannot"], "expected_tools": ["lookup_order"]}},
        1,
    )
    failed = _run_case(_invoke_turn("I cannot help"), case)
    assert failed.passed is False
    assert failed.failures == ("forbidden text present: 'cannot'", "missing tools: lookup_order")
    ok = _run_case(_invoke_turn("fine", ("lookup_order",)), case)
    assert ok.passed is True and ok.failures == ()


def test_run_case_maps_an_invocation_error_to_a_failed_case() -> None:
    case = _parse_case({"inputs": {"question": "q"}}, 1)

    def boom(turn: str, history: list[dict[str, str]]) -> Any:
        raise ConnectionError("endpoint unreachable")

    failed = _run_case(boom, case)
    assert failed.passed is False
    assert "invocation failed: ConnectionError" in failed.failures[0]


# ---------------------------------------------------------------------------
# Targets: the source endpoint (history, read-only) and the migrated app
# ---------------------------------------------------------------------------


def test_supervisor_invoker_sends_history_and_only_questions_to_the_source() -> None:
    ws = _supervisor_ws({"first": _reply("first answer"), "second": _reply("second answer")})
    invoke = _supervisor_invoker(ws, "sup-endpoint")
    history: list[dict[str, str]] = []
    assert invoke("first", history).answer == "first answer"
    assert invoke("second", history).answer == "second answer"
    assert ws.calls[0]["method"] == "POST"
    assert ws.calls[0]["path"] == "/serving-endpoints/sup-endpoint/invocations"
    assert ws.calls[0]["body"]["input"] == [{"role": "user", "content": "first"}]
    assert ws.calls[1]["body"]["input"] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second"},
    ]


def test_url_invoker_drives_a_local_dev_server_without_auth(fake_app: Any) -> None:
    invoke = _url_invoker(fake_app.url, token=None, profile=None)
    result = invoke("hello", [])
    assert result.answer == "migrated answer"
    assert result.tools == ("lookup_order",)
    assert fake_app.bodies == [
        {"input": [{"role": "user", "content": "hello"}], "stream": False}
    ]
    assert all("Authorization" not in headers for headers in fake_app.headers)


def test_url_invoker_fails_fast_without_a_token_for_a_deployed_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    with pytest.raises(RuntimeError, match="Could not resolve a Databricks token"):
        _url_invoker("https://fake.cloud.databricks.com/app", token=None, profile=None)


# ---------------------------------------------------------------------------
# The comparison: classification, routes, totals
# ---------------------------------------------------------------------------


def test_run_parity_compare_classifies_every_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _supervisor_ws({
        "clean": _reply("fine", ["lookup_order"]),
        "regress me": _reply("fine", ["lookup_order"]),
        "fix me": _reply("I cannot help", ["lookup_order"]),
        "both fail": _reply("I cannot help", ["lookup_order"]),
    })
    module = types.ModuleType("fake_migrated_agent")
    module.answer = lambda question: {
        "clean": {"answer": "fine", "tool_calls": [{"function": {"name": "lookup_order"}}]},
        "regress me": {"answer": "I cannot help"},
        "fix me": {"answer": "fine", "tool_calls": [{"function": {"name": "lookup_order"}}]},
        "both fail": {"answer": "still cannot"},
    }[question]
    monkeypatch.setitem(sys.modules, "fake_migrated_agent", module)
    cases = [
        {"inputs": {"question": "clean", "expected_tools": ["lookup_order"]}},
        {"inputs": {"question": "regress me", "forbidden": ["cannot"], "route": "risky"}},
        {"inputs": {"question": "fix me", "forbidden": ["cannot"], "route": "risky"}},
        {"inputs": {"question": "both fail", "forbidden": ["cannot"]}},
    ]
    report = run_parity_compare(
        ws, cases, supervisor_id="sup-1", dataset="cases.json",
        current_callable="fake_migrated_agent:answer",
    )
    assert [case.status for case in report.cases] == ["pass", "regressed", "fixed", "both_fail"]
    assert (report.regressed, report.fixed, report.both_fail, report.both_pass) == (1, 1, 1, 1)
    routes = {route.route: route for route in report.routes}
    assert routes["default"].cases == 2 and routes["risky"].cases == 2
    assert routes["risky"].regressed == 1 and routes["risky"].fixed == 1
    assert routes["default"].source_pass_rate == 0.5
    assert routes["default"].migrated_pass_rate == 0.5
    assert all(route.source_p50_ms is not None for route in report.routes)


def test_run_parity_compare_rejects_impossible_target_sets() -> None:
    ws = _supervisor_ws({"q": _reply("a")})
    with pytest.raises(HandoffCompareError, match="exactly one"):
        run_parity_compare(ws, [], supervisor_id="sup-1", dataset="d")
    with pytest.raises(HandoffCompareError, match="exactly one"):
        run_parity_compare(
            ws, [], supervisor_id="sup-1", dataset="d",
            current_url="http://127.0.0.1:1", current_callable="m:f",
        )


def test_run_parity_compare_requires_a_question_or_turns() -> None:
    ws = _supervisor_ws({})
    with pytest.raises(HandoffCompareError, match="no question and no turns"):
        run_parity_compare(
            ws, [{"inputs": {}}], supervisor_id="sup-1", dataset="d",
            current_callable="m:f",
        )


# ---------------------------------------------------------------------------
# The CLI surfaces
# ---------------------------------------------------------------------------

CASES = [
    {
        "inputs": {
            "question": "where is my refund?", "route": "billing",
            "forbidden": ["cannot"], "expected_tools": ["lookup_order"],
        }
    },
    {"inputs": {"turns": ["hi", "and my orders?"], "route": "orders"}},
]


def _cli_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    from apx_agent import cli

    ws = _supervisor_ws({
        "where is my refund?": _reply("refund handled", ["lookup_order"]),
        "hi": _reply("hello"),
        "and my orders?": _reply("orders listed", ["lookup_order"]),
    })
    monkeypatch.setattr(cli, "_require_sdk", lambda profile: ws)
    monkeypatch.setattr(cli, "_read_apx_agent_config", lambda path=None: {})
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps(CASES))
    return SimpleNamespace(ws=ws, dataset=dataset)


def test_cli_handoff_compare_parity_reports_routes_and_diff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_app: Any,
) -> None:
    harness = _cli_harness(monkeypatch, tmp_path)
    fake_app.replies = [
        _reply("I cannot see it"),  # fails forbidden + expected_tools → regressed
        _reply("hello"),
        _reply("orders listed", ["lookup_order"]),
    ]
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness.dataset), "--supervisor", "sup-1",
        "--current-url", fake_app.url, "--parity",
    ])
    assert result.exit_code == 0, result.output
    assert "billing" in result.output and "orders" in result.output
    assert "REGRESSED" in result.output
    assert "forbidden text present: 'cannot'" in result.output
    assert "missing tools: lookup_order" in result.output
    assert "Per-case diff" in result.output
    assert "Both fail" in result.output


def test_cli_handoff_compare_parity_json_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_app: Any,
) -> None:
    harness = _cli_harness(monkeypatch, tmp_path)
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness.dataset), "--supervisor", "sup-1",
        "--current-url", fake_app.url, "--parity", "--format", "json",
    ])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["case_count"] == 2
    assert report["routes"][0]["route"] == "billing"
    assert {case["status"] for case in report["cases"]} == {"pass"}


def test_cli_handoff_compare_parity_multiturn_and_readonly_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_app: Any,
) -> None:
    harness = _cli_harness(monkeypatch, tmp_path)
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness.dataset), "--supervisor", "sup-1",
        "--current-url", fake_app.url, "--parity",
    ])
    assert result.exit_code == 0, result.output
    source_calls = [call for call in harness.ws.calls if call["method"] == "POST"]
    assert all("/invocations" in call["path"] for call in source_calls)
    # the multi-turn case kept one conversation: history carries the answers so far
    last = source_calls[-1]["body"]["input"]
    assert [message["content"] for message in last] == [
        "hi", "hello", "and my orders?",
    ]
    assert all(message["role"] in ("user", "assistant") for message in last)


def test_cli_handoff_compare_parity_bad_case_fails_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_app: Any,
) -> None:
    harness = _cli_harness(monkeypatch, tmp_path)
    harness.dataset.write_text(json.dumps([{"inputs": {"route": "billing"}}]))
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness.dataset), "--supervisor", "sup-1",
        "--current-url", fake_app.url, "--parity",
    ])
    assert result.exit_code == 1
    assert "no question and no turns" in result.output
    assert "Traceback" not in result.output


def test_migrate_parity_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_app: Any,
) -> None:
    harness = _cli_harness(monkeypatch, tmp_path)
    result = CliRunner().invoke(main, [
        "migrate", "parity", str(harness.dataset), "--supervisor", "sup-1",
        "--current-url", fake_app.url,
    ])
    assert result.exit_code == 0, result.output
    assert "Dataset:" in result.output
    assert "Per-case diff" in result.output


def test_echo_parity_report_writes_the_diff(capsys: pytest.CaptureFixture[str]) -> None:
    from apx_agent.migrate.parity import CaseResult, ParityReport, RouteSummary, TargetCase

    target = TargetCase(passed=True, answer="a", tools=("t",), latency_ms=10, failures=())
    failed = TargetCase(
        passed=False, answer=None, tools=(), latency_ms=20,
        failures=("forbidden text present: 'x'",),
    )
    report = ParityReport(
        dataset="cases.json", source_label="sup", migrated_label="app", case_count=1,
        routes=(RouteSummary(
            route="billing", cases=1, source_pass_rate=1.0, migrated_pass_rate=0.0,
            source_p50_ms=10, source_p95_ms=10, migrated_p50_ms=20, migrated_p95_ms=20,
            regressed=1, fixed=0, both_fail=0,
        ),),
        cases=(CaseResult(route="billing", question="q1", source=target, migrated=failed,
                          status="regressed"),),
        regressed=1, fixed=0, both_fail=0, both_pass=0,
    )
    echo_parity_report(report)
    out = capsys.readouterr().out
    assert "Route | Cases | Source pass | Migrated pass" in out
    assert "billing | 1 | 100% | 0%" in out
    assert "ALL | 1 | 100% | 0%" in out
    assert "REGRESSED" in out
    assert "forbidden text present: 'x'" in out
    assert "source answer  : 'a'" in out
    assert "migrated answer: (no answer)" in out
