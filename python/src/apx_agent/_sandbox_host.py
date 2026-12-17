"""Host an apx agent project in a Databricks Sandbox (single-owner, #1418).

A sandbox is a *host* around the existing durable server, not a new serving
contract: the launcher stages the project into the sandbox, installs
``apx-agent`` with ``uv``, starts the packaged ASGI entrypoint
(``apx_agent._serve``) bound to ``0.0.0.0``, and reaches it through the
sandbox's owner-only port forwarding. Every SDK call goes through
:class:`SandboxClient` so tests inject a fake — no live calls in the suite.

Design and live evidence: ``docs/design/sandbox-agent-host.md``.
Public docs: https://docs.databricks.com/aws/en/compute/serverless/sandbox and
.../sandbox-usage-guide (owner-only forwarding, ports 10000-65535, 24h cap).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

import click

REMOTE_HOME = "/home/sandbox-agent"
VENV_DIR = f"{REMOTE_HOME}/apx-venv"
VENV_PYTHON = f"{VENV_DIR}/bin/python"
PROJECT_DIR = f"{REMOTE_HOME}/project"
SERVER_LOG = f"{REMOTE_HOME}/apx-server.log"

DEFAULT_REMOTE_PORT = 14800
REMOTE_PORT_MIN = 10000
REMOTE_PORT_MAX = 65535
#: Reserved by the platform (public usage guide).
RESERVED_REMOTE_PORTS = frozenset({10101, 18767, 19090})

RUN_CAP = timedelta(hours=24)
#: Past this age a sandbox is too close to the 24h cap to keep serving from.
REUSE_LIMIT = timedelta(hours=22)

#: databricks-sdk floor for the launcher: ``forward``/``upload_file`` land in 0.166.
SDK_FLOOR = "0.166"

#: Project files staged into the sandbox, mirroring the native deploy staging
#: list (``_agentbricks_deploy.stage_native_source``) plus ``pyproject.toml``.
_STAGE_INPUTS = (
    "agent.py", "server.py", "tools.py", "tools", "sub_agents", "agent_server",
    "scripts", "README.md", ".apx-agent", ".apx", ".agentbricks", "skills",
    "pyproject.toml",
)
#: Never staged: secrets reach the sandbox as start-command env vars instead.
_SECRET_FILE_NAMES = frozenset({".env"})
_SKIP_DIRS = frozenset({"__pycache__", ".venv", ".git", ".build", "node_modules"})

_READY_PROBE = (
    "import sys, urllib.request\n"
    "try:\n"
    "    status = urllib.request.urlopen('http://127.0.0.1:%d/readyz', timeout=2).status\n"
    "except Exception:\n"
    "    sys.exit(1)\n"
    "sys.exit(0 if status == 200 else 1)\n"
)

_RUNNING = "SANDBOX_STATE_RUNNING"


# ---------------------------------------------------------------------------
# SDK seam
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SandboxInfo:
    """The launcher-facing view of a sandbox resource."""

    name: str
    state: str
    create_time: datetime | None

    @property
    def running(self) -> bool:
        return self.state == _RUNNING


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    status: str
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.status == "EXECUTE_COMMAND_STATUS_COMPLETED" and self.exit_code == 0


@dataclass(frozen=True)
class ForwardHandle:
    """An owner-only loopback tunnel into the sandbox; ``close`` stops it."""

    url: str
    local_port: int
    close: Callable[[], None]


class SandboxClient(Protocol):
    """Thin sandbox surface so tests inject a fake (no live calls)."""

    def create(self, sandbox_id: str, *, display_name: str, inactivity_minutes: int | None) -> SandboxInfo: ...

    def get(self, name: str) -> SandboxInfo | None: ...

    def start(self, name: str) -> SandboxInfo: ...

    def delete(self, name: str) -> None: ...

    def exec(
        self, name: str, cmd: str, args: list[str], *,
        envs: dict[str, str] | None = None, timeout_s: int | None = None,
    ) -> ExecResult: ...

    def upload(self, name: str, contents: bytes, path: str) -> None: ...

    def forward(self, name: str, remote_port: int, *, local_port: int = 0) -> ForwardHandle: ...


def _sdk_floor_error(feature: str) -> click.ClickException:
    return click.ClickException(
        f"sandbox hosting needs databricks-sdk>={SDK_FLOOR} on this machine "
        f"({feature} was added then); upgrade with: uv pip install 'databricks-sdk>={SDK_FLOOR}'"
    )


class SdkSandboxClient:
    """SandboxClient over the Databricks SDK — the only network surface."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws

    def create(self, sandbox_id: str, *, display_name: str, inactivity_minutes: int | None) -> SandboxInfo:
        from databricks.sdk.service.sandbox import ComputeSpec, Sandbox, SandboxSpec
        from google.protobuf.duration_pb2 import Duration

        compute = None
        if inactivity_minutes is not None:
            compute = ComputeSpec(inactivity_timeout=Duration(seconds=inactivity_minutes * 60))
        created = self._ws.sandbox.create_sandbox(
            Sandbox(display_name=display_name, spec=SandboxSpec(compute=compute)), sandbox_id)
        return _info(created)

    def get(self, name: str) -> SandboxInfo | None:
        from databricks.sdk.errors import NotFound

        try:
            return _info(self._ws.sandbox.get_sandbox(name))
        except NotFound:
            return None

    def start(self, name: str) -> SandboxInfo:
        return _info(self._ws.sandbox.start_sandbox(name))

    def delete(self, name: str) -> None:
        self._ws.sandbox.delete_sandbox(name)

    def exec(
        self, name: str, cmd: str, args: list[str], *,
        envs: dict[str, str] | None = None, timeout_s: int | None = None,
    ) -> ExecResult:
        from google.protobuf.duration_pb2 import Duration

        resp = self._ws.sandbox.execute_command_sync(
            name, cmd, args=args, envs=envs,
            execution_timeout=Duration(seconds=timeout_s) if timeout_s is not None else None)
        status = resp.status.value if resp.status is not None else "EXECUTE_COMMAND_STATUS_FAILED"
        return ExecResult(
            exit_code=resp.exit_code, status=status,
            stdout=resp.stdout if isinstance(resp.stdout, str) else "",
            stderr=resp.stderr if isinstance(resp.stderr, str) else "",
        )

    def upload(self, name: str, contents: bytes, path: str) -> None:
        api = self._ws.sandbox
        if not hasattr(api, "upload_file"):
            raise _sdk_floor_error("upload_file")
        api.upload_file(parent=name, contents=io.BytesIO(contents), path=path)

    def forward(self, name: str, remote_port: int, *, local_port: int = 0) -> ForwardHandle:
        api = self._ws.sandbox
        if not hasattr(api, "forward"):
            raise _sdk_floor_error("forward")
        fwd = api.forward(name, remote_port, local_port=local_port)
        return ForwardHandle(url=fwd.url, local_port=fwd.local_port, close=fwd.close)


