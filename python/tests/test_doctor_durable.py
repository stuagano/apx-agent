"""`doctor --durable` runs the project offline and reports per-stage readiness."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from apx_agent._doctor import Check, Status

PYPROJECT = """\
[project]
name = "{name}"
version = "0.1.0"

[tool.apx.deploy]
name = "{name}"
"""


def _project(tmp_path: Path, name: str, agent_py: str, *, extra_files: dict[str, str] | None = None) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "pyproject.toml").write_text(PYPROJECT.format(name=name))
    (root / "agent.py").write_text(agent_py)
    for rel, text in (extra_files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _by_name(checks: list[Check]) -> dict[str, Check]:
    return {c.name: c for c in checks}


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _mutate(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, old: str, new: str) -> None:
    """Recompile ``module.name`` with ``old`` replaced by ``new``, in the module's own namespace.

    Reverts one line of a real fix (so the doctor sees the exact regression) while
    every other name the function resolves stays the live module global.
    """
    import __future__
    import inspect
    import textwrap

    real = vars(module)[name]
    source = textwrap.dedent(inspect.getsource(real))
    assert old in source, f"{name} no longer contains {old!r}; update the simulation"
    monkeypatch.setattr(module, name, real)  # restores the real function at teardown
    code = compile(source.replace(old, new), module.__file__, "exec",
                   flags=__future__.annotations.compiler_flag, dont_inherit=True)
    exec(code, vars(module))


LLM_AGENT = "from apx_agent import LlmAgent\nagent = LlmAgent(name='{name}', tools=[])\n"


def test_non_apx_project_is_a_single_skip(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = tmp_path / "plain"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "plain"\nversion = "0.1.0"\n')
    checks = check_durable_readiness(root)
    assert [(c.name, c.status) for c in checks] == [("Config", Status.SKIP)]


def test_agent_import_error_fails_config_and_skips_rest(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "broken", "raise RuntimeError('boom at import')\n")
    checks = _by_name(check_durable_readiness(root))
    assert checks["Config"].status is Status.FAIL
    assert "boom at import" in checks["Config"].detail
    for stage in ("Compile", "Startup", "Request", "Deploy"):
        assert checks[stage].status is Status.SKIP
        assert checks[stage].detail == "blocked by Config"


def test_raw_request_tool_fails_compile(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    agent_py = (
        "from apx_agent import Dependencies, LlmAgent\n"
        "def peek(question: str, request: Dependencies.Request) -> str:\n"
        "    '''Read the raw request.'''\n"
        "    return question\n"
        "agent = LlmAgent(name='raw', tools=[peek])\n"
    )
    checks = _by_name(check_durable_readiness(_project(tmp_path, "raw", agent_py)))
    assert checks["Config"].status is Status.OK
    assert checks["Compile"].status is Status.FAIL
    assert "user_identity" in checks["Compile"].detail
    assert checks["Startup"].detail == "blocked by Compile"


def test_two_projects_in_one_process_import_their_own_agent(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    a = _by_name(check_durable_readiness(_project(tmp_path, "alpha", LLM_AGENT.format(name="alpha"))))
    b = _by_name(check_durable_readiness(_project(tmp_path, "beta", LLM_AGENT.format(name="beta"))))
    assert "alpha" in a["Config"].detail
    assert "beta" in b["Config"].detail


def test_isolation_restores_state_after_failure(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "broken2", "raise RuntimeError('boom')\n")
    env, cwd, path, files = dict(os.environ), Path.cwd(), list(sys.path), _snapshot(root)
    check_durable_readiness(root)
    assert dict(os.environ) == env
    assert Path.cwd() == cwd
    assert sys.path == path
    assert _snapshot(root) == files
    mod = sys.modules.get("agent")
    assert mod is None or not str(mod.__file__).startswith(str(root))


def _modules_inside(root: Path) -> list[str]:
    inside = []
    for name, mod in list(sys.modules.items()):
        file = getattr(mod, "__file__", None)
        if file is not None and Path(file).resolve().is_relative_to(root.resolve()):
            inside.append(name)
    return inside


def test_successful_import_leaves_no_project_modules(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "clean", LLM_AGENT.format(name="clean"), extra_files={"helper.py": "X = 1\n"})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Config"].status is Status.OK
    assert _modules_inside(root) == []


def test_outbound_http_is_refused(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    agent_py = "import httpx\nhttpx.get('https://example.com')\n" + LLM_AGENT.format(name="net")
    checks = _by_name(check_durable_readiness(_project(tmp_path, "net", agent_py)))
    assert checks["Config"].status is Status.FAIL
    assert "ConnectError" in checks["Config"].detail
    assert "refused" in checks["Config"].detail


@pytest.mark.parametrize(
    "build",
    [
        "from databricks.sdk import WorkspaceClient\nws = WorkspaceClient()\n",
        "import databricks.sdk\nws = databricks.sdk.WorkspaceClient()\n",
        "from apx_agent._wiring import _make_workspace_client\nws = _make_workspace_client()\n",
        "from apx_agent._defaults import _make_workspace_client\nws = _make_workspace_client(host='x')\n",
        "from apx_agent._dev import WorkspaceClient\nws = WorkspaceClient()\n",
    ],
)
def test_workspace_clients_are_fakes(tmp_path: Path, build: str) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    agent_py = (
        build
        + "from apx_agent import LlmAgent\n"
        + "assert ws.config.host == 'https://apx-doctor.invalid', ws.config.host\n"
        + "agent = LlmAgent(name='wsfake', tools=[])\n"
    )
    checks = _by_name(check_durable_readiness(_project(tmp_path, "wsfake", agent_py)))
    assert checks["Config"].status is Status.OK, checks["Config"].detail


def test_workspace_client_patches_are_restored(tmp_path: Path) -> None:
    import databricks.sdk

    import apx_agent._defaults as defaults
    import apx_agent._dev as dev
    import apx_agent._wiring as wiring
    from apx_agent._doctor_durable import check_durable_readiness

    before = (databricks.sdk.WorkspaceClient, defaults.WorkspaceClient, defaults._make_workspace_client,
              wiring._make_workspace_client, dev.WorkspaceClient)
    check_durable_readiness(_project(tmp_path, "restore", LLM_AGENT.format(name="restore")))
    after = (databricks.sdk.WorkspaceClient, defaults.WorkspaceClient, defaults._make_workspace_client,
             wiring._make_workspace_client, dev.WorkspaceClient)
    assert after == before


def test_system_exit_at_import_is_a_config_fail(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "exits", "raise SystemExit(3)\n")))
    assert checks["Config"].status is Status.FAIL
    assert "SystemExit" in checks["Config"].detail
    for stage in ("Compile", "Startup", "Request", "Deploy"):
        assert checks[stage].status is Status.SKIP


def test_keyboard_interrupt_still_propagates(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    with pytest.raises(KeyboardInterrupt):
        check_durable_readiness(_project(tmp_path, "ctrlc", "raise KeyboardInterrupt()\n"))


def test_malformed_pyproject_is_a_config_fail(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = tmp_path / "badtoml"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project\nname = \n")
    checks = _by_name(check_durable_readiness(root))
    assert checks["Config"].status is Status.FAIL
    assert "TOMLDecodeError" in checks["Config"].detail
    assert checks["Compile"].detail == "blocked by Config"


def test_missing_pyproject_is_a_config_fail(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = tmp_path / "nopyproject"
    root.mkdir()
    checks = _by_name(check_durable_readiness(root))
    assert checks["Config"].status is Status.FAIL
    assert "FileNotFoundError" in checks["Config"].detail


def test_doctor_json_has_durable_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from click.testing import CliRunner

    from apx_agent.cli import main as cli

    root = _project(tmp_path, "jsonproj", LLM_AGENT.format(name="jsonproj"))
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, ["doctor", "--offline", "--json", "--durable"])
    # stdout only. result.output mixes stderr, and an MLflow export line starts
    # with the year — a JSON number — so loads() dies at char 4. See the regression below.
    payload = json.loads(result.stdout)
    names = [c["name"] for c in payload["Durable readiness"]]
    assert names[:5] == ["Config", "Compile", "Startup", "Request", "Deploy"]
    assert {c["status"] for c in payload["Durable readiness"]} <= {s.value for s in Status}


def test_doctor_json_stdout_ignores_mlflow_year_prefixed_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CI failure: Extra data at line 1 column 5 (char 4).

    MLflow's logging stream writes to whatever ``sys.stderr`` is right then.
    CliRunner has swapped that in, and ``result.output`` mixes the streams.
    The export warning starts with the year (``2026/...``). ``json.loads``
    accepts that as a number and rejects the rest. Stdout stays the document.
    """
    import json
    import logging

    import mlflow  # noqa: F401 — installs the stderr handler the exporter uses
    from click.testing import CliRunner

    from apx_agent import _doctor
    from apx_agent.cli import main as cli

    real = _doctor.run_checks

    def warn_then_check(*args: Any, **kwargs: Any) -> Any:
        logging.getLogger("mlflow.tracing.export.mlflow_v3").warning(
            "Failed to send trace to MLflow backend: Experiment 0 does not exist."
        )
        return real(*args, **kwargs)

    monkeypatch.setattr(_doctor, "run_checks", warn_then_check)
    root = _project(tmp_path, "jsonnoise", LLM_AGENT.format(name="jsonnoise"))
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, ["doctor", "--offline", "--json", "--durable"])
    with pytest.raises(json.JSONDecodeError, match=r"Extra data: line 1 column 5 \(char 4\)"):
        json.loads(result.output)
    assert "Failed to send trace to MLflow backend" in result.stderr
    payload = json.loads(result.stdout)
    names = [c["name"] for c in payload["Durable readiness"]]
    assert names[:5] == ["Config", "Compile", "Startup", "Request", "Deploy"]


