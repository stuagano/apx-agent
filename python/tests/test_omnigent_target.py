"""Tests for the managed-Omnigent runtime target (spike).

Covers: the ``omnigent`` RuntimeTarget declaration, the capability report,
the custom-agent bundle emitter (config.yaml + runtime shim + workflow copy),
the ``apx agents deploy --target omnigent`` CLI wiring, and the example
workflow's pause/resume-on-approval replay semantics with InMemoryEngine.
"""
from __future__ import annotations

import py_compile
import tarfile
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from apx_agent import AgentConfig, LlmAgent
from apx_agent._policy import ApprovalRequired, ApprovalStore
from apx_agent._runtime_targets import (
    RuntimeRequirements,
    compile_agent,
    inspect_target,
)
from apx_agent.workflow import InMemoryEngine

pytestmark = pytest.mark.asyncio

_EXAMPLE_DIR = Path(__file__).parents[1] / "examples" / "omnigent-expense-approval"


def _load_example_workflow() -> Any:
    path = _EXAMPLE_DIR / "workflow.py"
    assert path.exists(), "omnigent-expense-approval example is missing workflow.py"
    spec = spec_from_file_location("omnigent_expense_approval_workflow", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- declaration + capability report ----------------------------------------


async def test_agent_config_accepts_omnigent_target() -> None:
    config = AgentConfig(name="spike", target="omnigent")
    assert config.target == "omnigent"


async def test_omnigent_capability_report() -> None:
    agent = LlmAgent(name="cap", tools=[], target="omnigent")
    report = inspect_target(agent, target="omnigent", config=AgentConfig(name="cap", target="omnigent"))
    caps = report.capabilities
    assert caps["sessions"].supported
    assert caps["approvals"].supported  # partial: elicitations; store stays in the shim
    assert "elicitation" in caps["approvals"].detail
    assert caps["recovery"].supported
    assert caps["streaming"].supported
    assert not caps["user_identity"].supported  # sessions run as the owner; no per-hop narrowing
    assert not caps["long_term_memory"].supported
    assert report.unsatisfied == []


async def test_omnigent_rejects_per_hop_identity() -> None:
    agent = LlmAgent(name="sub", tools=[], sub_agents=["https://peer.example/a2a"], target="omnigent")
    report = inspect_target(agent, target="omnigent")
    assert "user_identity" in report.unsatisfied
    with pytest.raises(ValueError, match="user_identity"):
        report.require_compatible()

    required = inspect_target(LlmAgent(name="r", tools=[]), target="omnigent",
                              requirements=RuntimeRequirements(user_identity=True))
    assert "user_identity" in required.unsatisfied


async def test_compile_agent_omnigent_points_at_bundle_deploy() -> None:
    agent = LlmAgent(name="c", tools=[], target="omnigent")
    with pytest.raises(ValueError, match="apx agents deploy --target omnigent"):
        compile_agent(agent, target="omnigent", model="m",
                      config=AgentConfig(name="c", target="omnigent", model="m"))


# --- bundle emitter ----------------------------------------------------------


def _agent() -> LlmAgent:
    return LlmAgent(
        name="spike",
        instructions="Run the expense-approval workflow.",
        tools=[],
        target="omnigent",
        model="m-x",
    )


def _workflow_source(tmp_path: Path) -> Path:
    src = tmp_path / "workflow.py"
    src.write_text("WORKFLOW_NAME = 'expense-approval'\n", encoding="utf-8")
    return src


async def test_emit_bundle_writes_config_shim_and_workflow(tmp_path: Path) -> None:
    from apx_agent._omnigent_target import emit_bundle

    src = _workflow_source(tmp_path)
    bundle = emit_bundle(_agent(), model="m-x", output_dir=tmp_path / "out", workflow_source=src)

    cfg = YAML(typ="safe").load(bundle.config_yaml.read_text(encoding="utf-8"))
    assert cfg["spec_version"] == 1
    assert cfg["name"] == "spike"
    assert "expense-approval workflow" in cfg["prompt"]
    assert cfg["executor"]["type"] == "omnigent"
    assert cfg["executor"]["model"] == "m-x"
    assert cfg["executor"]["config"]["harness"] == "claude"
    # No os_env by default: the managed host is already the Sandbox; asking
    # for a nested one fails session start (HarnessSandboxPreparationError).
    assert "os_env" not in cfg
    # The tool path is a stdio MCP server whose bootstrap embeds the shim and
    # workflow sources: managed uploads keep only config.yaml, and
    # server-side Python tool files are rejected from untrusted uploads.
    tool = cfg["tools"]["expense_workflow"]
    assert tool["type"] == "mcp"
    assert tool["command"] == "uv"
    args = tool["args"]
    assert args[:2] == ["run", "--with"]
    assert args[-2] == "python" or "python" in args
    bootstrap = args[-1]
    assert "-c" in args
    for wiring in ("FastMCP", "arun_workflow", "apx-agent>=0.7.7", "WORKFLOW_NAME",
                   "ApprovalRequired", "def run_expense_workflow"):
        assert wiring in bootstrap or wiring in " ".join(args), f"MCP bootstrap is missing {wiring!r}"
    compile(bootstrap, "mcp_bootstrap", "exec")  # the embedded payload is valid Python
    # Byte-exact round-trip: the sources embedded in the YAML parse back to
    # exactly the emitted files (a YAML line wrap once corrupted escapes).
    import ast

    loads = {
        node.args[0].value: ast.literal_eval(node.args[1])
        for node in ast.walk(ast.parse(bootstrap))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_load"
    }
    assert loads["workflow"] == bundle.workflow.read_text(encoding="utf-8")
    assert loads["runtime_shim"] == bundle.shim.read_text(encoding="utf-8")

    # The workflow rides the bundle byte-identical — replay semantics travel with it.
    assert bundle.workflow.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")

    shim = bundle.shim.read_text(encoding="utf-8")
    for wiring in ("ApprovalRequired", "DeltaEngine", "InMemoryEngine", "def run_workflow",
                   "arun_workflow", "approve", "run_id", "build_gate"):
        assert wiring in shim, f"shim is missing {wiring!r}"
    py_compile.compile(str(bundle.shim), doraise=True)


async def test_emit_bundle_can_close_the_network(tmp_path: Path) -> None:
    from apx_agent._omnigent_target import emit_bundle

    bundle = emit_bundle(_agent(), model="m-x", output_dir=tmp_path / "out",
                         workflow_source=_workflow_source(tmp_path), allow_network=False)
    cfg = YAML(typ="safe").load(bundle.config_yaml.read_text(encoding="utf-8"))
    sandbox = cfg["os_env"]["sandbox"]
    assert sandbox["allow_network"] is False
    # write_paths are relative to the agent workspace (server-side validation).
    assert sandbox["write_paths"] == ["."]


async def test_emit_bundle_bakes_env_into_the_shim(tmp_path: Path) -> None:
    from apx_agent._omnigent_target import emit_bundle

    bundle = emit_bundle(_agent(), model="m-x", output_dir=tmp_path / "out",
                         workflow_source=_workflow_source(tmp_path),
                         env={"APX_OMNIGENT_TABLE_PREFIX": "cat.sch.expense"})
    shim = bundle.shim.read_text(encoding="utf-8")
    assert "'APX_OMNIGENT_TABLE_PREFIX': 'cat.sch.expense'" in shim
    py_compile.compile(str(bundle.shim), doraise=True)


async def test_bundle_tarball_carries_the_bundle_files(tmp_path: Path) -> None:
    from apx_agent._omnigent_target import bundle_tarball, emit_bundle

    bundle = emit_bundle(_agent(), model="m-x", output_dir=tmp_path / "out",
                         workflow_source=_workflow_source(tmp_path))
    tar_path = bundle_tarball(bundle)
    assert tar_path.exists() and tar_path.stat().st_size > 256
    with tarfile.open(tar_path) as tar:
        names = sorted(tar.getnames())
    assert names == ["config.yaml", "runtime_shim.py", "workflow.py"]


# --- CLI wiring --------------------------------------------------------------


def _write_project(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        "from apx_agent import Agent\n"
        "agent = Agent(name='cli-spike', instructions='Run the expense workflow.',\n"
        "              tools=[], target='omnigent', model='databricks-meta-llama-3-3-70b-instruct')\n",
        encoding="utf-8",
    )
    (tmp_path / "workflow.py").write_text("WORKFLOW_NAME = 'expense-approval'\n", encoding="utf-8")


async def test_cli_deploy_omnigent_emits_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent.cli import main

    _write_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "omnigent"])
    assert result.exit_code == 0, result.output
    out = tmp_path / ".build" / "omnigent"
    cfg = YAML(typ="safe").load((out / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["name"] == "cli-spike"
    # Explicit executor.model fails auth on managed Omnigent; the CLI omits it.
    assert "model" not in cfg["executor"]
    assert (out / "runtime_shim.py").exists()
    assert (out / "workflow.py").exists()
    tars = list(out.glob("*.tar.gz"))
    assert len(tars) == 1, f"expected one bundle tarball in {out}"


async def test_cli_deploy_omnigent_dry_run_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent.cli import main

    _write_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "omnigent", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "omnigent" in result.output
    assert not (tmp_path / ".build").exists()


async def test_cli_deploy_omnigent_requires_the_declaration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from apx_agent.cli import main

    _write_project(tmp_path)
    (tmp_path / "agent.py").write_text(
        "from apx_agent import Agent\nagent = Agent(name='plain', tools=[])\n", encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "omnigent"])
    assert result.exit_code != 0
    assert "target" in result.output and "omnigent" in result.output


# --- example workflow: pause on ASK, resume on approval, replay --------------


class _Calls:
    def __init__(self) -> None:
        self.fetch = 0
        self.post = 0

    async def fetch_expenses(self, employee: str) -> list[dict[str, Any]]:
        self.fetch += 1
        return [
            {"id": "e1", "amount": 42.0, "currency": "USD", "category": "travel"},
            {"id": "e2", "amount": 8.5, "currency": "USD", "category": "meals"},
        ]

    async def post_reimbursement(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.post += 1
        return {"receipt_id": "reimb-test", **payload}


def _workflow(module: Any, engine: InMemoryEngine, store: ApprovalStore, calls: _Calls) -> Any:
    return module.build_workflow(
        engine,
        module.build_gate(store),
        fetch_expenses=calls.fetch_expenses,
        post_reimbursement=calls.post_reimbursement,
    )


async def test_approval_pauses_then_resume_replays_without_side_effects() -> None:
    module = _load_example_workflow()
    engine, store, calls = InMemoryEngine(), ApprovalStore(), _Calls()
    wf = _workflow(module, engine, store, calls)

    with pytest.raises(ApprovalRequired) as caught:
        await wf.run("alice", run_id="r1")
    approval = caught.value.approval
    assert approval.tool_name == "post_reimbursement"

    snap = await engine.get_run("r1")
    assert snap is not None and snap.status == "paused"
    assert [s.step_key for s in snap.steps] == ["fetch_expenses", "summarize"]
    assert calls.post == 0  # the gated side effect never ran

    store.approve(approval.id, decided_by="stuart@example.com")
    rid = await wf.run("alice", run_id="r1")
    assert rid == "r1"
    # Replay: steps 1-2 came back from persistence; each handler ran exactly once overall.
    assert calls.fetch == 1 and calls.post == 1
    snap = await engine.get_run("r1")
    assert snap is not None and snap.status == "completed"
    assert [s.step_key for s in snap.steps] == list(module.STEP_KEYS)
    assert all(s.status == "completed" for s in snap.steps)
    assert snap.output["amount"] == 50.5

    # Re-opening the completed run replays clean: the gate does not re-ask and
    # no handler re-executes (consume-once approval, completed step replayed).
    await wf.run("alice", run_id="r1")
    assert calls.fetch == 1 and calls.post == 1


async def test_denial_cancels_the_run_without_posting() -> None:
    module = _load_example_workflow()
    engine, store, calls = InMemoryEngine(), ApprovalStore(), _Calls()
    wf = _workflow(module, engine, store, calls)

    with pytest.raises(ApprovalRequired) as caught:
        await wf.run("bob", run_id="r2")
    store.deny(caught.value.approval.id, decided_by="stuart@example.com")

    with pytest.raises(PermissionError, match="refused"):
        await wf.run("bob", run_id="r2")
    assert calls.fetch == 1 and calls.post == 0
    snap = await engine.get_run("r2")
    assert snap is not None and snap.status == "cancelled"
    assert [s.step_key for s in snap.steps] == ["fetch_expenses", "summarize"]


async def test_second_run_for_the_same_employee_asks_again() -> None:
    # Consume-once: a fresh run (new run_id) must collect a fresh approval.
    module = _load_example_workflow()
    engine, store, calls = InMemoryEngine(), ApprovalStore(), _Calls()
    wf = _workflow(module, engine, store, calls)

    with pytest.raises(ApprovalRequired) as first:
        await wf.run("carol", run_id="r3")
    store.approve(first.value.approval.id)
    await wf.run("carol", run_id="r3")

    with pytest.raises(ApprovalRequired):
        await wf.run("carol", run_id="r4")
    assert calls.fetch == 2 and calls.post == 1