def _info(sandbox: Any) -> SandboxInfo:
    status = sandbox.status
    state = "SANDBOX_STATE_UNSPECIFIED"
    if status is not None and status.state is not None:
        state = status.state.value
    create_time = sandbox.create_time
    when = create_time.ToDatetime(tzinfo=timezone.utc) if create_time is not None else None
    return SandboxInfo(name=sandbox.name, state=state, create_time=when)


# ---------------------------------------------------------------------------
# Local state (~/.apx-agent/sandboxes/) — the teardown ownership record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchedSandbox:
    """Local record that the launcher created a sandbox for this project.

    ``created_by_apx`` is the teardown guard: ``down``/``restart`` only delete
    a sandbox this file says the launcher created.
    """

    sandbox_name: str
    sandbox_id: str
    remote_port: int
    experiment: str | None
    launched_at: str
    created_by_apx: bool


def _project_key(project: Path) -> str:
    digest = hashlib.sha1(str(project.resolve()).encode()).hexdigest()[:8]
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", project.name.lower())).strip("-")
    return f"{slug or 'agent'}-{digest}"


def state_path(project: Path) -> Path:
    return Path.home() / ".apx-agent" / "sandboxes" / f"{_project_key(project)}.json"


def load_state(project: Path) -> LaunchedSandbox | None:
    path = state_path(project)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
        experiment = raw.get("experiment")
        return LaunchedSandbox(
            sandbox_name=str(raw["sandbox_name"]),
            sandbox_id=str(raw["sandbox_id"]),
            remote_port=int(raw["remote_port"]),
            experiment=experiment if isinstance(experiment, str) else None,
            launched_at=str(raw["launched_at"]),
            created_by_apx=bool(raw["created_by_apx"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise click.ClickException(f"corrupt sandbox state file {path}: {exc}") from exc


def save_state(project: Path, state: LaunchedSandbox) -> None:
    path = state_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "sandbox_name": state.sandbox_name,
        "sandbox_id": state.sandbox_id,
        "remote_port": state.remote_port,
        "experiment": state.experiment,
        "launched_at": state.launched_at,
        "created_by_apx": state.created_by_apx,
    }, indent=2) + "\n")