DELEGATE_AGENT = (
    "from apx_agent import LlmAgent\n"
    "from apx_agent._agent_tool import remote_agent_tool\n"
    "peer = remote_agent_tool('https://apx-doctor-peer.invalid', name='ask_peer', description='Ask the peer.')\n"
    "agent = LlmAgent(name='{name}', tools=[peer])\n"
)


def test_good_project_passes_stages_0_to_3(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "good", DELEGATE_AGENT.format(name="good"))
    checks = _by_name(check_durable_readiness(root))
    for stage in ("Config", "Compile", "Startup", "Request"):
        assert checks[stage].status is Status.OK, (stage, checks[stage].detail)
    assert "forwards caller token" in checks["Request"].detail
    assert "local inside an App forwards none" in checks["Request"].detail
    assert "DATABRICKS_APP_NAME" not in os.environ


def test_mcp_mount_goes_live_on_durable(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    entry = (
        "from apx_agent import mount_mcp_endpoints\n"
        "from apx_agent._serve import create_app\n"
        "from agent import agent\n"
        "app = create_app()\n"
        "mount_mcp_endpoints(app, agent)\n"
    )
    root = _project(tmp_path, "mcpproj", LLM_AGENT.format(name="mcpproj"), extra_files={"app.py": entry})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.OK, checks["Startup"].detail
    assert "/mcp live" in checks["Startup"].detail


def test_startup_exception_is_a_startup_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("lifespan exploded")

    monkeypatch.setattr("apx_agent._runtime_targets.compile_agent", explode)
    root = _project(tmp_path, "boom", LLM_AGENT.format(name="boom"))
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.FAIL
    assert "lifespan exploded" in checks["Startup"].detail
    assert checks["Request"].detail == "blocked by Startup"


def test_declared_sub_agent_card_fetch_is_refused_offline(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    agent_py = "from apx_agent import LlmAgent\nagent = LlmAgent(name='orch', sub_agents=['https://elsewhere.example.com'])\n"
    checks = _by_name(check_durable_readiness(_project(tmp_path, "orch", agent_py)))
    assert checks["Startup"].status is Status.OK, checks["Startup"].detail


def test_saved_invocation_error_is_a_request_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _doctor_durable
    from apx_agent._doctor_durable import check_durable_readiness

    real = _doctor_durable._stage_request

    class _Missing:
        def __init__(self, client: Any) -> None:
            self._client = client

        def post(self, *args: Any, **kwargs: Any) -> Any:
            return self._client.post(*args, **kwargs)

        def get(self, *args: Any, **kwargs: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(status_code=404, text="not found")

    def wrapped(loaded: Any, started: Any, harness: Any) -> Any:
        started.client = _Missing(started.client)
        return real(loaded, started, harness)

    monkeypatch.setattr(_doctor_durable, "_stage_request", wrapped)
    root = _project(tmp_path, "gone", DELEGATE_AGENT.format(name="gone"))
    request = _by_name(check_durable_readiness(root))["Request"]
    assert request.status is Status.FAIL
    assert "404" in request.detail


def test_entrypoint_syntax_error_is_a_startup_fail(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "badapp", LLM_AGENT.format(name="badapp"), extra_files={"app.py": "def (:\n"})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.FAIL
    assert "SyntaxError" in checks["Startup"].detail
    assert checks["Request"].status is Status.SKIP


@pytest.mark.parametrize("bundle", ["", "resources:\n  apps:\n    a:\n      config:\n        command: app:app\n"])
def test_odd_databricks_yml_does_not_crash(tmp_path: Path, bundle: str) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "odd", LLM_AGENT.format(name="odd"), extra_files={"databricks.yml": bundle})
    assert _by_name(check_durable_readiness(root))["Startup"].status is Status.OK


def test_wrong_forward_decision_fails_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _resources, _runtime_targets
    from apx_agent._doctor_durable import check_durable_readiness

    real_compile = _runtime_targets.compile_agent

    def compile_blind_to_delegates(*args: Any, **kwargs: Any) -> Any:
        # Simulates durable's has_delegates (hence forward) going wrong: while the
        # handlers compile, the agent appears to have no delegating tools.
        with monkeypatch.context() as m:
            m.setattr(_resources, "_iter_tool_fns", lambda agent: [])
            return real_compile(*args, **kwargs)

    monkeypatch.setattr(_runtime_targets, "compile_agent", compile_blind_to_delegates)
    root = _project(tmp_path, "nofwd", DELEGATE_AGENT.format(name="nofwd"))
    request = _by_name(check_durable_readiness(root))["Request"]
    assert request.status is Status.FAIL
    assert "request-user resolver" in request.detail


def test_isolation_leaves_no_mlflow_db_or_error_noise(tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    from mlflow.tracing.provider import is_tracing_enabled

    from apx_agent._doctor_durable import check_durable_readiness

    here = tmp_path / "cwd"
    here.mkdir()
    monkeypatch.chdir(here)
    before = is_tracing_enabled()
    root = _project(tmp_path, "quiet", DELEGATE_AGENT.format(name="quiet"))
    with caplog.at_level(logging.WARNING):
        checks = _by_name(check_durable_readiness(root))
    assert checks["Request"].status is Status.OK, checks["Request"].detail
    assert not list(here.rglob("mlflow.db")) and not list(root.rglob("mlflow.db"))
    assert not [r for r in caplog.records if "mlflow" in r.name.lower() and r.levelno >= logging.WARNING]
    assert is_tracing_enabled() is before


BUNDLE = """\
bundle:
  name: {app}
resources:
  apps:
    {app}:
      name: {app}
{extra}      source_code_path: ./.build
"""


def _bundle_project(tmp_path: Path, name: str, app: str, extra: str) -> Path:
    root = _project(tmp_path, name, LLM_AGENT.format(name=name))
    (root / "databricks.yml").write_text(BUNDLE.format(app=app, extra=extra))
    return root


SPACE_APP = (
    "      space: app-space\n"
    "      config:\n"
    "        command: [python, -m, app]\n"
    "        env:\n"
    "          - name: APX_APPS_HOST\n"
    "            value: agentbricks\n"
)


def _space_project(tmp_path: Path, name: str, app: str, extra: str) -> Path:
    root = _bundle_project(tmp_path, name, app, extra)
    pyproject = root / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + 'space = "app-space"\n')
    return root


def test_space_deploy_allows_mcp_name(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_space_project(tmp_path, "mcpspace", "mcp-thing", SPACE_APP)))
    assert checks["Deploy"].status is Status.OK, checks["Deploy"].detail
    assert "App Space" in checks["Deploy"].detail
    assert "mcp-thing" in checks["Deploy"].detail


def test_space_deploy_rejects_own_scopes(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    extra = SPACE_APP + "      user_api_scopes: [sql]\n"
    checks = _by_name(check_durable_readiness(_space_project(tmp_path, "mcpscopes", "mcp-thing2", extra)))
    assert checks["Deploy"].status is Status.FAIL
    assert "inherited" in checks["Deploy"].detail


def test_no_bundle_skips_deploy(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "nobundle", LLM_AGENT.format(name="nobundle"))))
    assert checks["Deploy"].status is Status.SKIP
    assert "generates its own bundle" in checks["Deploy"].detail


