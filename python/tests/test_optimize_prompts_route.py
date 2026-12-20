"""Gate tests for POST /_apx/edit/optimize-instructions (the 'Improve instructions' button).

AgentKit ``model_upgrades`` is always mocked — only the plumbing and failure
paths are gated. The search itself is not unit-testable.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from apx_agent._dev import build_dev_ui_router


@pytest.fixture
def app() -> FastAPI:
    a = FastAPI()
    a.include_router(build_dev_ui_router())
    a.state.agent_context = None  # route reads request.app.state.agent_context
    return a


def _upgrade_result(template: str, *, before: float = 0.5, after: float = 0.9):
    return SimpleNamespace(
        best_candidate={"prompt:apx_optimize_x": template},
        baseline_score=before,
        best_score=after,
    )


def _mlflow_mocks(*, optimize: MagicMock, get_scorer: MagicMock | None = None):
    """Patch the AgentKit call and the mlflow symbols imported at call time.

    Returns the register_prompt and MlflowClient() spies so tests can assert the
    transient prompt is created then cleaned up.
    """
    register = MagicMock(return_value=SimpleNamespace(name="apx_optimize_x", version=1))
    client_instance = MagicMock()
    scorer = get_scorer or MagicMock(return_value=MagicMock())
    return patch(
        "databricks_agentkit.model_upgrades.optimize_prompts_and_models", optimize
    ), patch("mlflow.genai.register_prompt", register), patch(
        "mlflow.genai.scorers.get_scorer", scorer
    ), patch("mlflow.MlflowClient", MagicMock(return_value=client_instance)), register, client_instance


class _Resp(NamedTuple):
    status: int
    body: dict


async def _post(app: FastAPI, body: dict) -> _Resp:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/_apx/edit/optimize-instructions", json=body)
    return _Resp(r.status_code, r.json())


@pytest.mark.asyncio
async def test_optimize_route_returns_candidate_and_scores(app: FastAPI):
    """AC-1: registered route returns {ok, candidate, scores:{before,after}}."""
    optimize = MagicMock(return_value=_upgrade_result("BETTER INSTRUCTIONS"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), patch(
        "apx_agent._dev._current_root_instructions", return_value="old instructions"
    ), p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "my_judge"})
    assert status == 200, body
    assert body["ok"] is True
    assert body["candidate"] == "BETTER INSTRUCTIONS"
    assert body["scores"] == {"before": 0.5, "after": 0.9}
    assert "status" not in body  # internal key stripped before responding
    optimize.assert_called_once()
    assert optimize.call_args.kwargs["prompt_uris"] == ["prompts:/apx_optimize_x/1"]
    assert optimize.call_args.kwargs["scorers"]
    assert optimize.call_args.kwargs["max_metric_calls"] == 20


@pytest.mark.asyncio
async def test_missing_judge_name_returns_422(app: FastAPI):
    """AC-2: empty/missing judge_name → 422 and model_upgrades is never called."""
    optimize = MagicMock()
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "   "})
    assert status == 422
    assert body["ok"] is False
    optimize.assert_not_called()


@pytest.mark.asyncio
async def test_missing_eval_dataset_fails_clear(app: FastAPI):
    """AC-3: no eval dataset → clear error, model_upgrades is never called."""
    optimize = MagicMock()
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[]), p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "my_judge"})
    assert status == 422
    assert body["ok"] is False
    assert "eval dataset" in body["error"].lower()
    optimize.assert_not_called()


@pytest.mark.asyncio
async def test_missing_judge_fails_clear(app: FastAPI):
    """AC-4: unknown judge (get_scorer raises) → clear error, optimize never called."""
    optimize = MagicMock()
    get_scorer = MagicMock(side_effect=RuntimeError("no such scorer"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize, get_scorer=get_scorer)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), patch(
        "apx_agent._dev._current_root_instructions", return_value="old"
    ), p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "ghost_judge"})
    assert status == 422
    assert body["ok"] is False
    assert "ghost_judge" in body["error"]
    optimize.assert_not_called()


@pytest.mark.asyncio
async def test_transient_prompt_registered_and_cleaned_up(app: FastAPI):
    """AC-5: transient prompt registered then deleted, even when model_upgrades raises."""
    optimize = MagicMock(side_effect=RuntimeError("search blew up"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), patch(
        "apx_agent._dev._current_root_instructions", return_value="old"
    ), p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "my_judge"})
    register.assert_called_once()
    client.delete_prompt.assert_called_once()  # cleanup ran despite the raise
    assert status == 500
    assert body["ok"] is False


@pytest.mark.asyncio
async def test_edit_ui_has_improve_button():
    """AC-7: rendered Edit-tab HTML has the button + a fetch to the route."""
    from apx_agent._ui_edit import _render_edit_ui

    html = _render_edit_ui('agent = Agent(instructions="hi")')
    assert 'id="btn-improve"' in html
    assert "/_apx/edit/optimize-instructions" in html
    # candidate loads into the editor (dispatch), not an auto-save (no POST /_apx/edit here)
    assert "view.dispatch" in html


@pytest.mark.parametrize("changed_during_request", [False, True])
def test_improve_selected_node_preserves_text_and_concurrent_edits(changed_during_request):
    """Execute the rendered JS: send the target, preserve $, and reject stale edits."""
    from apx_agent._ui_edit import _render_edit_ui

    source = 'second = Agent(instructions="old")\n'
    candidate_source = 'second = Agent(instructions="Charge $1 $$ $& $` é")\n'
    html = _render_edit_ui(source)
    function = re.search(r"async function improveInstructions\(\) \{[\s\S]*?\n\}\ndocument.getElementById\('btn-improve'\)", html)
    assert function is not None
    function_js = function.group(0).rsplit("\ndocument.getElementById", 1)[0]
    node = shutil.which("node")
    assert node is not None, "node is required to execute the editor workflow"
    script = f"""