def clear_state(project: Path) -> None:
    state_path(project).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Staging and preflight
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StagedProject:
    files: list[tuple[Path, str]]
    skipped_secrets: list[Path]


def stage_project(project: Path) -> StagedProject:
    """Collect project files to upload; refuse symlinks and skip ``.env``.

    Secrets are never staged: they reach the sandbox as start-command env vars
    (``--env``), which never touch disk on either side.
    """
    if not (project / "pyproject.toml").is_file():
        raise click.ClickException(f"{project} is not an apx agent project (no pyproject.toml)")
    if not (project / "agent.py").is_file():
        raise click.ClickException(
            f"{project} has no agent.py; sandbox hosting serves a declared durable agent project")
    files: list[tuple[Path, str]] = []
    skipped: list[Path] = []
    for name in _STAGE_INPUTS:
        path = project / name
        if path.is_symlink() or (path.is_dir() and any(c.is_symlink() for c in path.rglob("*"))):
            raise click.ClickException(f"Refusing symlinked sandbox source: {path}")
        candidates = (
            (c for c in sorted(path.rglob("*")) if c.is_file() and not _SKIP_DIRS.intersection(c.parts))
            if path.is_dir() else iter([path])
        )
        for local in candidates:
            if not local.is_file():
                continue
            if local.name in _SECRET_FILE_NAMES:
                skipped.append(local)
                continue
            files.append((local, f"{PROJECT_DIR}/{local.relative_to(project).as_posix()}"))
    return StagedProject(files=files, skipped_secrets=skipped)


def _preflight_target(project: Path) -> None:
    """Fail fast when the project declares a non-durable serving contract.

    Mirrors ``cli._declares_durable`` without importing the CLI module: the
    literal ``target=`` in agent.py wins, then the ``[tool.apx]`` /
    ``[tool.apx.deploy]`` key. Undeclared means the default (durable).
    """
    import tomllib

    from ._inspection import static_agent_setting

    target = static_agent_setting(project / "agent.py", "target")
    if target is None:
        try:
            data = tomllib.loads((project / "pyproject.toml").read_text())
        except tomllib.TOMLDecodeError:
            data = {}
        apx = data.get("tool", {}).get("apx", {})
        raw = apx.get("target", apx.get("deploy", {}).get("target"))
        target = raw if isinstance(raw, str) else None
    if target is not None and target != "durable_agent_server":
        raise click.ClickException(
            "sandbox hosting serves target='durable_agent_server' (the packaged _serve entrypoint); "
            f"this project declares {target!r}")


def validate_remote_port(port: int) -> int:
    if not REMOTE_PORT_MIN <= port <= REMOTE_PORT_MAX or port in RESERVED_REMOTE_PORTS:
        raise click.ClickException(
            f"--port {port} is outside the sandbox forwarding range "
            f"{REMOTE_PORT_MIN}-{REMOTE_PORT_MAX} or reserved ({sorted(RESERVED_REMOTE_PORTS)})")
    return port


# ---------------------------------------------------------------------------
# Env, traces, version
# ---------------------------------------------------------------------------


def parse_env_pairs(pairs: tuple[str, ...], *, environ: Mapping[str, str]) -> dict[str, str]:
    """``KEY=VALUE`` sets explicitly; bare ``KEY`` passes the owner's local value.

    The mapping is handed to the server start command only — never written to
    the repo, the staged project, or the local state file.
    """
    envs: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not key:
            raise click.ClickException(f"--env expects KEY[=VALUE], got {pair!r}")
        if key == "DATABRICKS_APP_PORT":
            raise click.ClickException("DATABRICKS_APP_PORT is reserved; the launcher sets it")
        if sep:
            envs[key] = value
        else:
            if key not in environ:
                raise click.ClickException(f"--env {key}: not set in the local environment")
            envs[key] = environ[key]
    return envs