def test_clean_bundle_passes_deploy(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_bundle_project(tmp_path, "okbundle", "agent-bricks-ok", "")))
    assert checks["Deploy"].status is Status.OK


@pytest.mark.parametrize(("app", "extra", "needle"), [
    ("mcp-thing", "", "agent-bricks-"),
    ("agent-bricks-thing", "      description: x\n", "description"),
    ("agent-bricks-thing2", "      config:\n        env:\n          - name: MLFLOW_EXPERIMENT_ID\n            value: '1'\n", "MLFLOW_EXPERIMENT_ID"),
])
def test_deploy_preflight_rejections(tmp_path: Path, app: str, extra: str, needle: str) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_bundle_project(tmp_path, app.replace("-", "_"), app, extra)))
    assert checks["Deploy"].status is Status.FAIL
    assert needle in checks["Deploy"].detail


def test_custom_surface_warns_remount(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    entry = (
        "from fastapi import APIRouter\n"
        "from fastapi.middleware.cors import CORSMiddleware\n"
        "from apx_agent import create_app\n"
        "from agent import agent\n"
        "router = APIRouter()\n"
        "app = create_app(agent)\n"
        "app.include_router(router)\n"
        "app.add_middleware(CORSMiddleware, allow_origins=['*'])\n"
    )
    root = _project(tmp_path, "custom", LLM_AGENT.format(name="custom"), extra_files={"app.py": entry})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Re-mount"].status is Status.WARN
    assert "include_router(router)" in checks["Re-mount"].detail
    assert "add_middleware(CORSMiddleware)" in checks["Re-mount"].detail


def test_entrypoint_surface_empty_without_entrypoint(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import _entrypoint_surface

    root = _project(tmp_path, "noapp", LLM_AGENT.format(name="noapp"))
    assert _entrypoint_surface(root) == []


def test_entrypoint_surface_lets_parse_errors_propagate(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import _entrypoint_surface

    root = _project(
        tmp_path, "broken", LLM_AGENT.format(name="broken"), extra_files={"app.py": "def (:\n"}
    )
    with pytest.raises(SyntaxError):
        _entrypoint_surface(root)


def test_entrypoint_surface_keeps_single_walk_order(tmp_path: Path) -> None:
    """Surface calls and route decorators stay in the pre-#1777 single-walk order.

    ``ast.walk`` is breadth-first: module-level ``FunctionDef`` nodes come
    before the ``Call`` children of expression statements, so this order is
    neither the source order nor the surface-calls-first order #1777
    briefly produced."""
    from apx_agent._doctor_durable import _entrypoint_surface

    entry = (
        "from fastapi import APIRouter, FastAPI\n"
        "from fastapi.middleware.cors import CORSMiddleware\n"
        "app = FastAPI()\n"
        "router = APIRouter()\n"
        "@app.get('/health')\n"
        "def health():\n"
        "    return {'ok': True}\n"
        "app.include_router(router)\n"
        "@app.post('/items')\n"
        "def create_item():\n"
        "    return {}\n"
        "app.add_middleware(CORSMiddleware, allow_origins=['*'])\n"
    )
    root = _project(tmp_path, "ordered", LLM_AGENT.format(name="ordered"), extra_files={"app.py": entry})
    assert _entrypoint_surface(root) == [
        "@app.get health",
        "@app.post create_item",
        "include_router(router)",
        "add_middleware(CORSMiddleware)",
    ]


def test_non_managed_session_warns_history(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    agent_py = "from apx_agent import LlmAgent\nagent = LlmAgent(name='hist', tools=[], memory={'type': 'inmemory'})\n"
    root = _project(tmp_path, "hist", agent_py)
    checks = _by_name(check_durable_readiness(root))
    assert checks["History"].status is Status.WARN
    assert "inmemory" in checks["History"].detail


def test_advisories_run_when_config_fails(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "cfgfail", "raise RuntimeError('boom')\n", extra_files={"app.py": "def (:\n"})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Config"].status is Status.FAIL
    assert checks["Re-mount"].status is Status.WARN
    assert "could not scan entrypoint" in checks["Re-mount"].detail
    assert checks["History"].status is Status.SKIP


@pytest.mark.parametrize("bundle", ["", "bundle:\n  name: x\n", "resources:\n  apps: {}\n", "resources:\n  apps:\n"])
def test_malformed_bundle_is_a_clear_deploy_fail(tmp_path: Path, bundle: str) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "malformed", LLM_AGENT.format(name="malformed"), extra_files={"databricks.yml": bundle})
    deploy = _by_name(check_durable_readiness(root))["Deploy"]
    assert deploy.status is Status.FAIL
    assert deploy.detail == "databricks.yml has no resources.apps entry"


def test_delegate_agent_with_no_resolver_call_fails_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_agentkit.runtime.auth import RequestAuthContext

    from apx_agent._doctor_durable import check_durable_readiness

    # With no request-user client, durable skips building headers entirely: the
    # agent has a delegate but the resolver is never installed.
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, kind: None)
    root = _project(tmp_path, "noresolver", DELEGATE_AGENT.format(name="noresolver"))
    request = _by_name(check_durable_readiness(root))["Request"]
    assert request.status is Status.FAIL
    assert "no call" in request.detail


def test_delegate_less_agent_request_ok_without_resolver_call(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "nodelegate", LLM_AGENT.format(name="nodelegate"))
    request = _by_name(check_durable_readiness(root))["Request"]
    assert request.status is Status.OK
    assert "0 delegate(s)" in request.detail


# --- final review wave -------------------------------------------------------


def test_preimported_agentkit_clients_are_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    import databricks.sdk

    from apx_agent._doctor_durable import check_durable_readiness

    # Both bind WorkspaceClient by name at import; pre-importing captures the REAL class.
    for name in ("databricks_agentkit.runtime.workspace", "databricks_agentkit.runtime.mcp_auth"):
        importlib.import_module(name)

    def no_real_client(self: Any, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("a real databricks.sdk.WorkspaceClient was constructed")

    monkeypatch.setattr(databricks.sdk.WorkspaceClient, "__init__", no_real_client)
    checks = _by_name(check_durable_readiness(_project(tmp_path, "agentkit", DELEGATE_AGENT.format(name="agentkit"))))
    for stage in ("Config", "Compile", "Startup", "Request"):
        assert checks[stage].status is Status.OK, (stage, checks[stage].detail)


def test_no_module_keeps_a_fake_after_the_run(tmp_path: Path) -> None:
    from apx_agent import _doctor_durable
    from apx_agent._doctor_durable import check_durable_readiness

    # A module first imported during the run (not a project file, so it is not
    # unloaded) binds both fakes by name, as `from X import Name` would.
    agent_py = (
        "import sys, types\n"
        "from databricks.sdk import WorkspaceClient\n"
        "from apx_agent._defaults import _make_workspace_client\n"
        "probe = types.ModuleType('apx_doctor_leak_probe')\n"
        "probe.WorkspaceClient = WorkspaceClient\n"
        "probe.make = _make_workspace_client\n"
        "sys.modules['apx_doctor_leak_probe'] = probe\n"
        + LLM_AGENT.format(name="leak")
    )
    try:
        check_durable_readiness(_project(tmp_path, "leak", agent_py))
        leaked = [f"{name}.{attr}" for name, module in list(sys.modules.items()) if name != _doctor_durable.__name__
                  for attr, value in list(vars(module).items())
                  if value is _doctor_durable._FakeWorkspaceClient or value is _doctor_durable._fake_make_client]
        assert leaked == []
        import databricks.sdk

        assert sys.modules["apx_doctor_leak_probe"].WorkspaceClient is databricks.sdk.WorkspaceClient
    finally:
        sys.modules.pop("apx_doctor_leak_probe", None)


@pytest.mark.parametrize(("call", "needle"), [
    ("import requests\nrequests.get('https://example.com', timeout=5)\n", "outbound network refused"),
    ("import socket\nsocket.create_connection(('example.com', 443), timeout=5)\n", "outbound network refused"),
    ("import socket\nsocket.socket().connect(('93.184.215.14', 443))\n", "outbound network refused"),
    ("import urllib.request\nurllib.request.urlopen('http://example.com', timeout=5)\n", "outbound network refused"),
])
def test_outbound_network_is_refused_at_the_socket(tmp_path: Path, call: str, needle: str) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "sock", call + LLM_AGENT.format(name="sock"))))
    assert checks["Config"].status is Status.FAIL
    assert needle in checks["Config"].detail, checks["Config"].detail