let text = {json.dumps(source)};
const original = text, changed = {json.dumps(changed_during_request)};
const candidate = {json.dumps(candidate_source)};
const controls = {{'btn-improve': {{textContent:'Improve'}}, 'status-msg': {{}}, 'btn-promote': {{style:{{}}, textContent:''}}}};
let promoteState = null;
const document = {{getElementById: id => controls[id]}};
const optimizeNode = {{value: 'second'}};
const prompt = () => 'judge';
let request;
const window = {{apxDevFetch: async (url, options) => {{
  request = JSON.parse(options.body);
  if (changed) text = 'user edits';
  return {{json: async () => ({{ok:true, node:'second', source:candidate}})}};
}}}};
const view = {{state:{{doc:{{toString:()=>text}}}}, dispatch: event => {{text=event.changes.insert;}}}};
function schedulePreview() {{}}
{function_js}
improveInstructions().then(()=>process.stdout.write(JSON.stringify({{text,request,status:controls['status-msg']}})));
"""
    result = json.loads(subprocess.run([node, "-e", script], check=True, capture_output=True, text=True).stdout)
    assert result["request"] == {"judge_name": "judge", "node": "second", "source": source}
    assert result["text"] == ("user edits" if changed_during_request else candidate_source)
    assert result["status"]["className"] == ("err" if changed_during_request else "ok")


# --- Pinned instructions: optimize names the pin, Promote opens the PR (#1312) ---

_PINNED_TOML = """\
schema_version = 1

[agent]
framework = "langgraph"
server = "agentbricks"