@dataclass(frozen=True)
class UcTraceDestination:
    catalog: str
    schema: str
    table_prefix: str


def parse_uc_destination(raw: str) -> UcTraceDestination:
    parts = raw.split(".")
    if len(parts) != 3 or not all(parts):
        raise click.ClickException("--trace-uc expects catalog.schema.table-prefix")
    return UcTraceDestination(catalog=parts[0], schema=parts[1], table_prefix=parts[2])


def ensure_experiment(*, experiment: str, uc: UcTraceDestination | None) -> None:
    """Bind the trace destination from the owner's machine.

    The sandbox's identity is the owner, so binding the experiment here (UC
    location included) is exactly what the in-sandbox server needs; the server
    itself only gets ``MLFLOW_*`` env vars. Local mlflow call — faked in tests.
    """
    import mlflow

    mlflow.set_tracking_uri("databricks")
    if uc is None:
        mlflow.set_experiment(experiment)
        return
    from mlflow.entities.trace_location import UnityCatalog

    mlflow.set_experiment(
        experiment_name=experiment,
        # from_dict: the @experimental decorator hides the dataclass __init__ from typecheckers.
        trace_location=UnityCatalog.from_dict({
            "catalog_name": uc.catalog, "schema_name": uc.schema, "table_prefix": uc.table_prefix}),
    )


def trace_envs(
    *, experiment: str | None, uc: UcTraceDestination | None, warehouse_id: str | None,
) -> dict[str, str]:
    """Env vars that point the in-sandbox server at the trace destination."""
    if experiment is None:
        if uc is not None:
            raise click.ClickException("--trace-uc requires --experiment")
        return {}
    envs = {"MLFLOW_TRACKING_URI": "databricks", "MLFLOW_EXPERIMENT_NAME": experiment}
    if uc is not None:
        if warehouse_id is None:
            raise click.ClickException("--trace-uc requires --warehouse-id (UC trace tables are written through a SQL warehouse)")
        envs["MLFLOW_TRACING_SQL_WAREHOUSE_ID"] = warehouse_id
    return envs


def default_apx_version() -> str:
    """The installed apx-agent release, used as the in-sandbox install pin."""
    import importlib.metadata

    try:
        version = importlib.metadata.version("apx-agent")
    except importlib.metadata.PackageNotFoundError as exc:
        raise click.ClickException(
            "apx-agent is not installed as a distribution; pass --apx-version") from exc
    if "dev" in version or "+" in version:
        raise click.ClickException(
            f"local apx-agent is a development build ({version}); pass --apx-version <released version>")
    return version


# ---------------------------------------------------------------------------
# In-sandbox steps
# ---------------------------------------------------------------------------


def _exec_or_raise(
    client: SandboxClient, name: str, cmd: str, args: list[str], *,
    envs: dict[str, str] | None = None, timeout_s: int | None = None, what: str,
) -> ExecResult:
    result = client.exec(name, cmd, args, envs=envs, timeout_s=timeout_s)
    if not result.ok:
        detail = result.stderr.strip() if result.stderr.strip() else result.stdout.strip()
        raise click.ClickException(f"{what} failed in {name} ({result.status}, exit {result.exit_code}): {detail}")
    return result


def install(client: SandboxClient, name: str, *, apx_version: str) -> None:
    """``uv venv`` + ``uv pip install`` of pinned apx-agent and the project.

    The managed image ships ``uv`` but no ``pip`` (spike finding), so this is
    the only install path. ``uv pip install`` re-resolves but no-ops when
    satisfied, so re-running on an existing sandbox is cheap and convergent.
    """
    _exec_or_raise(client, name, "uv", ["venv", "--allow-existing", VENV_DIR], timeout_s=180, what="uv venv")
    _exec_or_raise(
        client, name, "uv",
        ["pip", "install", "--python", VENV_PYTHON,
         f"apx-agent=={apx_version}", "mlflow[databricks]>=3.14", PROJECT_DIR],
        timeout_s=900, what="uv pip install")


def upload_project(client: SandboxClient, name: str, staged: StagedProject) -> None:
    for local, remote in staged.files:
        client.upload(name, local.read_bytes(), remote)


def stop_server(client: SandboxClient, name: str) -> None:
    """Best-effort stop; pkill exit 1 means no server was running."""
    client.exec(name, "/usr/bin/pkill", ["-f", "apx_agent._serve"], timeout_s=15)