def test_socket_guard_is_restored(tmp_path: Path) -> None:
    import socket

    from apx_agent._doctor_durable import check_durable_readiness

    before = (socket.create_connection, socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex,
              sys.dont_write_bytecode)
    check_durable_readiness(_project(tmp_path, "sockrestore", LLM_AGENT.format(name="sockrestore")))
    assert (socket.create_connection, socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex,
            sys.dont_write_bytecode) == before


def test_good_path_isolation(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "goodiso", DELEGATE_AGENT.format(name="goodiso"), extra_files={"helper.py": "X = 1\n"})
    env, cwd, path, files = dict(os.environ), Path.cwd(), list(sys.path), _snapshot(root)
    checks = _by_name(check_durable_readiness(root))
    assert checks["Request"].status is Status.OK, checks["Request"].detail
    assert dict(os.environ) == env
    assert Path.cwd() == cwd
    assert sys.path == path
    assert _snapshot(root) == files
    assert not (root / "__pycache__").exists()


def test_local_forward_regression_fails_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _durable_agent
    from apx_agent._doctor_durable import check_durable_readiness

    # Revert durable's local verdict: forward whenever there are delegates.
    _mutate(monkeypatch, _durable_agent, "compile_durable_handlers",
            "forward = has_delegates and (not auth._local or not os.environ.get(\"DATABRICKS_APP_NAME\"))",
            "forward = has_delegates")
    request = _by_name(check_durable_readiness(_project(tmp_path, "localfwd", DELEGATE_AGENT.format(name="localfwd"))))["Request"]
    assert request.status is Status.FAIL
    assert "durable would forward credentials from a local context" in request.detail