[experimental.prompts]
writer = "main.prompts.writer" # prompts:/main.prompts.writer/7
"""

_SOURCE = 'agent = Agent(instructions="hi")\n'


def _texts(uri: str):
    return SimpleNamespace(template=f"text for {uri}", version=int(uri.rsplit("/", 1)[-1]))


def _app_with_agent(tmp_path, monkeypatch, *, pinned: bool, template: bool = False) -> FastAPI:
    """Dev app whose root agent has the pinned (or unpinned) manifest applied."""
    from apx_agent._agents import LlmAgent
    from apx_agent._prompt_pins import apply_pinned_prompts

    path = tmp_path / "agent.py"
    path.write_text(_SOURCE)
    (tmp_path / "agent.toml").write_text(_PINNED_TOML)
    if template:
        agent = LlmAgent(instructions="local", prompt_variables={"writer": {"tone": "formal"}})
        apply_pinned_prompts(
            agent, tmp_path, loader=lambda uri: SimpleNamespace(template="Say it {{ tone }}", version=7)
        )
    else:
        agent = LlmAgent(instructions="local")
        if pinned:
            apply_pinned_prompts(agent, tmp_path, loader=_texts)
    module = ModuleType("agent")
    module.__file__ = str(path)
    module.agent = agent
    monkeypatch.setitem(sys.modules, "agent", module)
    app = FastAPI()
    app.include_router(build_dev_ui_router())
    app.state.agent_context = SimpleNamespace(
        agent=agent, config=SimpleNamespace(name="example", model="fake", instructions="")
    )
    return app


async def _promote(app: FastAPI, body: dict) -> _Resp:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/_apx/edit/promote-instructions", json=body)
    return _Resp(r.status_code, r.json())


@pytest.mark.asyncio
async def test_optimize_names_the_pin_without_registering(tmp_path, monkeypatch):
    """Pinned root: the response names the pin; nothing is registered or promoted."""
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    optimize = MagicMock(return_value=_upgrade_result("BETTER INSTRUCTIONS"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    opened = MagicMock()
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), \
         p_upgrade, p_register, p_scorer, p_client, \
         patch("apx_agent._prompt_pins.open_prompt_pin_pr", opened):
        status, body = await _post(app, {"judge_name": "my_judge"})
    assert status == 200, body
    assert body["pin"] == {
        "key": "writer",
        "name": "main.prompts.writer",
        "version": 7,
        "uri": "prompts:/main.prompts.writer/7",
    }
    # Only the transient bridge prompt was registered — never the bound prompt.
    register.assert_called_once()
    assert register.call_args.kwargs["name"].startswith("apx_optimize_")
    opened.assert_not_called()
    client.delete_prompt.assert_called_once()  # transient bridge still cleaned up
    assert "prompts:/main.prompts.writer/7" in (tmp_path / "agent.toml").read_text()


@pytest.mark.asyncio
async def test_optimize_without_a_pin_reports_no_pin(tmp_path, monkeypatch):
    """No pin: the candidate comes back exactly as today, with no pin annotation."""
    app = _app_with_agent(tmp_path, monkeypatch, pinned=False)
    optimize = MagicMock(return_value=_upgrade_result("BETTER INSTRUCTIONS"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), \
         p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "my_judge"})
    assert status == 200, body
    assert body["candidate"] == "BETTER INSTRUCTIONS"
    assert "pin" not in body


@pytest.mark.asyncio
async def test_optimize_with_a_template_pin_offers_no_promote(tmp_path, monkeypatch):
    """A filled template pin supplies the instructions, but Promote would strip its placeholders (#1350)."""
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True, template=True)
    optimize = MagicMock(return_value=_upgrade_result("BETTER INSTRUCTIONS"))
    p_upgrade, p_register, p_scorer, p_client, register, client = _mlflow_mocks(optimize=optimize)
    with patch("apx_agent._dev._load_optimize_eval_rows", return_value=[{"question": "q"}]), \
         p_upgrade, p_register, p_scorer, p_client:
        status, body = await _post(app, {"judge_name": "my_judge"})
    assert status == 200, body
    assert body["candidate"] == "BETTER INSTRUCTIONS"
    assert "pin" not in body  # no Promote button for a template pin


@pytest.mark.asyncio
async def test_promote_with_a_template_pin_is_refused(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True, template=True)
    register = MagicMock()
    opened = MagicMock()
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 409
    assert body["ok"] is False
    assert "strip its placeholders: tone" in body["error"]
    register.assert_not_called()
    opened.assert_not_called()