def start_server(client: SandboxClient, name: str, *, port: int, envs: dict[str, str]) -> None:
    """Start the packaged durable entrypoint in the background, logs to a file.

    The server binds 0.0.0.0 (the forward target); only the owner's loopback
    tunnel can reach it — sandbox ingress is closed to everyone else. The `;`
    (not `&&`) plus redirects on every fd matters: the exec daemon waits for
    its stdout/stderr pipes to close, and `A && B &` backgrounds the whole
    list, leaving a subshell holding those pipes open (measured live, #1418).
    """
    stop_server(client, name)
    command = f"cd {PROJECT_DIR}; nohup {VENV_PYTHON} -m apx_agent._serve >> {SERVER_LOG} 2>&1 < /dev/null &"
    _exec_or_raise(
        client, name, "/bin/bash", ["-c", command],
        # RUNTIME_STORE_LOCAL keeps a declared managed session in-process, the
        # same dev semantics `agentbricks dev` uses; a real store binds only at
        # Apps deploy time.
        envs={"DATABRICKS_APP_PORT": str(port),
              "DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL": "true", **envs},
        timeout_s=30, what="server start")


def _ready_once(client: SandboxClient, name: str, *, port: int) -> bool:
    return client.exec(name, VENV_PYTHON, ["-c", _READY_PROBE % port], timeout_s=15).ok


def wait_ready(
    client: SandboxClient, name: str, *, port: int,
    deadline_s: float = 120.0, interval_s: float = 2.0,
) -> None:
    """Read-back: poll the server's /readyz until it answers 200 (Ctk)."""
    deadline = time.monotonic() + deadline_s
    while True:
        if _ready_once(client, name, port=port):
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(interval_s)
    tail = client.exec(name, "/usr/bin/tail", ["-n", "50", SERVER_LOG], timeout_s=15)
    raise click.ClickException(
        f"server in {name} did not become ready on port {port} within {deadline_s:.0f}s.\n"
        f"Last server log lines:\n{tail.stdout}")


def _wait_running(
    client: SandboxClient, name: str, *,
    deadline_s: float = 300.0, interval_s: float = 3.0,
) -> SandboxInfo:
    deadline = time.monotonic() + deadline_s
    while True:
        info = client.get(name)
        if info is None:
            raise click.ClickException(f"sandbox {name} disappeared while waiting for it to run")
        if info.running:
            return info
        if time.monotonic() >= deadline:
            raise click.ClickException(f"sandbox {name} did not reach RUNNING within {deadline_s:.0f}s (state {info.state})")
        time.sleep(interval_s)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UpResult:
    sandbox: SandboxInfo
    created: bool
    uploaded_files: int
    skipped_secrets: list[str]
    experiment: str | None
    remote_port: int
    apx_version: str  # resolved install pin, recorded in the registry preview row


def _age(info: SandboxInfo, *, now: datetime) -> timedelta:
    if info.create_time is None:
        return timedelta(0)
    return now - info.create_time