def test_persisted_sentinel_fails_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from apx_agent import _doctor_durable
    from apx_agent._doctor_durable import SENTINEL, check_durable_readiness

    real = _doctor_durable._stage_request

    class _Echo:
        def __init__(self, client: Any) -> None:
            self._client = client

        def post(self, *args: Any, **kwargs: Any) -> Any:
            return self._client.post(*args, **kwargs)

        def get(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(status_code=200, text=f'{{"output": "{SENTINEL}"}}')

    def wrapped(loaded: Any, started: Any, harness: Any) -> Any:
        started.client = _Echo(started.client)
        return real(loaded, started, harness)

    monkeypatch.setattr(_doctor_durable, "_stage_request", wrapped)
    request = _by_name(check_durable_readiness(_project(tmp_path, "leaky", DELEGATE_AGENT.format(name="leaky"))))["Request"]
    assert request.status is Status.FAIL
    assert "persisted" in request.detail


ROUTER_AGENT = (
    "from apx_agent import KeywordRouter, LlmAgent\n"
    "leaf = LlmAgent(name='leaf', tools=[])\n"
    "agent = KeywordRouter(branches=[('go', leaf, ['go'])], default=leaf)\n"
)


def test_composite_agent_passes_compile(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "router", ROUTER_AGENT)))
    assert checks["Compile"].status is Status.OK, checks["Compile"].detail


def test_composite_managed_session_regression_fails_compile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _runtime_targets
    from apx_agent._doctor_durable import check_durable_readiness

    # Revert the composite-agent fix: the auto-attached managed session binds to any agent.
    _mutate(monkeypatch, _runtime_targets, "inspect_target",
            'effective_session = session if isinstance(agent, (LlmAgent, GraphAgent)) or getattr(agent, "_session_keys", ()) else None',
            "effective_session = session")
    checks = _by_name(check_durable_readiness(_project(tmp_path, "router2", ROUTER_AGENT)))
    assert checks["Compile"].status is Status.FAIL
    assert "session_store currently requires LlmAgent" in checks["Compile"].detail


def test_mcp_lifecycle_never_started_fails_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _wiring
    from apx_agent._doctor_durable import check_durable_readiness

    # Regression: the mount's startup is never chained into the host lifespan.
    monkeypatch.setattr(_wiring, "_chain_lifespan", lambda app, startup, shutdown=None: None)
    entry = (
        "from apx_agent import mount_mcp_endpoints\n"
        "from apx_agent._serve import create_app\n"
        "from agent import agent\n"
        "app = create_app()\n"
        "mount_mcp_endpoints(app, agent)\n"
    )
    root = _project(tmp_path, "mcpdead", LLM_AGENT.format(name="mcpdead"), extra_files={"app.py": entry})
    startup = _by_name(check_durable_readiness(root))["Startup"]
    assert startup.status is Status.FAIL
    assert startup.detail == "/mcp mounted but its lifecycle never started (stays 503)"