@pytest.mark.asyncio
async def test_promote_registers_the_winner_and_opens_the_pr(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    register = MagicMock(return_value=SimpleNamespace(name="main.prompts.writer", version=8))
    opened = MagicMock(return_value="https://example.invalid/pull/8")
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 200, body
    assert body["ok"] is True
    assert body["pr"] == "https://example.invalid/pull/8"
    register.assert_called_once_with(name="main.prompts.writer", template="WINNER TEXT")
    assert opened.call_args.args == (tmp_path, "writer", 8)
    # The route itself never edits the manifest; the (here faked) PR runner owns that.
    assert "prompts:/main.prompts.writer/7" in (tmp_path / "agent.toml").read_text()


@pytest.mark.asyncio
async def test_promote_without_a_pin_changes_nothing(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=False)
    register = MagicMock()
    opened = MagicMock()
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 409
    assert body["ok"] is False
    register.assert_not_called()
    opened.assert_not_called()


@pytest.mark.asyncio
async def test_promote_requires_the_root_node_and_a_candidate(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    register = MagicMock()
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    for body in ({"node": "child", "candidate": "x"}, {"candidate": "x", "node": ""},
                 {"node": "agent"}, {"node": "agent", "candidate": "  "}):
        status, resp = await _promote(app, body)
        assert status == 422, (body, resp)
        assert resp["ok"] is False
    register.assert_not_called()


@pytest.mark.asyncio
async def test_non_object_body_is_rejected(app: FastAPI):
    """A list or string body fails the shared JSON-object check on both routes."""
    for post in (_post, _promote):
        for bad_body in ([1, 2], "hello"):
            status, resp = await post(app, bad_body)
            assert status == 422, (bad_body, resp)
            assert resp == {"ok": False, "error": "Expected a JSON object"}


@pytest.mark.asyncio
async def test_object_body_reaches_route_validation(app: FastAPI):
    """A JSON object body passes the shared check and hits each route's own validation."""
    status, resp = await _post(app, {})
    assert status == 422, resp
    assert resp == {"ok": False, "error": "judge_name is required"}
    status, resp = await _promote(app, {})
    assert status == 422, resp
    assert resp == {"ok": False, "error": "candidate is required"}


@pytest.mark.asyncio
async def test_promote_rejects_source_changed_since_startup(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    (tmp_path / "agent.py").write_text('agent = Agent(instructions="changed")\n')
    register = MagicMock()
    opened = MagicMock()
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 409
    assert body["ok"] is False
    register.assert_not_called()
    opened.assert_not_called()


@pytest.mark.asyncio
async def test_promote_registration_failure_reports_and_leaves_the_manifest(tmp_path, monkeypatch):
    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    register = MagicMock(side_effect=RuntimeError("registry down"))
    opened = MagicMock()
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 500
    assert body["ok"] is False
    assert "registry down" in body["error"]
    opened.assert_not_called()
    assert "prompts:/main.prompts.writer/7" in (tmp_path / "agent.toml").read_text()


@pytest.mark.asyncio
async def test_promote_gh_failure_reports_the_error(tmp_path, monkeypatch):
    from apx_agent._prompt_pins import PromptPinError

    app = _app_with_agent(tmp_path, monkeypatch, pinned=True)
    register = MagicMock(return_value=SimpleNamespace(name="main.prompts.writer", version=8))
    opened = MagicMock(side_effect=PromptPinError(
        "Pin bump for 'writer' failed at gh: not authenticated. "
        "agent.toml is unchanged on the original branch; the bump commit stays on branch 'pin-writer-v8'."
    ))
    monkeypatch.setattr("mlflow.genai.register_prompt", register)
    monkeypatch.setattr("apx_agent._prompt_pins.open_prompt_pin_pr", opened)
    monkeypatch.setattr("apx_agent._ui_grounding.resolve_project_root", lambda: tmp_path)
    status, body = await _promote(app, {"node": "agent", "candidate": "WINNER TEXT"})
    assert status == 500
    assert body["ok"] is False
    assert "pin-writer-v8" in body["error"]
    assert "prompts:/main.prompts.writer/7" in (tmp_path / "agent.toml").read_text()


def test_edit_ui_has_a_hidden_promote_button():
    """The Promote control exists but stays hidden until a pinned candidate is loaded."""
    from apx_agent._ui_edit import _render_edit_ui

    html = _render_edit_ui('agent = Agent(instructions="hi")')
    assert '<button id="btn-promote" style="display:none"' in html
    assert "/_apx/edit/promote-instructions" in html
    assert "promoteState" in html