def up(
    project: Path, *, client: SandboxClient, port: int = DEFAULT_REMOTE_PORT,
    env_pairs: tuple[str, ...] = (), experiment: str | None = None,
    uc: UcTraceDestination | None = None, warehouse_id: str | None = None,
    inactivity_minutes: int | None = None, apx_version: str | None = None,
    now: datetime | None = None, environ: Mapping[str, str] | None = None,
    ready_deadline_s: float = 120.0,
) -> UpResult:
    """Create-or-reuse a sandbox and converge it to serving this project.

    Reuse re-uploads and re-installs (both cheap when unchanged) and restarts
    the server; a sandbox within ``REUSE_LIMIT`` of the 24h cap is refused with
    a pointer at ``restart``.
    """
    import os

    validate_remote_port(port)
    _preflight_target(project)
    staged = stage_project(project)
    envs = parse_env_pairs(env_pairs, environ=os.environ if environ is None else environ)
    envs.update(trace_envs(experiment=experiment, uc=uc, warehouse_id=warehouse_id))
    version = apx_version if apx_version is not None else default_apx_version()
    now = datetime.now(timezone.utc) if now is None else now

    prior = load_state(project)
    info = client.get(prior.sandbox_name) if prior is not None else None
    if prior is not None and info is None:
        clear_state(project)  # deleted outside the launcher; nothing to reuse
        prior = None
    sandbox_id = f"apx-{_project_key(project)}"
    if info is None and prior is None:
        # A launch that died between create and save_state left no state file;
        # the deterministic id lets up adopt that sandbox instead of failing on
        # an ID collision. The teardown guard is unchanged: down still requires
        # the state file written here.
        info = client.get(f"sandboxes/{sandbox_id}")
    if info is not None and _age(info, now=now) >= REUSE_LIMIT:
        raise click.ClickException(
            f"sandbox {info.name} is within {RUN_CAP - REUSE_LIMIT} of the 24h cap. "
            "Run `apx sandbox restart` for a fresh sandbox, or `apx sandbox down` to tear it down.")

    created = info is None
    if info is None:
        info = client.create(
            sandbox_id,
            display_name=f"apx-agent:{project.name}", inactivity_minutes=inactivity_minutes)
    if not info.running:
        info = client.start(info.name)
    if not info.running:
        info = _wait_running(client, info.name)

    upload_project(client, info.name, staged)
    install(client, info.name, apx_version=version)
    if experiment is not None:
        ensure_experiment(experiment=experiment, uc=uc)
    start_server(client, info.name, port=port, envs=envs)
    wait_ready(client, info.name, port=port, deadline_s=ready_deadline_s)

    save_state(project, LaunchedSandbox(
        sandbox_name=info.name, sandbox_id=info.name.rsplit("/", 1)[-1],
        remote_port=port, experiment=experiment,
        launched_at=now.isoformat(), created_by_apx=True))
    return UpResult(
        sandbox=info, created=created, uploaded_files=len(staged.files),
        skipped_secrets=[str(p) for p in staged.skipped_secrets],
        experiment=experiment, remote_port=port, apx_version=version)


def restart(
    project: Path, *, client: SandboxClient, now: datetime | None = None,
    **up_kwargs: Any,
) -> UpResult:
    """Re-launch in place, or move to a fresh sandbox near the 24h cap.

    Re-launch re-uses the recorded sandbox while it is younger than
    ``REUSE_LIMIT``; past that (or when the sandbox is gone) the old one is
    deleted — the state file proves the launcher created it — and ``up``
    creates and reinstalls a fresh one.
    """
    now = datetime.now(timezone.utc) if now is None else now
    state = load_state(project)
    if state is None:
        raise click.ClickException("no sandbox recorded for this project; run `apx sandbox up`")
    if not state.created_by_apx:
        raise click.ClickException(
            f"refusing to restart {state.sandbox_name}: the local state does not record "
            "the launcher as its creator")
    info = client.get(state.sandbox_name)
    if info is None or _age(info, now=now) >= REUSE_LIMIT:
        if info is not None:
            client.delete(info.name)
        clear_state(project)
    return up(project, client=client, now=now, **up_kwargs)


def down(project: Path, *, client: SandboxClient) -> str | None:
    """Delete the launcher-created sandbox and local state; never anything else.

    Returns the deleted sandbox name, or ``None`` when nothing was recorded.
    """
    state = load_state(project)
    if state is None:
        return None
    if not state.created_by_apx:
        raise click.ClickException(
            f"refusing to delete {state.sandbox_name}: the local state does not record "
            "the launcher as its creator")
    info = client.get(state.sandbox_name)
    if info is not None:
        stop_server(client, state.sandbox_name)
        client.delete(state.sandbox_name)
    clear_state(project)
    return state.sandbox_name


@dataclass(frozen=True)
class StatusResult:
    state: LaunchedSandbox
    info: SandboxInfo | None
    age: timedelta | None
    ready: bool

    @property
    def cap_remaining(self) -> timedelta | None:
        return RUN_CAP - self.age if self.age is not None else None


def status(
    project: Path, *, client: SandboxClient, now: datetime | None = None,
) -> StatusResult | None:
    """Report the recorded sandbox, its age against the 24h cap, and readiness."""
    state = load_state(project)
    if state is None:
        return None
    now = datetime.now(timezone.utc) if now is None else now
    info = client.get(state.sandbox_name)
    age = _age(info, now=now) if info is not None else None
    ready = bool(info is not None and info.running and _ready_once(client, info.name, port=state.remote_port))
    return StatusResult(state=state, info=info, age=age, ready=ready)