def test_lifespan_shutdown_error_is_a_startup_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _runtime_targets, _wiring
    from apx_agent._doctor_durable import check_durable_readiness

    real_compile = _runtime_targets.compile_agent

    async def started() -> None:
        return None

    async def explode() -> None:
        raise RuntimeError("shutdown exploded")

    def compile_with_bad_shutdown(*args: Any, **kwargs: Any) -> Any:
        app = real_compile(*args, **kwargs)
        _wiring._chain_lifespan(app, started, explode)
        return app

    monkeypatch.setattr(_runtime_targets, "compile_agent", compile_with_bad_shutdown)
    checks = _by_name(check_durable_readiness(_project(tmp_path, "badexit", LLM_AGENT.format(name="badexit"))))
    assert checks["Startup"].status is Status.FAIL
    assert checks["Startup"].detail == "lifespan shutdown failed: RuntimeError: shutdown exploded"
    assert checks["Request"].detail == "blocked by Startup"
    assert {"Re-mount", "History"} <= set(checks)


def test_missing_agent_module_has_native_import_hint(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "nomodule", "")
    (root / "agent.py").unlink()
    (root / "my_agent.py").write_text(LLM_AGENT.format(name="nomodule"))
    config = _by_name(check_durable_readiness(root))["Config"]
    assert config.status is Status.FAIL
    assert config.fix is not None
    assert "agent:agent" in config.fix
    assert "agent.py" in config.fix


def test_project_without_agent_never_uses_a_stale_agent_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    from apx_agent._doctor_durable import check_durable_readiness

    stale = types.ModuleType("agent")
    stale.agent = "stale"
    monkeypatch.setitem(sys.modules, "agent", stale)
    root = _project(tmp_path, "noagent", "")
    (root / "agent.py").unlink()
    config = _by_name(check_durable_readiness(root))["Config"]
    assert config.status is Status.FAIL
    assert sys.modules["agent"] is stale


def test_agent_found_outside_the_project_is_a_config_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "agent.py").write_text(LLM_AGENT.format(name="elsewhere"))
    monkeypatch.syspath_prepend(str(elsewhere))
    root = _project(tmp_path, "noagent2", "")
    (root / "agent.py").unlink()
    config = _by_name(check_durable_readiness(root))["Config"]
    assert config.status is Status.FAIL
    assert "outside the project" in config.detail


def test_stale_agent_module_from_elsewhere_is_shadowed_and_restored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    from apx_agent._doctor_durable import check_durable_readiness

    # Another project's `agent` already imported in this process (e.g. an earlier tool run).
    stale = types.ModuleType("agent")
    stale.agent = "stale"
    monkeypatch.setitem(sys.modules, "agent", stale)
    checks = _by_name(check_durable_readiness(_project(tmp_path, "fresh", LLM_AGENT.format(name="fresh"))))
    assert checks["Config"].status is Status.OK, checks["Config"].detail
    assert "(LlmAgent fresh)" in checks["Config"].detail  # the project's agent, not the stale string
    assert sys.modules["agent"] is stale


_TOML_BASE = ('schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n\n'
              '[auth.user]\nrequired = true\nadditional_api_scopes = ["ai-gateway"]\n')
_GENIE = ('\n[[tools]]\nid = "sales"\nauth = "user"\n'
          'source = {kind = "genie_agent", space_id = "01ef0123456789abcdef0123456789ab"}\n')
_PLATFORM_AGENT = ("from apx_agent import LlmAgent, platform_tools\n"
                   "agent = LlmAgent(name='{name}', tools=[*platform_tools({ids})])\n")


def test_platform_tools_agent_starts(tmp_path: Path) -> None:
    """Startup compiles against the project's agent.toml (live: it passed None)."""
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "genie", _PLATFORM_AGENT.format(name="genie", ids="'sales'"),
                    extra_files={"agent.toml": _TOML_BASE + _GENIE})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.OK, checks["Startup"].detail


def test_undeclared_platform_tool_still_fails_startup(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "typo", _PLATFORM_AGENT.format(name="typo", ids="'nope'"),
                    extra_files={"agent.toml": _TOML_BASE + _GENIE})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.FAIL
    assert "nope" in checks["Startup"].detail


def test_app_mcp_platform_tools_are_not_probed_offline(tmp_path: Path) -> None:
    """App-auth MCP tools load over the network at startup; doctor refuses outbound
    HTTP, which is not-probed, not a Startup failure."""
    from apx_agent._doctor_durable import check_durable_readiness

    app_mcp = '\n[[tools]]\nid = "crm"\nauth = "app"\nsource = {kind = "mcp", service = "system.ai.crm"}\n'
    root = _project(tmp_path, "crm", _PLATFORM_AGENT.format(name="crm", ids="'crm'"),
                    extra_files={"agent.toml": _TOML_BASE + app_mcp})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.OK, checks["Startup"].detail
    assert "platform MCP tools not probed offline" in checks["Startup"].detail


def test_genie_materialization_failure_still_fails_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline allowance covers only app-auth MCP ids; anything else stays a FAIL."""
    from apx_agent._doctor_durable import check_durable_readiness

    def broken(**kwargs: Any) -> Any:
        raise RuntimeError("genie build broke")

    monkeypatch.setattr("databricks_agentkit.langgraph.genie.genie_tools", broken)
    root = _project(tmp_path, "gb", _PLATFORM_AGENT.format(name="gb", ids="'sales'"),
                    extra_files={"agent.toml": _TOML_BASE + _GENIE})
    checks = _by_name(check_durable_readiness(root))
    assert checks["Startup"].status is Status.FAIL
    assert "genie build broke" in checks["Startup"].detail


def test_isolation_owns_agentkits_bound_workspace_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that patched databricks.sdk.WorkspaceClient while AgentKit's workspace module
    first imported leaves that module holding the fake by name; doctor must still isolate it."""
    from types import SimpleNamespace

    import databricks_agentkit.runtime.workspace as agentkit_workspace

    from apx_agent._doctor_durable import check_durable_readiness

    monkeypatch.setattr(agentkit_workspace, "WorkspaceClient", lambda *a, **k: SimpleNamespace())
    root = _project(tmp_path, "stalebind", DELEGATE_AGENT.format(name="stalebind"))
    request = _by_name(check_durable_readiness(root))["Request"]
    assert request.status is Status.OK, request.detail


