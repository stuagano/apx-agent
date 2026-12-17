"""Sandbox host launcher (#1418): fake SandboxClient throughout — no live calls."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from apx_agent import _sandbox_host as sh
from apx_agent.cli import main


# ---------------------------------------------------------------------------
# fake client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecCall:
    name: str
    cmd: str
    args: list[str]
    envs: dict[str, str] | None


@dataclass
class FakeRecord:
    state: str
    create_time: datetime


@dataclass(frozen=True)
class CreateCall:
    sandbox_id: str
    display_name: str
    inactivity_minutes: int | None


class FakeSandboxClient:
    """In-memory SandboxClient: records every call, scripts failures."""

    def __init__(self) -> None:
        self.sandboxes: dict[str, FakeRecord] = {}
        self.created: list[CreateCall] = []
        self.deleted: list[str] = []
        self.started: list[str] = []
        self.exec_calls: list[ExecCall] = []
        self.uploads: list[tuple[str, bytes, str]] = []
        self.forward_calls: list[tuple[str, int, int]] = []
        self.fail_on: tuple[str, ...] = ()
        self.ready = True

    def create(self, sandbox_id: str, *, display_name: str, inactivity_minutes: int | None) -> sh.SandboxInfo:
        name = f"sandboxes/{sandbox_id}"
        self.created.append(CreateCall(
            sandbox_id=sandbox_id, display_name=display_name,
            inactivity_minutes=inactivity_minutes))
        self.sandboxes[name] = FakeRecord(
            state="SANDBOX_STATE_RUNNING", create_time=datetime.now(timezone.utc))
        info = self.get(name)
        assert info is not None
        return info

    def get(self, name: str) -> sh.SandboxInfo | None:
        record = self.sandboxes.get(name)
        if record is None:
            return None
        return sh.SandboxInfo(name=name, state=record.state, create_time=record.create_time)

    def start(self, name: str) -> sh.SandboxInfo:
        self.started.append(name)
        self.sandboxes[name].state = "SANDBOX_STATE_RUNNING"
        info = self.get(name)
        assert info is not None
        return info

    def delete(self, name: str) -> None:
        self.deleted.append(name)
        self.sandboxes.pop(name, None)

    def exec(self, name: str, cmd: str, args: list[str], *,
             envs: dict[str, str] | None = None, timeout_s: int | None = None) -> sh.ExecResult:
        self.exec_calls.append(ExecCall(name=name, cmd=cmd, args=list(args), envs=envs))
        text = " ".join([cmd, *args])
        for marker in self.fail_on:
            if marker in text:
                return sh.ExecResult(1, "EXECUTE_COMMAND_STATUS_FAILED", "", f"boom: {marker}")
        if "pkill" in cmd:
            return sh.ExecResult(1, "EXECUTE_COMMAND_STATUS_COMPLETED", "", "")
        if "urlopen" in text and not self.ready:
            return sh.ExecResult(1, "EXECUTE_COMMAND_STATUS_COMPLETED", "", "connection refused")
        if "tail" in cmd:
            return sh.ExecResult(0, "EXECUTE_COMMAND_STATUS_COMPLETED", "server-log-tail", "")
        return sh.ExecResult(0, "EXECUTE_COMMAND_STATUS_COMPLETED", "", "")

    def upload(self, name: str, contents: bytes, path: str) -> None:
        self.uploads.append((name, contents, path))

    def forward(self, name: str, remote_port: int, *, local_port: int = 0) -> sh.ForwardHandle:
        self.forward_calls.append((name, remote_port, local_port))
        port = local_port if local_port else 54321
        return sh.ForwardHandle(url=f"http://127.0.0.1:{port}", local_port=port, close=lambda: None)

    # -- assertions ------------------------------------------------------

    def exec_texts(self) -> list[str]:
        return [" ".join([c.cmd, *c.args]) for c in self.exec_calls]

    def start_envs(self) -> dict[str, str]:
        for call in reversed(self.exec_calls):
            if "apx_agent._serve" in " ".join(call.args):
                assert call.envs is not None
                return call.envs
        raise AssertionError("no server start exec recorded")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Local launcher state goes under a throwaway home, never the real one."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    proj = tmp_path / "demo-agent"
    proj.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "demo-agent"\nversion = "0"\n')
    (proj / "agent.py").write_text(
        'from apx_agent import Agent\nagent = Agent(name="demo", target="durable_agent_server")\n')
    (proj / "tools.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    return proj


def _seed_state(project: Path, client: FakeSandboxClient, *, age_hours: float = 1.0,
                created_by_apx: bool = True) -> sh.LaunchedSandbox:
    """Record a launched sandbox locally and in the fake workspace."""
    name = f"sandboxes/apx-{project.name}-deadbeef"
    client.sandboxes[name] = FakeRecord(
        state="SANDBOX_STATE_RUNNING",
        create_time=datetime.now(timezone.utc) - timedelta(hours=age_hours))
    sh.save_state(project, sh.LaunchedSandbox(
        sandbox_name=name, sandbox_id=name.rsplit("/", 1)[-1], remote_port=14800,
        experiment=None, launched_at=datetime.now(timezone.utc).isoformat(),
        created_by_apx=created_by_apx))
    state = sh.load_state(project)
    assert state is not None
    return state


# ---------------------------------------------------------------------------
# up: create / reuse (criterion 1)
# ---------------------------------------------------------------------------


def test_up_creates_installs_starts_and_records_state(project: Path) -> None:
    client = FakeSandboxClient()
    result = sh.up(project, client=client, apx_version="0.7.7")

    assert result.created is True
    [created] = client.created
    assert created.sandbox_id.startswith(f"apx-{project.name}-")
    assert created.display_name == f"apx-agent:{project.name}"

    texts = client.exec_texts()
    assert any(t.startswith("uv venv") for t in texts)
    install = next(t for t in texts if t.startswith("uv pip install"))
    assert "apx-agent==0.7.7" in install
    assert "mlflow[databricks]>=3.14" in install
    assert sh.PROJECT_DIR in install  # the project's own dependencies install too

    uploaded_paths = {path for _, _, path in client.uploads}
    assert f"{sh.PROJECT_DIR}/pyproject.toml" in uploaded_paths
    assert f"{sh.PROJECT_DIR}/agent.py" in uploaded_paths
    assert f"{sh.PROJECT_DIR}/tools.py" in uploaded_paths

    envs = client.start_envs()
    assert envs["DATABRICKS_APP_PORT"] == "14800"
    assert any("urlopen" in t and "14800" in t for t in texts)  # readiness read-back

    state = sh.load_state(project)
    assert state is not None
    assert state.sandbox_name == result.sandbox.name
    assert state.created_by_apx is True
    assert state.remote_port == 14800


def test_up_reuses_running_sandbox_without_recreating(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client)
    result = sh.up(project, client=client, apx_version="0.7.7")

    assert result.created is False
    assert client.created == []
    assert result.sandbox.name == seeded.sandbox_name
    assert client.exec_texts()  # still converges: upload + install + start


def test_up_starts_a_stopped_sandbox(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client)
    client.sandboxes[seeded.sandbox_name].state = "SANDBOX_STATE_STOPPED"

    result = sh.up(project, client=client, apx_version="0.7.7")
    assert result.created is False
    assert client.started == [seeded.sandbox_name]


def test_up_refuses_a_sandbox_near_the_24h_cap(project: Path) -> None:
    client = FakeSandboxClient()
    _seed_state(project, client, age_hours=23)
    with pytest.raises(click.ClickException, match="restart"):
        sh.up(project, client=client, apx_version="0.7.7")
    assert client.deleted == []  # up never deletes


def test_up_clears_state_when_the_recorded_sandbox_is_gone(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client)
    client.sandboxes.clear()

    result = sh.up(project, client=client, apx_version="0.7.7")
    assert result.created is True
    state = sh.load_state(project)
    assert state is not None and state.sandbox_name != seeded.sandbox_name


def test_up_surfaces_install_failure_and_records_no_state(project: Path) -> None:
    client = FakeSandboxClient()
    client.fail_on = ("pip install",)
    with pytest.raises(click.ClickException, match="uv pip install"):
        sh.up(project, client=client, apx_version="0.7.7")
    assert sh.load_state(project) is None


def test_readiness_failure_reports_the_server_log_tail(project: Path) -> None:
    client = FakeSandboxClient()
    client.ready = False
    with pytest.raises(click.ClickException, match="server-log-tail"):
        sh.up(project, client=client, apx_version="0.7.7", ready_deadline_s=0)
    assert sh.load_state(project) is None


def test_up_adopts_an_orphaned_sandbox_from_an_interrupted_launch(project: Path) -> None:
    """A launch that died between create and save_state leaves no state file;
    up must adopt the deterministic-ID sandbox rather than fail on collision."""
    client = FakeSandboxClient()
    orphan = f"sandboxes/apx-{sh._project_key(project)}"
    client.sandboxes[orphan] = FakeRecord(
        state="SANDBOX_STATE_RUNNING", create_time=datetime.now(timezone.utc))

    result = sh.up(project, client=client, apx_version="0.7.7")
    assert result.created is False
    assert client.created == []
    state = sh.load_state(project)
    assert state is not None and state.sandbox_name == orphan


def test_server_start_backgrounds_without_holding_exec_pipes(project: Path) -> None:
    """Measured live (#1418): `A && B &` leaves a subshell holding the exec
    daemon's pipes open (sync call times out); `;` with every fd redirected
    returns as soon as the server is backgrounded."""
    client = FakeSandboxClient()
    sh.up(project, client=client, apx_version="0.7.7")
    start = next(c for c in client.exec_calls
                 if c.cmd == "/bin/bash" and "apx_agent._serve" in " ".join(c.args))
    script = start.args[-1]
    assert "&&" not in script
    assert "< /dev/null" in script
    assert script.rstrip().endswith("&")


def test_up_rejects_non_durable_projects(tmp_path: Path) -> None:
    proj = tmp_path / "legacy"
    proj.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "legacy"\nversion = "0"\n')
    (proj / "agent.py").write_text(
        'from apx_agent import Agent\nagent = Agent(name="legacy", target="responses_agent")\n')
    with pytest.raises(click.ClickException, match="durable_agent_server"):
        sh.up(proj, client=FakeSandboxClient(), apx_version="0.7.7")


# ---------------------------------------------------------------------------
# env / secrets / traces (criterion 4)
# ---------------------------------------------------------------------------


def test_env_pairs_reach_the_server_without_touching_disk(project: Path) -> None:
    secret = "sh-secret-value-123"
    scripts = project / "scripts"
    scripts.mkdir()
    (scripts / ".env").write_text(f"TOKEN={secret}\n")
    (scripts / "run.sh").write_text("#!/bin/sh\n")
    (project / ".env").write_text(f"TOKEN={secret}\n")  # outside the allowlist: never staged
    client = FakeSandboxClient()
    result = sh.up(
        project, client=client, apx_version="0.7.7",
        env_pairs=("EXPLICIT=set", "PASSTHROUGH"),
        environ={"PASSTHROUGH": secret})

    envs = client.start_envs()
    assert envs["EXPLICIT"] == "set"
    assert envs["PASSTHROUGH"] == secret
    assert result.skipped_secrets == [str(scripts / ".env")]
    uploaded_paths = {path for _, _, path in client.uploads}
    assert not any(path.endswith(".env") for path in uploaded_paths)
    assert all(secret not in contents.decode() for _, contents, _ in client.uploads)
    state_text = sh.state_path(project).read_text()
    assert secret not in state_text


def test_env_passthrough_requires_a_local_value(project: Path) -> None:
    with pytest.raises(click.ClickException, match="not set in the local environment"):
        sh.up(project, client=FakeSandboxClient(), apx_version="0.7.7",
              env_pairs=("MISSING",), environ={})


def test_env_cannot_override_the_serving_port(project: Path) -> None:
    with pytest.raises(click.ClickException, match="reserved"):
        sh.up(project, client=FakeSandboxClient(), apx_version="0.7.7",
              env_pairs=("DATABRICKS_APP_PORT=1",), environ={})


def test_experiment_sets_tracking_env_and_binds(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bound: list[tuple[str, sh.UcTraceDestination | None]] = []
    monkeypatch.setattr(sh, "ensure_experiment",
                        lambda *, experiment, uc: bound.append((experiment, uc)))
    client = FakeSandboxClient()
    sh.up(project, client=client, apx_version="0.7.7", experiment="/Users/user@example.com/sandbox")

    envs = client.start_envs()
    assert envs["MLFLOW_TRACKING_URI"] == "databricks"
    assert envs["MLFLOW_EXPERIMENT_NAME"] == "/Users/user@example.com/sandbox"
    assert bound == [("/Users/user@example.com/sandbox", None)]
    state = sh.load_state(project)
    assert state is not None and state.experiment == "/Users/user@example.com/sandbox"


def test_uc_destination_sets_warehouse_env_and_binds_with_location(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound: list[tuple[str, sh.UcTraceDestination | None]] = []
    monkeypatch.setattr(sh, "ensure_experiment",
                        lambda *, experiment, uc: bound.append((experiment, uc)))
    uc = sh.parse_uc_destination("main.tracing.apx_sandbox")
    client = FakeSandboxClient()
    sh.up(project, client=client, apx_version="0.7.7",
          experiment="/Users/user@example.com/sandbox", uc=uc, warehouse_id="wh-1")

    envs = client.start_envs()
    assert envs["MLFLOW_TRACING_SQL_WAREHOUSE_ID"] == "wh-1"
    assert bound == [("/Users/user@example.com/sandbox", uc)]


def test_uc_destination_requires_experiment_and_warehouse(project: Path) -> None:
    uc = sh.parse_uc_destination("main.tracing.apx_sandbox")
    with pytest.raises(click.ClickException, match="requires --experiment"):
        sh.up(project, client=FakeSandboxClient(), apx_version="0.7.7", uc=uc)
    with pytest.raises(click.ClickException, match="requires --warehouse-id"):
        sh.up(project, client=FakeSandboxClient(), apx_version="0.7.7",
              experiment="/Users/user@example.com/sandbox", uc=uc)


def test_parse_uc_destination_shape() -> None:
    with pytest.raises(click.ClickException):
        sh.parse_uc_destination("two.parts")
    assert sh.parse_uc_destination("a.b.c").table_prefix == "c"


# ---------------------------------------------------------------------------
# restart / down (criterion 5)
# ---------------------------------------------------------------------------


def test_restart_relaunches_in_the_same_sandbox(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client, age_hours=2)
    result = sh.restart(project, client=client, apx_version="0.7.7")

    assert result.created is False
    assert client.deleted == []
    assert result.sandbox.name == seeded.sandbox_name
    assert any("pkill" in t for t in client.exec_texts())


def test_restart_moves_to_a_fresh_sandbox_near_the_cap(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client, age_hours=23)
    result = sh.restart(project, client=client, apx_version="0.7.7")

    assert result.created is True
    assert client.deleted == [seeded.sandbox_name]  # state proved launcher ownership
    state = sh.load_state(project)
    assert state is not None and state.sandbox_name == result.sandbox.name != seeded.sandbox_name


def test_restart_recreates_a_sandbox_deleted_externally(project: Path) -> None:
    client = FakeSandboxClient()
    _seed_state(project, client)
    client.sandboxes.clear()
    result = sh.restart(project, client=client, apx_version="0.7.7")
    assert result.created is True
    assert client.deleted == []


def test_restart_requires_recorded_state(project: Path) -> None:
    with pytest.raises(click.ClickException, match="apx sandbox up"):
        sh.restart(project, client=FakeSandboxClient(), apx_version="0.7.7")


def test_down_deletes_only_the_recorded_sandbox(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client)
    client.sandboxes["sandboxes/someone-elses"] = FakeRecord(
        state="SANDBOX_STATE_RUNNING", create_time=datetime.now(timezone.utc))

    deleted = sh.down(project, client=client)
    assert deleted == seeded.sandbox_name
    assert client.deleted == [seeded.sandbox_name]
    assert "sandboxes/someone-elses" in client.sandboxes  # untouched
    assert sh.load_state(project) is None


def test_down_without_state_is_a_noop(project: Path) -> None:
    client = FakeSandboxClient()
    assert sh.down(project, client=client) is None
    assert client.deleted == []


def test_down_refuses_a_sandbox_the_launcher_did_not_create(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client, created_by_apx=False)
    with pytest.raises(click.ClickException, match="creator"):
        sh.down(project, client=client)
    assert seeded.sandbox_name in client.sandboxes  # never deleted


# ---------------------------------------------------------------------------
# status (24h cap reporting)
# ---------------------------------------------------------------------------


def test_status_reports_age_readiness_and_cap(project: Path) -> None:
    client = FakeSandboxClient()
    seeded = _seed_state(project, client, age_hours=23)
    result = sh.status(project, client=client)

    assert result is not None
    assert result.info is not None and result.info.running
    assert result.ready is True
    assert result.age is not None and result.age >= timedelta(hours=23)
    assert result.cap_remaining is not None and result.cap_remaining <= timedelta(hours=1)
    assert result.state.sandbox_name == seeded.sandbox_name


def test_status_without_state(project: Path) -> None:
    assert sh.status(project, client=FakeSandboxClient()) is None


# ---------------------------------------------------------------------------
# small units
# ---------------------------------------------------------------------------


def test_validate_remote_port() -> None:
    assert sh.validate_remote_port(14800) == 14800
    for bad in (9999, 70000, 10101, 18767, 19090):
        with pytest.raises(click.ClickException):
            sh.validate_remote_port(bad)


def test_default_apx_version(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata

    monkeypatch.setattr(importlib.metadata, "version", lambda dist: "0.7.7")
    assert sh.default_apx_version() == "0.7.7"
    monkeypatch.setattr(importlib.metadata, "version", lambda dist: "0.7.8.dev1+gabc123")
    with pytest.raises(click.ClickException, match="--apx-version"):
        sh.default_apx_version()


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


@pytest.fixture()
def cli_client(monkeypatch: pytest.MonkeyPatch) -> FakeSandboxClient:
    from apx_agent import cli as cli_mod

    client = FakeSandboxClient()
    monkeypatch.setattr(cli_mod, "_sandbox_client", lambda profile: client)
    # The experiment bind is a live mlflow call; the suite never makes one.
    monkeypatch.setattr(sh, "ensure_experiment", lambda *, experiment, uc: None)
    # The registry write is a live workspace call; record it instead (#1437).
    client.registry_calls = []
    monkeypatch.setattr(
        cli_mod, "_record_sandbox_preview",
        lambda action, **kw: client.registry_calls.append((action, kw)))
    return client


def test_cli_up_end_to_end(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, [
        "sandbox", "up", str(project), "--apx-version", "0.7.7",
        "--env", "TOKEN=abc", "--experiment", "/Users/user@example.com/sandbox",
        "--inactivity-timeout", "30"])
    assert result.exit_code == 0, result.output
    assert "server ready on sandbox port 14800" in result.output
    assert "owner-only" in result.output
    [created] = cli_client.created
    assert created.inactivity_minutes == 30
    assert cli_client.start_envs()["TOKEN"] == "abc"


def test_cli_up_rejects_a_reserved_port(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, ["sandbox", "up", str(project), "--port", "10101"])
    assert result.exit_code != 0
    assert "reserved" in result.output
    assert cli_client.created == []


def test_cli_forward_blocks_until_interrupt_and_closes(
    project: Path, cli_client: FakeSandboxClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = _seed_state(project, cli_client)
    closed: list[bool] = []
    monkeypatch.setattr(cli_client, "forward", lambda name, remote_port, *, local_port=0: sh.ForwardHandle(
        url="http://127.0.0.1:54321", local_port=54321, close=lambda: closed.append(True)))
    monkeypatch.setattr("time.sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt()))

    result = CliRunner().invoke(main, ["sandbox", "forward", str(project)])
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:54321" in result.output
    assert str(seeded.remote_port) in result.output
    assert closed == [True]


def test_cli_forward_requires_state(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, ["sandbox", "forward", str(project)])
    assert result.exit_code != 0
    assert "apx sandbox up" in result.output


def test_cli_status_and_down(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, ["sandbox", "status", str(project)])
    assert result.exit_code == 0
    assert "no sandbox recorded" in result.output

    _seed_state(project, cli_client, age_hours=23)
    result = CliRunner().invoke(main, ["sandbox", "status", str(project)])
    assert result.exit_code == 0, result.output
    assert "ready" in result.output
    assert "24h cap" in result.stderr

    result = CliRunner().invoke(main, ["sandbox", "down", str(project)])
    assert result.exit_code == 0, result.output
    assert "deleted sandbox" in result.output
    assert len(cli_client.deleted) == 1


# ---------------------------------------------------------------------------
# CLI registry recording (#1437)
# ---------------------------------------------------------------------------


def test_cli_up_registers_a_sandbox_preview(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, ["sandbox", "up", str(project), "--apx-version", "0.7.7"])
    assert result.exit_code == 0, result.output
    [(action, kw)] = cli_client.registry_calls
    assert action == "up"
    assert kw["sandbox_name"].startswith(f"sandboxes/apx-{project.name}-")
    assert kw["version"] == "0.7.7"
    assert kw["skip"] is False and kw["strict"] is False


def test_cli_down_retires_the_preview_row(project: Path, cli_client: FakeSandboxClient) -> None:
    seeded = _seed_state(project, cli_client)
    result = CliRunner().invoke(main, ["sandbox", "down", str(project)])
    assert result.exit_code == 0, result.output
    [(action, kw)] = cli_client.registry_calls
    assert action == "down" and kw["sandbox_name"] == seeded.sandbox_name


def test_cli_down_without_state_records_nothing(project: Path, cli_client: FakeSandboxClient) -> None:
    result = CliRunner().invoke(main, ["sandbox", "down", str(project)])
    assert result.exit_code == 0, result.output
    assert "nothing recorded" in result.output
    assert cli_client.registry_calls == []


def test_cli_status_refreshes_last_seen_when_running(
    project: Path, cli_client: FakeSandboxClient,
) -> None:
    seeded = _seed_state(project, cli_client)
    result = CliRunner().invoke(main, ["sandbox", "status", str(project)])
    assert result.exit_code == 0, result.output
    [(action, kw)] = cli_client.registry_calls
    assert action == "status" and kw["sandbox_name"] == seeded.sandbox_name


def test_cli_status_skips_the_refresh_when_the_sandbox_is_gone(
    project: Path, cli_client: FakeSandboxClient,
) -> None:
    _seed_state(project, cli_client)
    cli_client.sandboxes.clear()
    result = CliRunner().invoke(main, ["sandbox", "status", str(project)])
    assert result.exit_code == 0, result.output
    assert "is gone" in result.output
    assert cli_client.registry_calls == []


def _real_registry_seam(monkeypatch: pytest.MonkeyPatch) -> FakeSandboxClient:
    """Run the real ``_record_sandbox_preview`` against a fake workspace + registry."""
    from apx_agent import cli as cli_mod
    from apx_agent._registry import RegistryTables

    client = FakeSandboxClient()
    monkeypatch.setattr(cli_mod, "_sandbox_client", lambda profile: client)
    monkeypatch.setattr(cli_mod, "_connect_workspace", lambda profile: (MagicMock(), MagicMock()))
    monkeypatch.setattr(
        cli_mod, "_cli_registry_tables",
        lambda *a: RegistryTables("c.apx.agent_registry", "c.apx.agent_tools"))
    return client


def test_cli_up_records_through_the_real_seam(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _real_registry_seam(monkeypatch)
    register = MagicMock(return_value="agent-id")
    monkeypatch.setattr("apx_agent._publish.register_sandbox_preview", register)

    result = CliRunner().invoke(main, ["sandbox", "up", str(project), "--apx-version", "0.7.7"])
    assert result.exit_code == 0, result.output
    register.assert_called_once()
    kw = register.call_args.kwargs
    assert kw["name"] == project.name
    assert kw["sandbox_name"].startswith(f"sandboxes/apx-{project.name}-")
    assert kw["version"] == "0.7.7"
    assert kw["registry_table"] == "c.apx.agent_registry"


def test_cli_no_registry_skips_the_write(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _real_registry_seam(monkeypatch)
    from apx_agent import cli as cli_mod

    register = MagicMock()
    connect = MagicMock()
    monkeypatch.setattr("apx_agent._publish.register_sandbox_preview", register)
    monkeypatch.setattr(cli_mod, "_connect_workspace", connect)

    result = CliRunner().invoke(
        main, ["sandbox", "up", str(project), "--apx-version", "0.7.7", "--no-registry"])
    assert result.exit_code == 0, result.output
    register.assert_not_called()
    connect.assert_not_called()  # --no-registry returns before any workspace work


def test_cli_registry_failure_warns_without_failing_up(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _real_registry_seam(monkeypatch)

    def _boom(**kw: Any) -> None:
        raise RuntimeError("no warehouse")

    monkeypatch.setattr("apx_agent._publish.register_sandbox_preview", _boom)
    result = CliRunner().invoke(main, ["sandbox", "up", str(project), "--apx-version", "0.7.7"])
    assert result.exit_code == 0, result.output
    assert "server ready on sandbox port 14800" in result.output  # the lifecycle completed
    assert "warning: agent registry up failed: no warehouse" in result.stderr


def test_cli_registry_failure_warns_without_failing_down(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _real_registry_seam(monkeypatch)
    _seed_state(project, client)

    def _boom(**kw: Any) -> None:
        raise RuntimeError("no warehouse")

    monkeypatch.setattr("apx_agent._publish.retire_sandbox_preview", _boom)
    result = CliRunner().invoke(main, ["sandbox", "down", str(project)])
    assert result.exit_code == 0, result.output
    assert "deleted sandbox" in result.output
    assert "warning: agent registry down failed: no warehouse" in result.stderr


def test_cli_strict_registry_fails_when_the_write_fails(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _real_registry_seam(monkeypatch)

    def _boom(**kw: Any) -> None:
        raise RuntimeError("no warehouse")

    monkeypatch.setattr("apx_agent._publish.register_sandbox_preview", _boom)
    result = CliRunner().invoke(
        main, ["sandbox", "up", str(project), "--apx-version", "0.7.7", "--strict-registry"])
    assert result.exit_code != 0
    assert "agent registry up failed: no warehouse" in result.output