def test_another_projects_agent_on_sys_path_never_stands_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A directory left on sys.path (another project, a leaked test path) must not satisfy `import agent`.
    from apx_agent._doctor_durable import check_durable_readiness

    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "agent.py").write_text(  # its own target conflicts, which used to fail before the origin check
        "from apx_agent import LlmAgent\nagent = LlmAgent(name='stray', tools=[], target='responses_agent')\n")
    monkeypatch.syspath_prepend(str(stray))
    root = _project(tmp_path, "nomodule", "")
    (root / "agent.py").unlink()
    (root / "my_agent.py").write_text(LLM_AGENT.format(name="nomodule"))
    config = _by_name(check_durable_readiness(root))["Config"]
    assert config.status is Status.FAIL
    assert config.fix is not None and "agent.py" in config.fix, config


def test_static_model_conflict_names_agent_py_not_pyproject(tmp_path):
    # The static read supplied `model`; blaming pyproject.toml sends the user to a file that doesn't set it.
    from apx_agent._doctor_durable import effective_config_isolated
    from apx_agent._settings import SettingsConflict

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\n\n[tool.apx.deploy]\nname = "p"\n')
    (tmp_path / "agent.py").write_text(
        "from apx_agent import LlmAgent\n"
        "agent = LlmAgent(name='p', tools=[], model='databricks-a')\n"
        "if True:\n    agent.configure(model='databricks-b')\n")
    with pytest.raises(SettingsConflict) as caught:
        effective_config_isolated(tmp_path)
    assert "pyproject.toml" not in str(caught.value)
    assert "a literal in agent.py sets 'databricks-a'" in str(caught.value)


def test_durable_readiness_static_model_conflict_names_agent_py(tmp_path):
    # doctor --durable re-validates the fields itself; it must keep their agent.py provenance.
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "p", "from apx_agent import LlmAgent\n"
                    "agent = LlmAgent(name='p', tools=[], model='databricks-a')\n"
                    "if True:\n    agent.configure(model='databricks-b')\n")
    detail = _by_name(check_durable_readiness(root))["Config"].detail
    assert "a literal in agent.py sets 'databricks-a'" in detail and "pyproject.toml" not in detail


# #1048: doctor validates the App that `agents deploy` deploys. With a databricks.yml that is
# _resolve_app_name's answer; [tool.apx.deploy] app_name names only an Apps API App (#986).
def test_bundle_deploy_ignores_apps_api_app_name(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _bundle_project(tmp_path, "named", "agent-bricks-named", "")
    (root / "pyproject.toml").write_text((root / "pyproject.toml").read_text() + 'app_name = "mcp-elsewhere"\n')
    deploy = _by_name(check_durable_readiness(root))["Deploy"]
    assert deploy.status is Status.OK, deploy.detail
    assert "agent-bricks-named" in deploy.detail


def test_bundle_without_a_name_uses_its_key(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _bundle_project(tmp_path, "keyed", "agent-bricks-keyed", "")
    yml = root / "databricks.yml"
    yml.write_text(yml.read_text().replace("      name: agent-bricks-keyed\n", ""))
    deploy = _by_name(check_durable_readiness(root))["Deploy"]
    assert deploy.status is Status.OK, deploy.detail
    assert "agent-bricks-keyed" in deploy.detail


def test_bundle_with_two_apps_fails_like_deploy(tmp_path: Path) -> None:
    from apx_agent._doctor_durable import check_durable_readiness

    root = _bundle_project(tmp_path, "twoapps", "agent-bricks-one", "")
    yml = root / "databricks.yml"
    yml.write_text(yml.read_text() + "    agent-bricks-two:\n      name: agent-bricks-two\n      source_code_path: ./.build\n")
    deploy = _by_name(check_durable_readiness(root))["Deploy"]
    assert deploy.status is Status.FAIL
    assert "multiple apps" in deploy.detail


_TYPED_SCHEMA = (
    "from pydantic import BaseModel, ConfigDict\n"
    "class Order(BaseModel):\n"
    "    model_config = ConfigDict(extra='forbid')\n"
    "    tenant: str\n"
)
TYPED_GRAPH_AGENT = _TYPED_SCHEMA + (
    "from langgraph.graph import END, START, MessagesState, StateGraph\n"
    "from apx_agent import GraphAgent\n"
    "def build(tools, checkpointer):\n"
    "    graph = StateGraph(MessagesState)\n"
    "    graph.add_node('noop', lambda state: {'messages': []})\n"
    "    graph.add_edge(START, 'noop'); graph.add_edge('noop', END)\n"
    "    return graph.compile(checkpointer=checkpointer)\n"
    "agent = GraphAgent(build=build, name='{name}', input_schema=Order, input=lambda data: {{}})\n"
)
TYPED_LLM_AGENT = _TYPED_SCHEMA + (
    "from apx_agent import LlmAgent\n"
    "agent = LlmAgent(name='{name}', tools=[], input_schema=Order, input_key='order')\n"
)


@pytest.mark.parametrize("source", [TYPED_GRAPH_AGENT, TYPED_LLM_AGENT], ids=["graph_agent", "llm_agent"])
def test_typed_input_agent_request_is_a_warning_not_a_failure(tmp_path: Path, source: str) -> None:
    """The offline probe has no real data part: doctor proves typed admission is enforced, and says
    the agent itself was not run, instead of failing a correctly-typed agent."""
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "typed", source.replace("{name}", "typed"))))

    assert checks["Request"].status is Status.WARN, checks["Request"].detail
    assert "typed input" in checks["Request"].detail
    assert "not run" in checks["Request"].detail
    assert "blocked by Request" not in checks["Deploy"].detail
    assert not [c for c in checks.values() if c.status is Status.FAIL]


def test_isolation_keeps_a_project_local_venv_and_sibling_paths(tmp_path: Path) -> None:
    # uv's default venv lives at <project>/.venv; unloading its packages (numpy)
    # on exit breaks the next re-import ("cannot load module more than once").
    from apx_agent._doctor_durable import _isolated

    project = tmp_path / "proj"
    site = project / ".venv" / "lib" / "python3" / "site-packages"
    sibling = tmp_path / "proj-venv"
    for d in (site, sibling):
        d.mkdir(parents=True)
    (site / "apx_t_venvpkg.py").write_text("")
    (sibling / "apx_t_siblingpkg.py").write_text("")
    (project / "apx_t_ownmod.py").write_text("")
    sys.path[:0] = [str(site), str(sibling)]
    try:
        with _isolated(project):
            import apx_t_ownmod  # noqa: F401
            import apx_t_siblingpkg  # noqa: F401
            import apx_t_venvpkg  # noqa: F401
        assert "apx_t_ownmod" not in sys.modules
        assert "apx_t_venvpkg" in sys.modules
        assert "apx_t_siblingpkg" in sys.modules
    finally:
        sys.path[:] = [p for p in sys.path if p not in (str(site), str(sibling))]
        for name in ("apx_t_ownmod", "apx_t_venvpkg", "apx_t_siblingpkg"):
            sys.modules.pop(name, None)


MODEL_GRAPH_AGENT = (
    "from langgraph.graph import END, START, MessagesState, StateGraph\n"
    "from apx_agent import GraphAgent\n"
    "def build(tools, checkpointer, model):\n"
    "    graph = StateGraph(MessagesState)\n"
    "    graph.add_node('chat', lambda state: {'messages': [model.invoke(state['messages'])]})\n"
    "    graph.add_edge(START, 'chat'); graph.add_edge('chat', END)\n"
    "    return graph.compile(checkpointer=checkpointer)\n"
    "agent = GraphAgent(build=build, name='{name}')\n"
)


ASYNC_MODEL_GRAPH_AGENT = MODEL_GRAPH_AGENT.replace(
    "    graph.add_node('chat', lambda state: {'messages': [model.invoke(state['messages'])]})\n",
    "    async def chat(state):\n"
    "        return {'messages': [await model.ainvoke(state['messages'])]}\n"
    "    graph.add_node('chat', chat)\n",
)


@pytest.mark.parametrize("source", [MODEL_GRAPH_AGENT, ASYNC_MODEL_GRAPH_AGENT], ids=["sync_node", "async_node"])
def test_untyped_graph_agent_using_the_apx_model_passes_the_request_probe(tmp_path: Path, source: str) -> None:
    """#1164: a messages-only graph that runs the model apx hands to build() is fully exercised
    offline, because that model is the one the doctor scripts. #1162: an `async def` node runs too."""
    from apx_agent._doctor_durable import check_durable_readiness

    assert source.count("async def") == (source is ASYNC_MODEL_GRAPH_AGENT)
    checks = _by_name(check_durable_readiness(_project(tmp_path, "modelgraph", source.replace("{name}", "modelgraph"))))

    assert checks["Request"].status is Status.OK, checks["Request"].detail
    assert "invocation ok" in checks["Request"].detail


CONTEXT_GRAPH_AGENT = (
    "from dataclasses import dataclass\n"
    "from langchain_core.messages import AIMessage\n"
    "from langgraph.graph import END, START, MessagesState, StateGraph\n"
    "from langgraph.runtime import Runtime\n"
    "from apx_agent import GraphAgent\n"
    "@dataclass\n"
    "class Ctx:\n"
    "    greeting: str = 'unset'\n"
    "def reply(state: MessagesState, runtime: Runtime[Ctx]):\n"
    "    if runtime.context is None or runtime.context.greeting != 'from-factory':\n"
    "        raise RuntimeError(f'runtime context not passed: {runtime.context!r}')\n"
    "    return {'messages': [AIMessage(content=runtime.context.greeting)]}\n"
    "def build(tools, checkpointer):\n"
    "    graph = StateGraph(MessagesState, context_schema=Ctx)\n"
    "    graph.add_node('reply', reply)\n"
    "    graph.add_edge(START, 'reply'); graph.add_edge('reply', END)\n"
    "    return graph.compile(checkpointer=checkpointer)\n"
    "agent = GraphAgent(build=build, name='{name}', context=lambda: Ctx(greeting='from-factory'))\n"
)


def test_graph_agent_context_factory_reaches_the_graph_runtime(tmp_path: Path) -> None:
    """#1163: a graph with a context_schema gets the GraphAgent's context= on every turn."""
    from apx_agent._doctor_durable import check_durable_readiness

    checks = _by_name(check_durable_readiness(_project(tmp_path, "ctxgraph", CONTEXT_GRAPH_AGENT.replace("{name}", "ctxgraph"))))

    assert checks["Request"].status is Status.OK, checks["Request"].detail


def test_graph_agent_context_must_be_callable() -> None:
    from apx_agent import GraphAgent

    with pytest.raises(TypeError, match="context="):
        GraphAgent(build=lambda tools, checkpointer: None, context="not callable")  # type: ignore[arg-type]


def test_deploy_row_fails_on_a_local_file_dependency(tmp_path: Path) -> None:
    """#1175: a green --check must not hide a dependency the App cannot install."""
    from apx_agent._doctor_durable import check_durable_readiness

    root = _project(tmp_path, "filedep", LLM_AGENT.format(name="filedep"))
    pyproject = root / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(
        '[project]\n', '[project]\ndependencies = ["apx-agent @ file:///Users/someone/apx-agent/python"]\n', 1))

    deploy = _by_name(check_durable_readiness(root))["Deploy"]

    assert deploy.status is Status.FAIL, deploy.detail
    assert "file:///Users/someone/apx-agent/python" in deploy.detail
    assert deploy.fix is not None and "[tool.uv.sources]" in deploy.fix
