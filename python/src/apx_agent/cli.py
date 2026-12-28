"""apx-agent — command-line interface for the apx-agent framework.

Subcommands:

  apx-agent agents scaffold <name>    Generate a new agent project
  apx-agent agents run                Run the agent locally (uvicorn against create_app)
  apx-agent eval run <evalset>        Run Mosaic AI Agent Evaluation
  apx-agent agents deploy             Log to MLflow + deploy via databricks.agents.deploy
  apx-agent uc publish                Publish @tool(uc=...) decorated tools to UC
  apx-agent agents publish            Register the deployed endpoint as a Supervisor sub-agent
  apx-agent uc mcp-config             Emit the Managed MCP client config snippet
  apx-agent memory <cmd>              recall / remember / forget / list / purge — MemoryStore CRUD
  apx-agent examples <cmd>            find / save / remove / list — ExampleStore CRUD
  apx-agent version                   Print the package version

Most agent-facing commands accept ``--module MODULE:VAR`` to point at the
agent definition (defaults to ``agent:agent``); the module must be importable
from the current working directory. The OKF bundle commands
(``refresh-schema`` / ``migrate-to-okf`` / ``ontology-jumpstart`` / ``pull-comments`` /
``push-comments`` / ``drift-pr`` / ``enrich``) and ``scaffold`` / ``cost`` operate on the project, not a
loaded agent, and so take no ``--module``.

The CLI is a thin orchestration layer over the primitives — every command
maps to a single ``apx_agent`` call. The CLI's value isn't logic; it's
ergonomics. Implementation should stay narrow.
"""

from __future__ import annotations

import contextlib
import difflib
import importlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, cast

import click

if TYPE_CHECKING:
    from . import _fleet, _handoff, _handoff_compare
    from ._apps_authorization import (
        AppDependency,
        AppFamilyPermissions,
        AuthorizationPlan,
        ResolvedAppDependency,
    )
    from ._models import AgentConfig
    from ._registry import RegistryTables
    from databricks.sdk import WorkspaceClient

# Suppress noisy third-party deprecation warnings that users can't act on.
warnings.filterwarnings(
    "ignore",
    message="The default value of `allowed_objects` will change",
    category=DeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message="The default value of `allowed_objects` will change",
    category=PendingDeprecationWarning,
)

from . import _doctor as _doctor_mod
from ._ci_templates import CiProvider, render_ci_files
from ._deploy_state import (
    ApxAppDeployState,
    delete_deploy_state,
    load_deploy_state,
    remove_empty_state_dir,
    resolve_deployer,
    save_deploy_state,
    utc_now_iso,
)
from ._meta import compare_pinned_sha, discover_framework_sha
from ._project_yml import (
    _APP_BASE_ENV,
    _APP_BUILD_FRAMEWORK_FILES,
    _APP_BUILD_USER_FILES,
    _APP_CONFIG_COMMAND,
    _APP_SOURCE_CODE_PATH,
    _APP_USER_API_SCOPES,
)
from ._schema import introspect_function_signatures, introspect_schema_columns, APX_DIR

logger = logging.getLogger(__name__)


class _ModuleSpec(NamedTuple):
    module_path: str
    variable: str


class _AppNameResolution(NamedTuple):
    bundle_key: str
    app_name: str


class _ReadyzResult(NamedTuple):
    is_ready: bool
    checks: dict[str, Any]


class _NativeExecutionSmoke(NamedTuple):
    """Outcome of one post-readyz native invocation.

    ``readback`` is True when the same session was read back from the
    managed store. It stays False when the deploy has no managed store;
    an invocation that never completed does not get here.
    """
    completed: bool
    detail: str
    readback: bool


class _SplitOnboardingResponse(NamedTuple):
    """The two fenced blocks extracted from an onboarding LLM response."""
    plan_markdown: str | None
    spec_toml: str | None


def _split_onboarding_response(text: str) -> _SplitOnboardingResponse:
    """Extract the ```markdown and ```toml fenced blocks from an LLM response.

    Non-greedy regex stops at the first closing fence, so the prompt
    instructs the LLM not to nest triple-backtick fences inside the markdown
    plan content itself.
    """
    plan_match = re.search(r"```markdown\s*\n(.*?)```", text, re.DOTALL)
    toml_match = re.search(r"```toml\s*\n(.*?)```", text, re.DOTALL)
    return _SplitOnboardingResponse(
        plan_markdown=plan_match.group(1).strip() if plan_match else None,
        spec_toml=toml_match.group(1).strip() if toml_match else None,
    )


def _validate_spec_toml(toml_text: str) -> str | None:
    """Return None if toml_text parses and matches CoworkerTemplate.Spec,
    else a human-readable error string."""
    import tomllib

    from apx_agent.coworker import CoworkerTemplate

    try:
        parsed = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as exc:
        return f"TOML parse error: {exc}"
    try:
        CoworkerTemplate.Spec(**parsed)
    except Exception as exc:
        return f"Spec validation error: {exc}"
    return None


class _EnvMergeResult(NamedTuple):
    """Outcome of merging --env / --secret-env into databricks.yml."""
    env_added: list[str]
    secret_added: list[str]
    skipped: list[str]


class _EnvPair(NamedTuple):
    """A parsed ``--env KEY=VALUE`` pair."""
    name: str
    value: str


class _SecretEnvRef(NamedTuple):
    """A parsed ``--secret-env KEY=scope/key`` reference (never a value)."""
    name: str
    scope: str
    key: str


class _AdvertiseResult(NamedTuple):
    """Outcome of advertising an agent — the resolved workspace client plus the
    endpoint/description the discovery registry recorded, consumed together by
    the advertise/publish commands."""
    ws: Any
    endpoint: str
    description: str


def _fix_msg(title: str, detail: str, fix: str | None) -> str:
    """Consistent error body for hardened CLI failures."""
    parts = [title, detail]
    if fix:
        parts.append(f"\nFix:\n    {fix}")
    parts.append("\nRun `uv run apx-agent doctor` for a full check.")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Agent loader
# ---------------------------------------------------------------------------


def _parse_module_spec(spec: str) -> _ModuleSpec:
    """Parse ``"module:variable"`` into ``(module, variable)``.

    Raises a ``click.BadParameter`` on malformed input.
    """
    if ":" not in spec:
        raise click.BadParameter(
            f"Expected MODULE:VARIABLE, got {spec!r}. "
            f"Example: 'my_agent:agent'."
        )
    module_path, _, variable = spec.partition(":")
    if not module_path or not variable:
        raise click.BadParameter(
            f"Both MODULE and VARIABLE must be non-empty, got {spec!r}."
        )
    return _ModuleSpec(module_path=module_path, variable=variable)


def _read_apx_agent_config(pyproject_path: Path | None = None) -> dict[str, Any]:
    """CLI view of the project's apx settings as one flat dict.

    Merges, lowest to highest: the dev keys from top-level ``[tool.apx]`` and the
    registration keys from ``[tool.apx.deploy]``; then ``.apx.local``'s ``[tool.apx]``
    (gitignored). A ``[tool.apx.agent]`` table in either file is an error.

    Returns an empty dict if the files are missing, malformed, or declare nothing.
    """
    import tomllib

    from ._inspection import DEV_KEYS, REGISTRATION_KEYS
    from ._tool_config import LEGACY_AGENT_TABLE

    def _apx(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = tomllib.loads(path.read_text())
        except Exception:
            return {}
        tool = data.get("tool", {})
        apx = tool.get("apx", {}) if isinstance(tool, dict) else {}
        return apx if isinstance(apx, dict) else {}

    def _table(apx: dict[str, Any], key: str) -> dict[str, Any]:
        value = apx.get(key, {})
        return value if isinstance(value, dict) else {}

    cwd = pyproject_path.parent if pyproject_path else Path.cwd()
    committed = _apx(pyproject_path or cwd / "pyproject.toml")
    local = _apx(cwd / ".apx.local")
    for where, apx in (("pyproject.toml", committed), (".apx.local", local)):
        if "agent" in apx:
            raise click.ClickException(f"{where}: {LEGACY_AGENT_TABLE}")
    homes = {k: committed[k] for k in DEV_KEYS if k in committed}
    deploy = _table(committed, "deploy")
    homes.update({k: deploy[k] for k in REGISTRATION_KEYS if k in deploy})
    local_keys = {k: local[k] for k in DEV_KEYS if k in local}
    return {**homes, **local_keys}

_AGENT_SETTING_KEYS = ("name", "model", "description", "data")


def _effective_config(cwd: Path, module: str = "agent:agent") -> "AgentConfig | None":
    """The current project's merged config: TOML + the Python agent's settings (3b-2).

    Imports and finalizes agent.py, so use it only for the project the command runs in."""
    from ._inspection import _load_agent_config
    from ._settings import resolve_settings

    toml = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    if not (cwd / "agent.py").is_file():
        return toml
    try:
        agent = _load_finalized_agent(module)
    except click.ClickException:
        raise
    except Exception as exc:  # noqa: BLE001 — any import-time failure is the user's agent.py
        raise click.ClickException(f"could not import agent.py: {type(exc).__name__}: {exc}") from exc
    config = resolve_settings(agent, toml)
    return config


def _with_agent_settings(flat: dict[str, Any], cwd: Path | None = None, *, module: str = "agent:agent") -> dict[str, Any]:
    """*flat* with the agent settings the project declares (TOML or Python) merged in.

    Declared means in the resolved config's ``model_fields_set``; defaults never
    appear, so "no model declared" still reads as missing. A placeholder name
    (an unnamed root agent) isn't a declaration."""
    config = _effective_config(cwd or Path.cwd(), module)
    if config is None:
        return flat
    merged = dict(flat)
    for key in _AGENT_SETTING_KEYS:
        # A key already in *flat* came from the TOML or .apx.local (which overrides it);
        # Python can't disagree with the TOML without a SettingsConflict, so only fill gaps.
        if key in flat or key not in config.model_fields_set:
            continue
        value = getattr(config, key)
        if value is None or (key == "name" and value == "agent"):
            continue
        merged[key] = value.model_dump() if hasattr(value, "model_dump") else value
    return merged


def _load_agent(module_spec: str) -> Any:
    """Import ``module:variable`` and return the agent.

    Adds ``.`` to ``sys.path`` so the user's local module is importable
    without explicit packaging.
    """
    module_path, variable = _parse_module_spec(module_spec)
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_path)
    except ImportError as e:
        raise click.ClickException(
            f"Failed to import {module_path!r}: {e}. "
            f"Make sure the module is on PYTHONPATH or in the current directory."
        ) from e
    if not hasattr(module, variable):
        raise click.ClickException(
            f"Module {module_path!r} has no attribute {variable!r}."
        )
    return getattr(module, variable)


def _load_finalized_agent(module_spec: str) -> Any:
    """Resolve (import *module_spec*) and finalize an agent for CLI commands."""
    from ._wiring import finalize_agent, resolve_agent, TemplateConfigError
    from ._inspection import _load_agent_config

    config = _load_agent_config(pyproject_path=None)
    try:
        agent = resolve_agent(module_spec, config)
    except TemplateConfigError as e:
        raise click.ClickException(
            f"{e}\n"
            "Run this command from inside a scaffolded project directory, "
            "or pass --module to point at your agent file."
        ) from e
    except ImportError as e:
        raise click.ClickException(
            f"Failed to import agent module: {e}\n"
            "Check that your agent file has no syntax errors and all imports are available."
        ) from e
    from ._settings import SettingsConflict

    try:
        finalize_agent(agent, config, pyproject_path=None)
    except SettingsConflict as e:
        raise click.ClickException(str(e)) from e
    return agent


def _config_from_project_or_agent(cwd: Path, module: str):
    """The legacy pyproject table when present (merged later); otherwise the Python agent's settings."""
    from ._inspection import _load_agent_config
    from ._settings import resolve_settings

    config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    if config is not None:
        # Merged once the deploy flow loads the agent (after its prerequisite checks).
        return config, None
    if (cwd / "databricks.yml").exists() or (cwd / "databricks.yml").is_symlink():
        return None, None
    if not (cwd / "agent.py").is_file() and module == "agent:agent":
        return None, None
    agent = _load_finalized_agent(module)
    return resolve_settings(agent, None), agent


def _merged_config(agent, config):
    """The legacy pyproject table merged with the agent's settings; a conflict is a CLI error."""
    from ._settings import SettingsConflict, resolve_settings

    try:
        return resolve_settings(agent, config)
    except SettingsConflict as exc:
        raise click.ClickException(str(exc)) from exc


def _require_prerequisites(checks, log: Callable[[str], None] | None = None) -> None:
    """Stop the deploy at the first failing prerequisite row, logging each row first when *log* is given."""
    for check in checks:
        if log is not None:
            log(f"# {check.name}: {check.detail}")
            if check.status is _doctor_mod.Status.WARN and check.fix:
                log(f"  {check.fix}")
        if check.status is _doctor_mod.Status.FAIL:
            raise click.ClickException(f"{check.name}: {check.detail}. {check.fix}")


def _recheck_prerequisites(config, ws, *, provision_stores: bool = False) -> None:
    """Prerequisites ran on the pyproject settings before the agent loaded; re-run them on the merged config.

    ``provision_stores`` matches the pre-import check it repeats: stores declared only in
    Python (a generated agent.py, 3b-3b) are provisioned here."""
    for online in (False, True) if ws is not None else (False,):
        kwargs = {"ws": ws, "provision_stores": provision_stores} if online else {}
        _require_prerequisites(_doctor_mod.check_agent_prerequisites(config, online=online, **kwargs))


def _probe_session_store(cwd: Path, agent, config, ws, *, provision_stores: bool, log: Callable[[str], None]) -> None:
    """Probe the store the agent binds (#1047): only the imported agent and agent.toml can say."""
    from ._agent_toml import project_session_store

    try:
        store = project_session_store(cwd, agent, config)
    except ValueError:
        return  # a binding serving refuses: require_agent_toml_ok fails the deploy with its fix next
    if store is None:
        return
    checks = _doctor_mod.check_agent_prerequisites(config, online=True, ws=ws, provision_stores=provision_stores,
                                                   session_store=store)
    _require_prerequisites((c for c in checks if c.name == "Managed sessions"), log)


def _sync_native_app(app, config) -> None:
    """Refresh env a native app compiled from the pyproject settings before the agent loaded (APX_MODEL)."""
    from ._agentbricks_deploy import compile_native_app

    fresh = {e["name"]: e["value"] for e in compile_native_app(config)["config"]["env"]}
    for entry in app["config"]["env"]:
        if entry["name"] in fresh:
            entry["value"] = fresh[entry["name"]]


@contextlib.contextmanager
def _registration_import_context(cwd: Path | None) -> Iterator[None]:
    """Temporarily import an app like its local uv project."""
    import tempfile

    old_cwd = Path.cwd()
    added: list[str] = []
    stack = contextlib.ExitStack()
    if cwd is not None:
        os.chdir(cwd)
    try:
        try:
            import tomllib  # py>=3.11
        except ImportError:  # pragma: no cover
            import tomli as tomllib  # type: ignore[no-redef]

        pyproject = Path.cwd() / "pyproject.toml"
        if pyproject.exists():
            try:
                doc = tomllib.loads(pyproject.read_text())
            except Exception:
                doc = {}
            sources = doc.get("tool", {}).get("uv", {}).get("sources", {})
            if isinstance(sources, dict):
                for source in sources.values():
                    if not isinstance(source, dict):
                        continue
                    raw_path = source.get("path")
                    if not isinstance(raw_path, str) or not raw_path.endswith(".whl"):
                        continue
                    wheel = str((Path.cwd() / raw_path).resolve())
                    if Path(wheel).exists() and wheel not in sys.path:
                        sys.path.insert(0, wheel)
                        added.append(wheel)
            if isinstance(doc.get("project"), dict) and shutil.which("uv"):
                uv_env = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="apx-register-uv-"),
                )
                env = os.environ.copy()
                env["UV_PROJECT_ENVIRONMENT"] = uv_env
                proc = subprocess.run(
                    [
                        "uv", "run", "--frozen", "--python", sys.executable,
                        "python", "-c",
                        "import json, sys; print(json.dumps(sys.path))",
                    ],
                    cwd=str(Path.cwd()),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    with contextlib.suppress(Exception):
                        for raw_path in json.loads(proc.stdout):
                            if not isinstance(raw_path, str) or not raw_path:
                                continue
                            path = str((Path.cwd() / raw_path).resolve())
                            if Path(path).exists() and path not in sys.path:
                                sys.path.insert(0, path)
                                added.append(path)
        yield
    finally:
        for path in added:
            with contextlib.suppress(ValueError):
                sys.path.remove(path)
        stack.close()
        if cwd is not None:
            os.chdir(old_cwd)


# ASGI app module spec served by `apx-agent agents run`, per scaffold layout.
def _run_module_for_layout(cwd: Path) -> str:
    """The ASGI app `agents run` serves: a flat ``app.py`` project serves it directly;
    anything else serves the Apps launcher (``agent_server/start_server.py``)."""
    flat = ((cwd / "app.py").exists() and not (cwd / "databricks.yml").exists()
            and not (cwd / "agent_server" / "start_server.py").exists())
    return "app:app" if flat else "agent_server.start_server:app"

# Default foundation model for the Apps runtime when APX_MODEL is unset. Matches
# the value baked into the scaffold's app.yaml; override via the APX_MODEL env var.
_APPS_DEFAULT_MODEL = "databricks-claude-sonnet-4-6"


class _DetectedTarget(NamedTuple):
    target: str
    reason: str


def _declares_durable(project: Path) -> bool:
    """A durable target declared in agent.py (read statically) or in the TOML. Never imports."""
    from ._inspection import static_agent_setting

    durable = "durable_agent_server"
    return (static_agent_setting(project / "agent.py", "target") == durable
            or _read_apx_agent_config(project / "pyproject.toml").get("target") == durable)


def _detect_target(cwd: Path | None = None) -> _DetectedTarget:
    """The project's deploy target: always apps (Model Serving was removed).

    ``reason`` names the layout marker that was seen, so callers can echo why:
    a declared native durable runtime, ``agent_server/start_server.py``,
    ``databricks.yml``, or none (apps is the default).
    """
    cwd = cwd or Path.cwd()
    if _declares_durable(cwd):
        return _DetectedTarget("apps", "declared durable_agent_server runtime")
    if (cwd / "agent_server" / "start_server.py").exists():
        return _DetectedTarget("apps", "agent_server/start_server.py present")
    if (cwd / "databricks.yml").exists():
        return _DetectedTarget("apps", "databricks.yml present")
    return _DetectedTarget("apps", "no layout markers; apps is the default")


def _detect_module_spec(cwd: Path | None = None) -> str | None:
    """Infer the agent module spec from the project layout.

    Returns the most likely ``module:variable`` string for ``_load_finalized_agent``,
    or ``None`` when no agent file is found. Used by commands that load the agent
    but where ``--module`` is optional (e.g. ``publish``).
    """
    cwd = cwd or Path.cwd()
    candidates = [
        ("agent.py", "agent:agent"),
        ("app.py", "app:agent"),
        ("agent_server/agent.py", "agent_server.agent:agent"),
    ]
    for filename, spec in candidates:
        if (cwd / filename).exists():
            return spec
    return None


def _sanitize_uv_lock(lock_path: Path) -> bool:
    """Re-point a uv.lock's internal Databricks PyPI proxy at public PyPI.

    The dev's ``UV_INDEX_URL`` / ``~/.config/uv/uv.toml`` leaks a Databricks
    ``pypi-proxy.<env>.databricks.com`` host into the lock — ``dev`` on some
    machines, ``cloud`` on others. Deployed apps / serving endpoints (and
    external users) can't reach that host, so any lock we ship must point at
    public hosts. Every ``pypi-proxy.*.databricks.com`` variant mirrors PyPI's
    path layout, so two things get rewritten for all of them:

    1. the index registry line (``.../simple`` → ``pypi.org/simple``), and
    2. per-package download URLs — this proxy also *serves package files*
       through itself (``.../packages/...``), which a deployed container cannot
       reach. The proxy mirrors PyPI's path layout, so those re-point cleanly at
       ``files.pythonhosted.org/packages/...``. (Without this, the index line
       was clean but every wheel URL still pointed at the unreachable proxy and
       the app's package install failed.)

    Returns True if the file changed.
    """
    if not lock_path.exists():
        return False
    text = lock_path.read_text()
    original = text
    # Match any Databricks pypi-proxy env variant (dev, cloud, …) — a single
    # subdomain label before ``.databricks.com``. Non-Databricks mirrors
    # (Artifactory, etc.) don't match and are left for _warn_unknown_lock_mirrors.
    text = re.sub(
        r"https://pypi-proxy\.[\w-]+\.databricks\.com/simple",
        "https://pypi.org/simple",
        text,
    )
    text = re.sub(
        r"https://pypi-proxy\.[\w-]+\.databricks\.com/packages/",
        "https://files.pythonhosted.org/packages/",
        text,
    )
    if text == original:
        return False
    lock_path.write_text(text)
    return True


def _warn_unknown_lock_mirrors(lock_path: Path) -> None:
    """Warn about non-public package hosts ``_sanitize_uv_lock`` can't rewrite.

    The sanitizer only knows the Databricks dev proxy; any other internal
    mirror (Artifactory, a prod proxy variant) survives it, and the deployed
    container's ``uv sync`` will likely fail on it (#416). Warn — don't block —
    since the mirror may be reachable from the target environment.
    """
    if not lock_path.exists():
        return
    hosts = _doctor_mod.nonpublic_lock_hosts(lock_path.read_text())
    if not hosts:
        return
    click.echo(
        f"# WARNING: {lock_path.name} still resolves packages from non-public "
        f"host(s): {', '.join(hosts)}. There is no rewrite rule for them, so "
        "the deployed container's `uv sync` will likely fail. Re-point the "
        "lock at public PyPI manually (unset custom index env vars, then "
        "`uv lock`).",
        err=True,
    )


def _databrickscfg_profiles() -> list[str]:
    """Section names from ~/.databrickscfg (best-effort; includes DEFAULT)."""
    path = Path.home() / ".databrickscfg"
    if not path.exists():
        return []
    names = []
    for line in path.read_text(errors="ignore").splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            names.append(s[1:-1].strip())
    return names


_TOML_HEADER = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")


def _set_key_text(text: str, section: str, key: str, value: str) -> str:
    """Set ``key = "<value>"`` inside ``[section]`` of *text* only; add the section if missing.

    Raises ValueError if the result isn't valid TOML (the caller writes nothing)."""
    import tomllib

    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    line = f'{key} = "{escaped}"\n'
    lines = text.splitlines(keepends=True)
    headers = [(i, m.group(1)) for i, raw in enumerate(lines) if (m := _TOML_HEADER.match(raw))]
    start = next((i for i, name in headers if name == section), None)
    if start is None:
        body = "".join(lines)
        if body and not body.endswith("\n"):
            body += "\n"
        out = body + ("\n" if body else "") + f"[{section}]\n" + line
    else:
        end = next((i for i, _ in headers if i > start), len(lines))
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        hit = next((i for i in range(start + 1, end) if pattern.match(lines[i])), None)
        if hit is None:
            lines.insert(start + 1, line)
        else:
            lines[hit] = line
        out = "".join(lines)
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"setting {key} in [{section}] would not be valid TOML: {exc}") from exc
    return out


def _set_toml_key(path: Path, section: str, key: str, value: str) -> None:
    """Set ``key = "<value>"`` inside ``[section]`` only, creating the section/file if missing."""
    try:
        text = _set_key_text(path.read_text() if path.exists() else "", section, key, value)
    except ValueError as exc:
        raise click.ClickException(f"{path.name}: {exc}; edit it by hand.") from exc
    path.write_text(text)


def _save_to_pyproject(key: str, value: str, *, local: bool = False) -> bool:
    """Write ``key = "<value>"`` into the key's home table (sub-project 3b-1).

    ``local=True`` writes ``.apx.local`` ``[tool.apx]`` (gitignored, personal settings
    like ``profile``). Registration keys go to ``[tool.apx.deploy]``, dev keys to
    ``[tool.apx]``. A key with no TOML home returns False, as does a missing pyproject.
    """
    from ._inspection import DEV_KEYS, REGISTRATION_KEYS

    if local:
        _set_toml_key(Path.cwd() / ".apx.local", "tool.apx", key, value)
        return True
    target = Path.cwd() / "pyproject.toml"
    if not target.exists():
        return False
    home = "tool.apx.deploy" if key in REGISTRATION_KEYS else "tool.apx" if key in DEV_KEYS else None
    if home is None:
        return False
    _set_toml_key(target, home, key, value)
    return True

def _save_profile_to_pyproject(profile: str) -> bool:
    return _save_to_pyproject("profile", profile, local=True)


def _interactive_pick_profile() -> str | None:
    """Prompt the user to pick a ~/.databrickscfg profile, set it for this
    session, and offer to persist it to .apx.local. Returns the chosen profile
    name, or None when no profiles exist / not a TTY. Caller re-checks auth."""
    import sys
    if not sys.stdin.isatty():
        return None
    profiles = _list_databricks_profiles()
    if not profiles:
        return None
    click.echo("Databricks auth unresolved — pick a profile to use for this session:\n")
    for i, (name, host, valid) in enumerate(profiles, 1):
        status = "✓" if valid else " "
        short_host = host.replace("https://", "").split(".")[0] if host else ""
        click.echo(f"  {i:2}. {status} {name:<28} {short_host}")
    default = next((i for i, (_, _, v) in enumerate(profiles, 1) if v), 1)
    idx = click.prompt("\nChoose", type=click.IntRange(1, len(profiles)), default=default)
    chosen, _, _ = profiles[idx - 1]
    os.environ["DATABRICKS_CONFIG_PROFILE"] = chosen
    if _save_profile_to_pyproject(chosen):
        click.echo(f"  Saved profile '{chosen}' to .apx.local — future runs will use it automatically.\n")
    else:
        click.echo(f"  Using profile '{chosen}' for this session (export DATABRICKS_CONFIG_PROFILE={chosen} to make it permanent).\n")
    return chosen


def _preflight_databricks_auth() -> None:
    """Fail `apx-agent agents run`/`deploy` with dev-time guidance when auth is unresolved.

    Reads ``profile`` from ``[tool.apx]`` in the local pyproject.toml
    and applies it before the auth check so saved preferences are honoured
    automatically. When running in a TTY and auth still fails, shows a profile
    picker and offers to save the choice back to pyproject.toml.
    """
    from . import _doctor as _d

    # Apply a saved profile preference before running the auth check.
    if "DATABRICKS_CONFIG_PROFILE" not in os.environ:
        saved_profile = _read_apx_agent_config().get("profile")
        if saved_profile and isinstance(saved_profile, str):
            os.environ["DATABRICKS_CONFIG_PROFILE"] = saved_profile

    result = _d.check_databricks_auth()
    if result.status is _d.Status.FAIL:
        # Auth is ambiguous or unresolved — let the user pick a profile
        # interactively instead of just printing instructions and exiting.
        if _interactive_pick_profile():
            result = _d.check_databricks_auth()  # retry with the chosen profile

        if result.status is _d.Status.FAIL:
            raise click.ClickException(
                _fix_msg(
                    "Could not resolve Databricks authentication. This agent "
                    "connects to a workspace at startup.\n"
                    "Run `apx-agent doctor` for a full environment check.",
                    result.detail,
                    result.fix,
                )
            )

    # Also verify the token is actually accepted by the workspace.
    live = _d.check_databricks_workspace(auth_ok=True)
    if live.status is _d.Status.FAIL:
        raise click.ClickException(
            _fix_msg(
                "Databricks credentials resolved but workspace rejected the token. "
                "Re-run `databricks auth login` to refresh.\n"
                "Run `apx-agent doctor` for details.",
                live.detail,
                live.fix,
            )
        )


# ---------------------------------------------------------------------------
# CLI root
# ---------------------------------------------------------------------------


def _resolve_version() -> str:
    # Single source of truth: the audit module already resolves + caches the
    # installed version for the apx.harness.version trace attribute.
    from ._audit import _harness_version

    return _harness_version()


_MOVED_COMMANDS: dict[str, str] = {
    "scaffold":         "apx-agent agents scaffold",
    "run":              "apx-agent agents run",
    "stop":             "apx-agent agents stop",
    "deploy":           "apx-agent agents deploy",
    "apps":             "apx-agent agents apps",
    "info":             "apx-agent agents describe",
    "logs":             "apx-agent agents logs",
    "hot-swap":         "apx-agent agents hot-swap",
    "refresh-schema":   "apx-agent agents refresh-schema",
    "create-supervisor":"apx-agent agents create-supervisor",
    "list":             "apx-agent agents list  (or  apx-agent uc catalogs/schemas/tables/tools)",
    "trace":            "apx-agent traces list",
    "export-traces":    "apx-agent traces export",
    "eval-chain":       "apx-agent eval chain",
    "lint":             "apx-agent eval lint",
    "test":             "apx-agent eval test",
    "topology":         "apx-agent uc topology",
    "publish-tools":    "apx-agent uc publish",
    "mcp-config":       "apx-agent uc mcp-config",
    "publish":          "apx-agent agents publish",
}


class _ApxCommand(click.Command):
    """click.Command that auto-adds a universal ``--json`` alias.

    Any command exposing ``--format`` with ``json`` among its choices gets a
    ``--json`` shorthand (an alias writing to the same ``fmt`` dest via
    ``flag_value="json"``), so ``--json`` is THE consistent way to ask any
    apx-agent command for machine-readable output — without editing each
    handler. Commands whose ``--format`` has no ``json`` choice (e.g. a
    mermaid/graphviz diagram format) are left untouched.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        fmt = next(
            (p for p in self.params
             if isinstance(p, click.Option) and p.name == "fmt"
             and "json" in (getattr(p.type, "choices", None) or ())),
            None,
        )
        already = any("--json" in p.opts for p in self.params)
        if fmt is not None and not already:
            self.params.append(click.Option(
                ["--json", "fmt"], flag_value="json",
                help="Shorthand for --format json.",
            ))


_MODEL_SERVING_REMOVED = (
    "Model Serving was removed: apx deploys agents to Databricks Apps. Run apx-agent {command} --target apps."
)


def _reject_model_serving(command: str) -> Callable[[click.Context, click.Parameter, str | None], str | None]:
    """A --target callback: 'model-serving' is accepted for one release only to say where to go."""

    def _check(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
        if value == "model-serving":
            raise click.UsageError(_MODEL_SERVING_REMOVED.format(command=command))
        return value

    return _check


class _ApxGroup(click.Group):
    """click.Group that suggests the closest command on a typo, and gives a
    clear redirect for commands that moved to a sub-group."""

    # Every leaf command in an apx group gets the --json alias (see _ApxCommand).
    command_class = _ApxCommand

    def invoke(self, ctx):
        from ._tool_config import ToolConfigError

        try:
            return super().invoke(ctx)
        except ToolConfigError as exc:  # removed TOML tables surface as an Error: line
            raise click.ClickException(str(exc)) from exc

    def resolve_command(self, ctx, args):
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            cmd_name = args[0] if args else ""
            if cmd_name in _MOVED_COMMANDS:
                raise click.UsageError(
                    f"'{cmd_name}' moved.  Use:  {_MOVED_COMMANDS[cmd_name]}"
                ) from None
            matches = difflib.get_close_matches(
                cmd_name, self.list_commands(ctx), n=1
            )
            hint = f" Did you mean `{matches[0]}`?" if matches else ""
            raise click.UsageError(f"No such command '{cmd_name}'.{hint}") from None


def _stdio_is_interactive() -> bool:
    """True when both stdin and stdout are terminals — bare ``apx-agent`` drops
    into the shell only then, so scripts/CI keep the safe help-on-no-args
    behaviour (and never hang a REPL on a non-interactive stdin)."""
    import sys

    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


@click.group(cls=_ApxGroup, invoke_without_command=True)
@click.version_option(_resolve_version(), package_name="apx-agent", prog_name="apx")
@click.pass_context
def main(ctx: click.Context) -> None:
    """apx-agent — declarative agents on Databricks. See `apx-agent --help` for commands.

    Run with no command in a terminal to drop into the interactive shell.
    """
    if ctx.invoked_subcommand is not None:
        return
    # No subcommand: a terminal user gets the interactive shell; everything else
    # (pipes, scripts, CI) gets help, exactly as before.
    if _stdio_is_interactive():
        from ._shell import run_shell

        run_shell()
    else:
        click.echo(ctx.get_help())


# ---------------------------------------------------------------------------
# Sub-groups
# ---------------------------------------------------------------------------


@main.group(cls=_ApxGroup)
def agents() -> None:
    """Create, run, deploy, and manage agents."""


@agents.command("policies")
@click.argument("spec_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("action", type=click.Choice(("plan", "apply", "verify")))
@click.option("--profile", default=None, help="Explicit Databricks profile for apply/verify.")
def service_policies(spec_path: Path, action: str, profile: str | None) -> None:
    """Plan, apply, or verify Service Policies from SPEC_PATH.

    PLAN is side-effect-free. APPLY and VERIFY require an explicit profile and
    use only a verified native transport; unsupported Beta surfaces fail closed.
    """
    from ._service_policies_native import (
        UnavailableNativePolicyTransport,
        apply_native_policy_plan,
        build_native_policy_plan,
        verify_native_policy_plan,
    )
    from ._yaml_spec import load_spec

    if action != "plan" and not profile:
        raise click.UsageError("--profile <name> is required for apply and verify")
    try:
        config = load_spec(spec_path, strict=True)
        plan = build_native_policy_plan(config.service_policies)
        if action == "plan":
            click.echo(json.dumps({
                "native_mode": plan.native_mode.value,
                "operations": plan.operations,
                "unsupported": plan.unsupported,
                "declaration_fingerprint": plan.declaration_fingerprint,
            }, indent=2, sort_keys=True))
            return
        transport = UnavailableNativePolicyTransport()
        if action == "apply":
            receipt = apply_native_policy_plan(plan, transport=transport, profile=profile or "")
            click.echo(json.dumps(receipt.__dict__, indent=2, sort_keys=True, default=str))
        else:
            verification = verify_native_policy_plan(plan, transport=transport, profile=profile or "")
            click.echo(json.dumps(verification.__dict__, indent=2, sort_keys=True, default=str))
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@main.group(cls=_ApxGroup)
def traces() -> None:
    """Inspect, annotate, and export MLflow traces."""


@main.group("eval", cls=_ApxGroup)
def eval_group() -> None:
    """Evaluate agent quality — run evals, chain-evals, lint, and test."""


@main.group(cls=_ApxGroup)
def uc() -> None:
    """Browse and publish Unity Catalog resources."""


@main.group(cls=_ApxGroup)
def omnigent() -> None:
    """Score managed Omnigent Workflows against the governed-workflow bar."""


@omnigent.command("check")
@click.option("--base-url", default=None, help="Managed Omnigent endpoint URL (env APX_OMNIGENT_BASE_URL).")
@click.option("--token", default=None, help="Bearer token for the endpoint (env APX_OMNIGENT_TOKEN).")
@click.option("--workflow-id", default=None, help="Test workflow to check (env APX_OMNIGENT_WORKFLOW_ID).")
@click.option("--run-id", default=None, help="Run to inspect for read-only checks (env APX_OMNIGENT_RUN_ID).")
@click.option("--catalog", default=None, help="Unity Catalog for any tables (env APX_OMNIGENT_CATALOG).")
@click.option("--schema", "schema_name", default=None, help="Schema for any tables (env APX_OMNIGENT_SCHEMA).")
@click.option("--write-mode", is_flag=True, default=False, help="Run checks that create, start or modify runs and definitions.")
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default="omnigent-conformance",
    help="Directory for the JSON and markdown scorecard.",
)
def omnigent_check(
    base_url: str | None,
    token: str | None,
    workflow_id: str | None,
    run_id: str | None,
    catalog: str | None,
    schema_name: str | None,
    write_mode: bool,
    output_dir: Path,
) -> None:
    """Run the Omnigent conformance suite and write a met/partial/not-met scorecard.

    Read-only by default: only GET calls are made. Write-mode checks run only
    with --write-mode (or APX_OMNIGENT_WRITE_MODE=1) and otherwise report
    skipped. See docs/running/omnigent-conformance.md.
    """
    from ._omnigent_conformance import (
        ApiError,
        ConfigError,
        HttpOmnigentClient,
        config_from_env,
        run_checks,
        summarize,
        write_scorecard,
    )

    try:
        config = config_from_env(
            os.environ,
            base_url=base_url,
            token=token,
            workflow_id=workflow_id,
            run_id=run_id,
            catalog=catalog,
            schema_name=schema_name,
            write_mode=write_mode,
        )
    except ConfigError as exc:
        raise click.ClickException(
            f"missing configuration: {'; '.join(exc.problems)} "
            "(see docs/running/omnigent-conformance.md)"
        ) from exc
    client = HttpOmnigentClient(config.base_url, config.token, timeout_s=config.timeout_s)
    try:
        client.get_info()
    except ApiError as exc:
        if exc.status != 404:  # 404: an older surface without /v1/info; checks report what they find
            raise click.ClickException(
                f"cannot reach the managed Omnigent endpoint ({exc}); "
                "check APX_OMNIGENT_BASE_URL and APX_OMNIGENT_TOKEN"
            ) from exc
    results = run_checks(client, config)
    paths = write_scorecard(results, output_dir, write_mode=config.write_mode)
    for result in results:
        click.echo(f"{result.spec.check_id:6s} {result.verdict.value:8s} {result.spec.title}")
    counts = summarize(results)
    click.echo(
        f"met {counts['met']}, partial {counts['partial']}, not met {counts['not_met']}, "
        f"skipped {counts['skipped']} of {counts['total']}"
    )
    click.echo(f"scorecard: {paths.json_path} and {paths.markdown_path}")


@main.group(cls=_ApxGroup)
def workflow() -> None:
    """Validate and compile declarative workflow specs."""


@workflow.command("validate")
@click.argument("spec_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def workflow_validate(spec_path: Path) -> None:
    """Validate a declarative workflow spec (offline; no workspace calls)."""
    from ._workflow_spec import WorkflowSpecError, load_workflow_spec

    try:
        spec = load_workflow_spec(spec_path)
    except (WorkflowSpecError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"valid: {spec.name} ({len(spec.steps)} steps)")


@workflow.command("compile")
@click.argument("spec_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Also write just the platform payload JSON to this path.")
def workflow_compile(spec_path: Path, output: Path | None) -> None:
    """Compile a workflow spec to an Omnigent saved-workflow payload (dry-run, offline).

    Prints the POST /v1/workflows body plus every declared field the platform
    format cannot represent yet. Nothing is sent anywhere.
    """
    from ._workflow_spec import WorkflowSpecError, compile_workflow, load_workflow_spec

    try:
        result = compile_workflow(load_workflow_spec(spec_path))
    except (WorkflowSpecError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    report = {
        "payload": result.payload,
        "unsupported": [{"path": field.path, "reason": field.reason} for field in result.unsupported],
    }
    if output is not None:
        output.write_text(json.dumps(result.payload, indent=2) + "\n", encoding="utf-8")
    click.echo(json.dumps(report, indent=2))


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------


@main.command()
def version() -> None:
    """Print the installed apx-agent version."""
    try:
        v = importlib.metadata.version("apx-agent")
    except importlib.metadata.PackageNotFoundError:
        v = "dev (editable install)"
    click.echo(v)


def _describe_param(param: click.Parameter) -> dict[str, Any]:
    """One option/argument as a JSON-serializable descriptor."""
    ptype = getattr(param, "type", None)
    type_name = getattr(ptype, "name", "text") if ptype is not None else "text"
    default = param.default
    # Keep defaults JSON-safe — callables / sentinels become their repr.
    if callable(default) or not isinstance(default, (str, int, float, bool, type(None))):
        default = None if default is None else repr(default)
    out: dict[str, Any] = {
        "name": param.name,
        "kind": "argument" if isinstance(param, click.Argument) else "option",
        "flags": list(param.opts) + list(param.secondary_opts),
        "type": type_name,
        "required": bool(param.required),
        "is_flag": bool(getattr(param, "is_flag", False)),
        "default": default,
        "help": getattr(param, "help", None),
    }
    choices = getattr(ptype, "choices", None)
    if type_name == "choice" and choices:
        out["choices"] = list(choices)
    envvar = getattr(param, "envvar", None)
    if envvar:
        out["envvar"] = envvar
    return out


def _describe_command(cmd: click.Command, ctx: click.Context) -> dict[str, Any]:
    """Recursively describe a click Command/Group as a JSON tree."""
    node: dict[str, Any] = {"help": cmd.get_short_help_str(limit=200) or None}
    params = [p for p in cmd.params if not (isinstance(p, click.Option) and p.name == "help")]
    if params:
        node["params"] = [_describe_param(p) for p in params]
    if isinstance(cmd, click.Group):
        sub: dict[str, Any] = {}
        for name in sorted(cmd.list_commands(ctx)):
            child = cmd.get_command(ctx, name)
            if child is not None and not child.hidden:
                sub[name] = _describe_command(child, ctx)
        node["commands"] = sub
    return node


@main.command("describe-cli")
def describe_cli() -> None:
    """Emit the entire CLI command tree as JSON — every command, flag, type,
    default, and one-line help in one document.

    A machine-readable manifest so an AI agent (or any tool) can discover the
    full surface in a single call instead of crawling `--help` screens.
    """
    ctx = click.Context(main, info_name="apx")
    tree = _describe_command(main, ctx)
    tree["name"] = "apx"
    tree["version"] = _resolve_version()
    click.echo(json.dumps(tree, indent=2))


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

_GLYPH = {
    _doctor_mod.Status.OK: "✓",
    _doctor_mod.Status.WARN: "⚠",
    _doctor_mod.Status.FAIL: "✗",
    _doctor_mod.Status.SKIP: "-",
}


@main.command()
@click.option("--offline", is_flag=True, help="Skip the live workspace check.")
@click.option("--json", "as_json", is_flag=True, help="Emit checks as JSON.")
@click.option("--durable", is_flag=True, help="Also check readiness for the native durable_agent_server runtime (offline).")
def doctor(offline: bool, as_json: bool, durable: bool) -> None:
    """Diagnose the apx-agent environment: tools, auth, and project layout.

    Runs a live workspace round-trip by default; pass --offline to skip it.
    Exits non-zero if any check fails.
    """
    # Honour a saved profile preference, then run once. If Databricks auth is
    # the only thing blocking and we're interactive, let the user pick a profile
    # and re-run — so `doctor` fixes the common "ambiguous profile" case in place.
    if "DATABRICKS_CONFIG_PROFILE" not in os.environ:
        saved = _read_apx_agent_config().get("profile")
        if isinstance(saved, str) and saved:
            os.environ["DATABRICKS_CONFIG_PROFILE"] = saved

    groups = _doctor_mod.run_checks(Path.cwd(), online=not offline, durable=durable)
    auth_failed = any(
        c.name == "Databricks auth" and c.status is _doctor_mod.Status.FAIL
        for _g, cs in groups for c in cs
    )
    if auth_failed and _interactive_pick_profile():
        groups = _doctor_mod.run_checks(Path.cwd(), online=not offline, durable=durable)

    fails = sum(
        1 for _g, cs in groups for c in cs if c.status is _doctor_mod.Status.FAIL
    )
    warns = sum(
        1 for _g, cs in groups for c in cs if c.status is _doctor_mod.Status.WARN
    )

    if as_json:
        payload = {
            group: [
                {
                    "name": c.name,
                    "status": c.status.value,
                    "detail": c.detail,
                    "fix": c.fix,
                }
                for c in checks
            ]
            for group, checks in groups
        }
        click.echo(json.dumps(payload, indent=2))
        sys.exit(1 if fails else 0)

    for group, checks in groups:
        click.echo(group)
        for c in checks:
            click.echo(f"  {_GLYPH[c.status]} {c.name}: {c.detail}")
            if c.fix and c.status in (_doctor_mod.Status.FAIL, _doctor_mod.Status.WARN):
                click.echo(f"      Fix: {c.fix}")
    click.echo("")
    _maybe_apply_genie_grants(offline=offline)
    if fails:
        click.echo(
            f"{fails} failed, {warns} warning(s). "
            "Fix the ✗ items, then re-run `apx-agent doctor`."
        )
        sys.exit(1)
    click.echo(f"All clear ({warns} warning(s)).")


def _maybe_apply_genie_grants(*, offline: bool) -> None:
    """Offer to run the table/volume GRANTs doctor printed (interactive TTY only, #1315).

    The statements run as the invoking user, only on an explicit yes. There is
    no prompt in CI, on a non-TTY, offline, or under ``--json`` (the JSON
    branch exits before this runs), and none when nothing is missing.
    """
    from . import _genie_access  # noqa: PLC0415

    plan = _genie_access.last_grant_plan()
    if plan is None or not plan.statements:
        return
    if offline or os.environ.get("CI") or not _stdio_is_interactive():
        return
    if not click.confirm("Apply these grants now?", default=False):
        return
    from ._defaults import _make_workspace_client  # noqa: PLC0415

    for outcome in _genie_access.apply_grant_plan(_make_workspace_client(), plan):
        click.echo(f"  {outcome.detail}: {outcome.statement}" if outcome.ok
                   else f"  FAILED: {outcome.statement} — {outcome.detail}")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _resolve_active_profile() -> str | None:
    """The Databricks profile apx-agent would use, resolved offline.

    Mirrors the precedence the commands apply: explicit env var first, then a
    saved ``.apx.local`` preference. Returns None when neither is set (the SDK
    falls back to DEFAULT). No network call — safe to call from a shell prompt.
    """
    env = os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if env:
        return env
    saved = _read_apx_agent_config().get("profile")
    return saved if isinstance(saved, str) and saved else None


def _project_name(cwd: Path) -> str | None:
    """The agent's name from agent.py (read statically, never imported), else the TOML's."""
    from ._inspection import static_agent_setting

    toml = _read_apx_agent_config(cwd / "pyproject.toml")
    # TOML first, the same precedence as _with_agent_settings (one answer for status and deploy).
    return toml.get("name") or static_agent_setting(cwd / "agent.py", "name")


def _status_prompt_string(cwd: Path) -> str:
    """Compact ``apx:name(target) ▸ profile`` context string for a shell prompt.

    Offline and never raises — a broken prompt is worse than an empty one.
    Shared by ``status --prompt`` and the interactive ``apx-agent shell``.
    """
    try:
        from . import _doctor as _d

        in_project = _d._is_apx_project(cwd)
        profile = _resolve_active_profile()
        name = _project_name(cwd) if in_project else None
        target = _detect_target(cwd).target if in_project else None
        parts = []
        if in_project:
            parts.append(f"apx:{name}({target})" if name else f"apx({target})")
        else:
            parts.append("apx")
        if profile:
            parts.append(f"▸ {profile}")
        return " ".join(parts)
    except Exception:
        return "apx"


@main.command()
@click.option(
    "--prompt", "as_prompt", is_flag=True,
    help="Emit a compact one-line summary for a shell prompt (offline, never errors).",
)
@click.option(
    "--json", "as_json", is_flag=True,
    help="Emit a machine-readable orientation payload (profile, project, declared "
         "agents, suggested next commands) — one call for an AI agent to get its bearings.",
)
@click.option(
    "--bundle-target", default=None,
    help="Read workspace deploy state for this DAB target (dev / staging / prod).",
)
@click.option(
    "--profile", default=None,
    help="Databricks CLI / SDK profile for workspace deploy state.",
)
@click.option("--json-output", is_flag=True, help="Emit deploy state as JSON.")
def status(
    as_prompt: bool,
    as_json: bool,
    bundle_target: str | None,
    profile: str | None,
    json_output: bool,
) -> None:
    """Show the active profile and project context — offline, no API call.

    Run on demand to confirm what you're pointed at before deploying. Pass
    --prompt for a compact one-liner you can wire into your shell prompt, or
    --json for a full orientation payload (what's declared here + next steps).
    """
    if bundle_target is not None or profile is not None or json_output:
        _show_deploy_state_status(bundle_target or "dev", profile, json_output)
        return

    from . import _doctor as _d

    cwd = Path.cwd()
    in_project = _d._is_apx_project(cwd)
    profile = _resolve_active_profile()
    name = _project_name(cwd) if in_project else None
    target = _detect_target(cwd).target if in_project else None

    if as_json:
        agents_here = _discover_local_agents(cwd) if in_project else []
        if not in_project:
            nxt = ["apx-agent agents scaffold <NAME>   # create a new agent project"]
        else:
            nxt = [
                "apx-agent agents list --local   # agents declared here (offline)",
                "apx-agent agents describe        # introspect the agent's tools/resources",
                "apx-agent doctor                 # full environment + auth check",
                "apx-agent agents deploy          # deploy to the workspace",
            ]
        payload: dict[str, Any] = {
            "profile": profile,
            "harness_version": _resolve_version(),
            "in_project": in_project,
            "cwd": str(cwd),
            "project": None if not in_project else {
                "name": name,
                "target": target,
                "agents": agents_here,
            },
            "next": nxt,
        }
        click.echo(json.dumps(payload, indent=2, default=str))
        return

    if as_prompt:
        click.echo(_status_prompt_string(cwd))
        return

    click.echo(f"profile: {profile or 'DEFAULT (unset — may be ambiguous)'}")
    if in_project:
        click.echo(f"project: {name or '(unnamed)'}")
        click.echo(f"target:  {target}")
    else:
        click.echo(f"project: none ({cwd} is not an apx project)")
    click.echo(f"harness: {_resolve_version()}")
    click.echo("\nRun `apx-agent doctor` for a full environment check.")


@main.command()
def shell() -> None:
    """Interactive REPL — be *in* apx, not firing one-off commands.

    Run any apx-agent command without the prefix (``status``, ``agents list
    --local``, ``doctor`` …), with an ambient context prompt (project ▸
    profile), tab-completion of the whole command tree, history, and ``cd`` to
    move between projects. Ctrl-D or ``exit`` to leave.
    """
    from ._shell import run_shell

    run_shell()


# ---------------------------------------------------------------------------
# scaffold
# ---------------------------------------------------------------------------








_SCAFFOLD_GITIGNORE = """\
__pycache__/
*.pyc
.venv/
.env
.env.local
mlruns/
.databricks/
.apx-builder.json
# `agents run` (agentbricks dev) artifacts — uv.lock stays tracked; the run
# path re-points it at public PyPI on exit when a recognized proxy leaked in.
app.agentbricksdev.yaml
.agentbricks/mlflow.db
.agentbricks/mlflow-server.log
"""




# ---------------------------------------------------------------------------
# Databricks Apps scaffold templates
#
# These use ``<APP_NAME>`` placeholders (not ``{name}``) because the
# ``databricks.yml`` body contains literal ``${...}`` bundle interpolation
# that would collide with Python ``.format`` braces. Substitution is done
# with ``str.replace`` instead.
# ---------------------------------------------------------------------------


_SCAFFOLD_APPS_PYPROJECT = '''\
[project]
name = "<APP_NAME>"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    # APX owns the supported MLflow range through its eval extra.
    # LangGraph and the chat dependencies are included in the base package.
    <APX_AGENT_DEP>
    # Add your agent's deps here
]

[project.scripts]
quickstart = "scripts.quickstart:main"

[dependency-groups]
dev = [
    "pytest>=8.0",
]

<APX_AGENT_SOURCE>
<DEPLOY_BLOCK># Runtime settings (model, target, session, ...) live on the agent in agent.py.
# Declare tools with Python factories in tools/ and import them in agent.py.
# Pass them to tools=[...] (or extra_tools=[...] for DataAgent).
# See docs/tools/overview.md. AgentKit's agent.toml is generated at build time.
'''

_SCAFFOLD_APPS_TEST_IMPORT = '''\
"""Smoke test — keeps CI green on a fresh scaffold."""

from __future__ import annotations


def test_agent_importable() -> None:
    from agent import agent

    assert agent is not None
    assert agent.name == "<APP_NAME>"
'''


_SCAFFOLD_APPS_AGENT = '''\
"""<APP_NAME> — apx-agent root agent (ADK-style top-level definition).

Generated by ``apx-agent agents scaffold <APP_NAME> --target apps``.

Edit this file to define your agent. ``agent`` is the canonical top-level
symbol that ``agent_server/start_server.py`` imports + wraps for the
Databricks Apps runtime.

The Apps runtime boilerplate — ``compile_to_responses_agent``,
``@invoke()`` / ``@stream()`` registration, MCP mounting — lives in
``agent_server/start_server.py`` so this file stays focused on the
agent's behavior.
"""
from __future__ import annotations

import os

from apx_agent import DataAgent

<EXAMPLE_TOOL>
# A governed data agent over ``<CATALOG>.<SCHEMA>`` (schema baked at scaffold
# time — no runtime discovery needed). It answers questions grounded in that
# schema and queries via a SQL tool that runs as the calling user.
#
# Make it your own:
#   * point it at your own data:  re-scaffold with --catalog/--schema
#   * re-scaffold to refresh the baked schema:  apx-agent agents scaffold <name> --catalog <c>
#   * add ``genie_space=...`` / ``vector_index=...`` for Genie or Vector Search
#   * or drop back to a plain ``Agent(tools=[...])`` with your own ``@tool``s
#
# APX_CATALOG/APX_SCHEMA (set per DAB target — see README "Promoting to
# another environment") override the scaffolded default below, so the same
# agent.py can run against a different catalog/schema per environment.
_CATALOG = "<CATALOG>"
_SCHEMA = "<SCHEMA>"

agent = DataAgent(
    os.environ.get("APX_CATALOG", _CATALOG),
    os.environ.get("APX_SCHEMA", _SCHEMA)<EXTRA_TOOLS>,
    name="<APP_NAME>"<INSTRUCTIONS_ARG><KNOWLEDGE_ARG><SETTINGS_ARG>,
)
'''


_SCAFFOLD_APPS_AGENT_BASE = '''\
"""<APP_NAME> — apx-agent root agent.

Generated by ``apx-agent agents scaffold <APP_NAME> --template base``.

Edit this file to define your agent. ``agent`` is the symbol
``agent_server/start_server.py`` imports and wires into the
Databricks Apps runtime.
"""
from __future__ import annotations

from apx_agent import LlmAgent


# Define your tools here. A tool is any typed Python function with a docstring.
#
# Example:
#   def search_docs(query: str) -> str:
#       """Search internal documentation for a given query."""
#       return "..."
#
# Then add it: LlmAgent(tools=[search_docs], ...)

agent = LlmAgent(
    tools=[],
    instructions=<INSTRUCTIONS_VALUE>,
    name="<APP_NAME>"<SETTINGS_ARG>,
)
'''


_SCAFFOLD_APPS_AGENT_COWORKER = '''\
from __future__ import annotations

import os

from apx_agent import CoworkerAgent

<EXAMPLE_TOOL>
# APX_CATALOG/APX_SCHEMA (set per DAB target — see README "Promoting to
# another environment") override the scaffolded default below, so the same
# agent.py can run against a different catalog/schema per environment.
_CATALOG = "<CATALOG>"
_SCHEMA = "<SCHEMA>"

# Add memory="persistent" to remember facts and context across sessions.
agent = CoworkerAgent(
    os.environ.get("APX_CATALOG", _CATALOG),
    os.environ.get("APX_SCHEMA", _SCHEMA)<EXTRA_TOOLS><PERSONA_ARG><JOIN_KEY_ARG><OBJECTIVE_ARG>,
    name="<APP_NAME>"<INSTRUCTIONS_ARG><KNOWLEDGE_ARG><SETTINGS_ARG>,
)
'''


_SCAFFOLD_APPS_START_SERVER = '''\
"""FastAPI entry point for Databricks Apps — AUTO-GENERATED by apx-agent agents scaffold.

Don't edit this file. Edit ``../agent.py`` instead — that's where your
agent lives. This file wires it into the Databricks Apps runtime:

  * Imports your ``agent`` from the top-level ``agent.py``.
  * Compiles it to the MLflow ResponsesAgent contract.
  * Registers ``@invoke`` / ``@stream`` handlers.
  * Mounts apx-agent's ``/mcp`` + ``/.well-known/agent.json`` + ``/health``
    so Genie / Genie Code can consume the same agent.
  * Mounts ``/readyz`` — a capability self-test that proves the agent answers
    and traces (used by ``apx-agent agents deploy`` as a readiness gate).
  * Mounts the Dev UI at ``/_apx/*`` (Chat, Discover, Edit, Probe, …) via
    ``mount_mcp_endpoints`` — available on deployed Apps behind SSO.

Run via ``python -m agent_server.start_host`` (driven by ``databricks.yml`` on deploy).
"""

from __future__ import annotations

import os

from mlflow.genai.agent_server import AgentServer, invoke, stream

from apx_agent import compile_to_responses_agent, mount_mcp_endpoints, mount_readyz
from apx_agent._defaults import _make_workspace_client
from apx_agent._inspection import _load_agent_config
from apx_agent._memory_wiring import resolve_conversation_store
from apx_agent._mlflow_tracing import autolog_if_env
from apx_agent._wiring import finalize_agent

# Enable MLflow LangChain/LangGraph auto-tracing when APX_AGENT_MLFLOW_AUTOLOG
# is set (databricks.yml sets it on deploy). Must run before the agent's
# LangChain components are built/invoked.
autolog_if_env()

# Import the user's agent from the top-level module.
from agent import agent

# Default foundation model when APX_MODEL is unset: the value the scaffold's
# app.yaml sets (apx_agent.cli._APPS_DEFAULT_MODEL). Override via APX_MODEL.
DEFAULT_MODEL = "databricks-claude-sonnet-4-6"
MODEL = os.environ.get("APX_MODEL", DEFAULT_MODEL)

_ws = _make_workspace_client()
# Load pyproject.toml config and fully finalize the agent so its declared
# settings (memory, session, tools, guardrails) are honoured on Apps deploy —
# not just when served via create_app().
_agent_config = _load_agent_config()
finalize_agent(agent, _agent_config, ws=_ws)
# Conversation store: config-driven (Lakebase via session in the project's settings)
# when declared; otherwise an in-process store so multi-turn threading and the
# dev UI History panel work out of the box. In-memory state resets on restart —
# declare a session block for durable history.
_conversation_store = resolve_conversation_store(_agent_config, _ws, agent=agent)
if _conversation_store is None:
    from apx_agent import InMemoryConversationStore
    _conversation_store = InMemoryConversationStore()
# agent_id must match the name the dev-UI History panel filters by
# (the pyproject name in [tool.apx.deploy]) or conversations stay invisible.
_invoke_fn, _stream_fn = compile_to_responses_agent(
    agent,
    model=MODEL,
    conversation_store=_conversation_store,
    agent_id=_agent_config.name if _agent_config else os.environ.get("APX_AGENT_NAME"),
)


# Async bridge: AgentServer calls sync handlers directly ON the event
# loop, so a slow tool would block every other request on the replica
# (other sessions, the dev UI, /health). These wrappers run the sync
# agent work on worker threads instead — see apx_agent._async_bridge.
from apx_agent import make_async_invoke, make_async_stream

non_streaming = invoke()(make_async_invoke(_invoke_fn))
streaming = stream()(make_async_stream(_stream_fn))


server = AgentServer(agent_type="ResponsesAgent")
app = server.app

mount_mcp_endpoints(app, agent)
mount_readyz(app, agent)

app.state.workspace_client = _ws
app.state.conversation_store = _conversation_store


if __name__ == "__main__":
    server.run("agent_server.start_server:app")
'''


_SCAFFOLD_APPS_QUICKSTART = '''\
"""quickstart — one-shot setup for the <APP_NAME> Apps deploy.

Creates the MLflow experiment for tracing and writes its ID to .env.
Reports Lakebase memory/session backend status if configured.
Safe to re-run; idempotent.
"""
from apx_agent.bootstrap import (
    init_apps_experiment,
    provision_lakehouse_observability,
    provision_memory_backends,
)


def main() -> None:
    path, exp_id = init_apps_experiment(<TRACE_LOCATION_ARGS>)
    print(f"MLflow experiment: {path} (id={exp_id})")

    for line in provision_lakehouse_observability(<TRACE_LOCATION_ARGS>):
        print(line)

    for line in provision_memory_backends():
        print(line)


if __name__ == "__main__":
    main()
'''


_SCAFFOLD_MEMORY_HINT = '''
# Uncomment to enable persistent memory on a managed memory store,
# passing it as an argument to the agent constructor above:
# memory={"type": "managed", "store_name": "agent-memory"}
'''

# Spliced into databricks.yml's `variables:`/`config.env:` blocks only when
# the scaffold actually has a catalog/schema (#323) — a base LlmAgent
# scaffold gets no dead config. <CATALOG>/<SCHEMA> inside these blocks are
# resolved by _scaffold_apps's `_sub()`, same as everywhere else in the
# template — see the CATALOG_SCHEMA_*_BLOCK replace calls added there.
_SCAFFOLD_CATALOG_SCHEMA_VARS_BLOCK = '''\
  catalog:
    description: |
      Unity Catalog catalog this agent is grounded in. Override per
      environment via `targets.<name>.variables.catalog` in this file —
      see README "Promoting to another environment".
    default: <CATALOG>
  schema:
    description: |
      Unity Catalog schema this agent is grounded in. Override per
      environment via `targets.<name>.variables.schema` in this file —
      see README "Promoting to another environment".
    default: <SCHEMA>
'''

_SCAFFOLD_CATALOG_SCHEMA_ENV_BLOCK = '''\
          - name: APX_CATALOG
            value: ${var.catalog}
          - name: APX_SCHEMA
            value: ${var.schema}
          - name: MLFLOW_TRACING_SQL_WAREHOUSE_ID
            value: ${var.mlflow_tracing_sql_warehouse_id}
'''


_SCAFFOLD_APX_OBSERVABILITY_SQL = '''\
-- APX lakehouse observability read model.
-- Generated for MLflow UC trace prefix: <TRACE_TABLE_PREFIX>
--
-- Run this after quickstart has created the MLflow UC trace location and at
-- least one trace has landed, so <TRACE_TABLE_PREFIX>_trace_unified exists.

CREATE TABLE IF NOT EXISTS `<CATALOG>`.`<SCHEMA>`.`apx_agent_events` (
  event_time TIMESTAMP NOT NULL,
  event_type STRING NOT NULL,
  trace_id STRING,
  span_id STRING,
  agent_name STRING,
  agent_version STRING,
  session_id STRING,
  principal_hash STRING,
  route_id STRING,
  tool_name STRING,
  policy_id STRING,
  decision STRING,
  status STRING,
  latency_ms DOUBLE,
  payload_json STRING
) USING DELTA
TBLPROPERTIES (
  delta.enableChangeDataFeed = true
);

CREATE OR REPLACE VIEW `<CATALOG>`.`<SCHEMA>`.`apx_agent_timeline` AS
WITH span_rows AS (
  SELECT
    span.time AS event_time,
    'span' AS row_type,
    u.trace_id,
    span.span_id,
    span.parent_span_id,
    COALESCE(CAST(u.tags['apx.agent.name'] AS STRING), span.attributes:['apx.agent.name']::STRING) AS agent_name,
    COALESCE(CAST(u.tags['apx.agent.version'] AS STRING), span.attributes:['apx.agent.version']::STRING) AS agent_version,
    COALESCE(CAST(u.tags['apx.session.id'] AS STRING), span.attributes:['apx.session.id']::STRING) AS session_id,
    NULL AS event_type,
    span.name AS span_name,
    span.attributes:['apx.tool.name']::STRING AS tool_name,
    span.attributes:['apx.governance.policy_id']::STRING AS policy_id,
    span.attributes:['apx.governance.action']::STRING AS decision,
    span.status.code AS status,
    (span.end_time_unix_nano - span.start_time_unix_nano) / 1000000.0 AS latency_ms,
    TO_JSON(span.attributes) AS payload_json
  FROM `<CATALOG>`.`<SCHEMA>`.`<TRACE_TABLE_PREFIX>_trace_unified` u
  LATERAL VIEW OUTER explode(u.spans) exploded AS span
),
event_rows AS (
  SELECT
    event_time,
    'apx_event' AS row_type,
    trace_id,
    span_id,
    NULL AS parent_span_id,
    agent_name,
    agent_version,
    session_id,
    event_type,
    NULL AS span_name,
    tool_name,
    policy_id,
    decision,
    status,
    latency_ms,
    payload_json
  FROM `<CATALOG>`.`<SCHEMA>`.`apx_agent_events`
)
SELECT * FROM span_rows
UNION ALL
SELECT * FROM event_rows;
'''

# ``artifacts.default.build`` body for the scaffold template: the shared copy
# commands from _project_yml with the scaffold's own explanatory comments.
_SCAFFOLD_APPS_BUILD_SCRIPT = (
    "      mkdir -p .build\n"
    "      # User-authored: top-level agent.py (+ optional tools.py, sub_agents/).\n"
    + _APP_BUILD_USER_FILES
    + "      # Framework boilerplate + project files (don't edit agent_server/).\n"
    + _APP_BUILD_FRAMEWORK_FILES
    + "      # pyproject.toml and uv.lock are written by apx-agent agents deploy (wheel-pinned).\n"
    "      # Do NOT copy them here — bundle deploy re-runs this script and would\n"
    "      # overwrite the rewritten versions.\n"
)

# The shared Databricks Apps bundle pieces (copied files, app resource fields,
# config command/env) come from _project_yml — one canonical copy. They are
# spliced in at import; the remaining <...> placeholders are resolved per
# scaffold run by _sub.
_SCAFFOLD_APPS_DATABRICKS_YML = (
    '''\
bundle:
  name: <APP_NAME>

# The root apx-agent ``.gitignore`` excludes ``**/.build/`` because that
# directory is built from source by ``databricks bundle deploy`` — checking
# it in would leak wheels + duplicated source. But DAB sync honors
# ``.gitignore`` when uploading, which means the staging tree referenced by
# ``source_code_path: ./.build`` would be empty inside the App container.
# ``sync.include`` overrides the ignore for this one path so the bundle can
# upload the staged tree without un-ignoring it everywhere else.
sync:
  include:
    - .build/**

variables:
  workspace_user:
    description: User who owns the experiment
    default: ${workspace.current_user.userName}
  llm_endpoint_name:
    description: Foundation model endpoint the agent calls.
    default: databricks-claude-sonnet-4-6
  mlflow_experiment_id:
    description: |
      MLflow experiment ID for tracing. quickstart/deploy resolve it once and
      bind the same experiment to the App resource and runtime environment.
    default: ""
  mlflow_tracing_sql_warehouse_id:
    description: |
      SQL warehouse used for MLflow UC trace table grants and the generated
      APX observability timeline. Filled from MLFLOW_TRACING_SQL_WAREHOUSE_ID
      or a workspace warehouse when scaffold can discover one.
    default: "<TRACE_WAREHOUSE_DEFAULT>"
  apx_git_sha:
    description: |
      Git commit the deploy was cut from. Injected automatically by
      `apx-agent agents deploy --target apps` so every trace the app emits carries
      an apx.git_sha tag and `canary analyze` can attribute traffic per
      version (issue #404). Leave the default.
    default: unversioned
  apx_model_version:
    description: |
      UC registered-model version this app serves, when known BEFORE the
      deploy (e.g. a promote re-deploy: --var apx_model_version=7). The
      first deploy of a version registers UC AFTER the app is live, so
      apx.git_sha is the correlation key until a version is known.
    default: unregistered
<CATALOG_SCHEMA_VARS_BLOCK>

# ``artifacts.default.build`` packages the deploy bundle into ``./.build``.
# ``apx-agent agents deploy --target apps`` runs this script BEFORE ``bundle validate`` so
# the DAB validator sees a populated source dir. Manually copying the
# apx-agent wheel into the project keeps the App container's ``uv sync``
# off the public index — apx-agent agents deploy handles the wheel build for you when
# ``[tool.uv.sources].apx-agent`` references a local path.
artifacts:
  default:
    build: |
<APPS_BUILD_SCRIPT>

resources:
  apps:
    <APP_NAME>:
      name: <WORKSPACE_APP_NAME>
      description: <APP_NAME> apx-agent
<APP_SOURCE_CODE_PATH>
      # OAuth scopes the forwarded user (OBO) token carries, so governed tools
      # run AS the calling user. The iam.* defaults are always granted and must
      # NOT be listed here. `sql` is what DataAgent / sql_tool / uc_function_tool
      # need; add `genie` for genie_tool and `vector-search`
      # for vector_search_tool. (Changing scopes requires users to re-authorize.)
<APP_USER_API_SCOPES>
      # Deploy adds ResourceSpec entries here. The chat model is not one of
      # them: get_llm calls it through Unity Catalog AI Gateway (the
      # ai-gateway scope above), not a serving_endpoint CAN_QUERY grant.
      # APX_MODEL still carries the model name.
      resources: []

      # NOTE: the DAB schema for ``apps.<name>.config`` uses ``env`` (a list
      # of {name, value} dicts) — NOT ``env_variables``. ``bundle validate``
      # warns about unknown keys, so keep this aligned.
      config:
<APP_CONFIG_COMMAND>
        env:
<APP_BASE_ENV>
          - name: APX_AGENT_NAME
            value: <APP_NAME>
          - name: APX_RUNTIME
            value: apps
          - name: APX_GIT_SHA
            value: ${var.apx_git_sha}
          - name: APX_MODEL_VERSION
            value: ${var.apx_model_version}
<CATALOG_SCHEMA_ENV_BLOCK>

targets:
  # Laptop / local deploys only — CI never uses ``dev``.
  dev:
    mode: development
    default: true
  # CI staging (PR main → release). Point at a non-prod workspace via
  # DATABRICKS_HOST_STAGING / CLIENT_ID / CLIENT_SECRET in CI secrets.
  staging:
    mode: production
    resources:
      apps:
        <APP_NAME>:
          name: <WORKSPACE_APP_NAME>-staging
  prod:
    mode: production
    resources:
      apps:
        <APP_NAME>:
          name: <WORKSPACE_APP_NAME>
'''
    .replace("<APPS_BUILD_SCRIPT>\n", _SCAFFOLD_APPS_BUILD_SCRIPT)
    .replace("<APP_SOURCE_CODE_PATH>\n", _APP_SOURCE_CODE_PATH)
    .replace("<APP_USER_API_SCOPES>\n", _APP_USER_API_SCOPES)
    .replace("<APP_CONFIG_COMMAND>\n", _APP_CONFIG_COMMAND)
    .replace("<APP_BASE_ENV>\n", _APP_BASE_ENV)
)


_SCAFFOLD_APPS_ENV_EXAMPLE = '''\
DATABRICKS_CONFIG_PROFILE=
MLFLOW_EXPERIMENT_ID=
MLFLOW_EXPERIMENT_NAME=
MLFLOW_TRACING_SQL_WAREHOUSE_ID=
'''


_SCAFFOLD_APPS_README = '''\
# <APP_NAME>

apx-agent project targeting Databricks Apps.

## Setup
```bash
uv sync --group dev
uv run quickstart  # creates the MLflow experiment + UC trace location, applies observability SQL when a trace warehouse is declared, writes .env
```

## Local dev
```bash
uv run apx-agent agents run --reload
# → FastAPI on http://localhost:8000 with the /_apx/* dev UI (chat, edit,
#   topology, traces, eval, setup wizard). Edit agent.py in your IDE;
#   --reload picks up changes. See docs/getting-started.md for the walkthrough.
curl -X POST http://localhost:8000/invocations -d '{"input":[{"role":"user","content":"hi"}]}'
```

## Deploy
```bash
uv run apx-agent agents deploy --target apps  # validates, deploys, runs the bundle
```

## Lakehouse Observability
Data/coworker scaffolds write `.apx/sql/apx_agent_timeline.sql`. `uv run quickstart`
applies it automatically when `mlflow_tracing_sql_warehouse_id` is set in
`databricks.yml` or `MLFLOW_TRACING_SQL_WAREHOUSE_ID` is set locally. It creates
`apx_agent_events` and the joined `apx_agent_timeline` view beside the MLflow
`<prefix>_trace_unified` view in the same UC schema. The App resource and runtime
environment both point at the same `mlflow_experiment_id`.

## Promoting to another environment
`databricks.yml` ships `dev` (default), `staging`, and `prod` targets. All
three default to the same workspace/catalog/schema until you customize one —
promoting is an explicit edit, not a hidden step.

The `catalog`/`schema` override below only applies to scaffolds with a data
source (`--template data`/`coworker`) — a base `LlmAgent` scaffold has no
`catalog`/`schema` variables to override, so it promotes via
`--bundle-target`/`--profile` alone.

To point `staging` at its own UC catalog/schema, add a `variables:` override
under its target in `databricks.yml`:

```yaml
targets:
  staging:
    mode: production
    variables:
      catalog: <your-staging-catalog>
      schema: <your-staging-schema>
    resources:
      apps:
        <APP_NAME>:
          name: <APP_NAME>
```

Then deploy to the staging workspace by pointing `--profile` at its
Databricks CLI profile:

```bash
uv run apx-agent agents deploy --target apps --bundle-target staging --profile <staging-profile>
```

Repeat the same recipe for `prod` (its own `variables:` override + its own
`--profile`). `--bundle-target` selects which `databricks.yml` target to
deploy; `--profile` selects which workspace credentials to use — they're
independent, so forgetting to change `--profile` when you add a `staging`
override just redeploys to the same workspace under a different catalog.

## Upgrade apx-agent
Bump the `@ref` in `pyproject.toml` (tag or commit SHA), then:
```bash
uv lock --upgrade-package apx-agent
uv sync --group dev
uv run apx-agent agents deploy --target apps
```
Always `uv sync` before deploy — `apx-agent agents deploy` bundles the *running*
install into the App wheel. See the framework's `docs/upgrade.md`.

## CI/CD
Scaffolded pipelines follow a three-stage branch flow (``dev`` is laptop-only):

| Trigger | What runs |
|---|---|
| PR → `main` | unit tests |
| PR → `release` | unit tests + deploy `--bundle-target staging` |
| Push to `release` | gated deploy `--bundle-target prod` |

Configure secrets `DATABRICKS_HOST_{STAGING,PROD}`,
`DATABRICKS_CLIENT_ID_*`, `DATABRICKS_CLIENT_SECRET_*` (and optional
`FRAMEWORK_REPO_TOKEN` for a private apx-agent pin). Create a GitHub
Environment named `prod` with required reviewers. Full walkthrough:
framework `docs/deploy-cicd.md`.

## Edit
Define your agent + tools in `agent.py` (top-level). The
`agent_server/start_server.py` file is framework boilerplate that
imports your agent and wires it into the Databricks Apps runtime — you
shouldn't need to edit it.

> Tip: use underscore/snake_case for `<APP_NAME>` if you plan to inspect
> generated UC object names; APX derives trace table prefixes from it.
'''


def _is_observability_table_name(name: str) -> bool:
    return (
        name.startswith("apx_agent_")
        or "_otel_" in name
        or name.endswith("_trace_metadata")
        or name.endswith("_trace_unified")
    )


def _discover_default_data(
    profile: str | None = None,
) -> "tuple[str, str, str | None] | None":
    """Best-effort: pick a (catalog, schema, sample_table) the scaffold's default
    DataAgent can actually read, so a fresh ``apx-agent agents run`` answers a real question
    immediately — and a baked example tool queries a real table.

    Prefers ``samples.nyctaxi`` (Databricks' built-in demo data) when present;
    otherwise the first accessible catalog/schema that has tables. Returns the
    triple, or None when auth can't be resolved / nothing readable is found —
    the caller falls back to the samples default. Scans are capped for speed.
    """
    try:
        ws = _make_scaffold_workspace_client(profile)
    except Exception:
        return None

    def _first_table(cat: str, sch: str) -> str | None:
        try:
            for t in ws.tables.list(catalog_name=cat, schema_name=sch):
                if t.name and not _is_observability_table_name(t.name):
                    return t.name
        except Exception:
            return None
        return None

    nyc = _first_table("samples", "nyctaxi")
    if nyc:
        return ("samples", "nyctaxi", nyc)

    skip_cat = {"system", "__databricks_internal"}
    skip_sch = {"information_schema"}
    try:
        cats = list(ws.catalogs.list())
    except Exception:
        return None
    probed = 0
    for cat in cats[:25]:
        cname = cat.name or ""
        if not cname or cname in skip_cat:
            continue
        try:
            schemas = list(ws.schemas.list(catalog_name=cname))
        except Exception:
            continue
        for sch in schemas[:25]:
            sname = sch.name or ""
            if not sname or sname in skip_sch:
                continue
            probed += 1
            if probed > 40:  # hard cap — keep scaffold snappy on big metastores
                return None
            tbl = _first_table(cname, sname)
            if tbl:
                return (cname, sname, tbl)
    return None


def _probe_first_table(catalog: str, schema: str, profile: str | None = None) -> str | None:
    """First readable table in ``catalog.schema`` (best-effort) for the example
    tool. Returns None when auth can't be resolved or the schema is empty."""
    try:
        ws = _make_scaffold_workspace_client(profile)
        for t in ws.tables.list(catalog_name=catalog, schema_name=schema):
            if t.name and not _is_observability_table_name(t.name):
                return t.name
    except Exception:
        return None
    return None


def _make_scaffold_workspace_client(profile: str | None):
    """WorkspaceClient for best-effort scaffold probes with bounded retries."""
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    is_real_sdk_client = str(getattr(WorkspaceClient, "__module__", "")).startswith(
        "databricks.sdk"
    )
    if not is_real_sdk_client:
        return WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    if not _scaffold_databricks_host_resolves(profile):
        raise RuntimeError("configured Databricks host is not resolvable")
    cfg = Config(
        profile=profile,
        http_timeout_seconds=3,
        retry_timeout_seconds=1,
    )
    return WorkspaceClient(config=cfg)


def _scaffold_databricks_host_resolves(profile: str | None) -> bool:
    """False when the configured scaffold probe host fails DNS preflight."""
    import configparser
    from urllib.parse import urlparse

    host = os.environ.get("DATABRICKS_HOST")
    if not host:
        profile_name = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE") or "DEFAULT"
        cfg_path = Path.home() / ".databrickscfg"
        if cfg_path.exists():
            parser = configparser.ConfigParser()
            parser.read(cfg_path)
            host = parser.get(profile_name, "host", fallback="")
    if not host:
        return True
    parsed = urlparse(host if "://" in host else f"https://{host}")
    hostname = parsed.hostname
    if not hostname:
        return True
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import socket, sys; "
                    "socket.getaddrinfo(sys.argv[1], int(sys.argv[2]))"
                ),
                hostname,
                str(parsed.port or 443),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _scrub_sensitive(text: str) -> str:
    """Replace email-looking and ``https://`` tokens with ``<redacted>``."""
    text = re.sub(r"\S+@\S+", "<redacted>", text)
    return re.sub(r"https://\S+", "<redacted>", text)


def _sanitize_exc_message(exc: BaseException, *, limit: int = 200) -> str:
    """Reduce an exception to a safe one-line summary for CLI output.

    The Databricks SDK appends a ``Config:``/``Env:`` dump (workspace host,
    account/workspace ids, token audience, discovery URL, signed-in user) to
    error messages; scaffold output must never leak those. Keeps the first
    message line up to the first such marker, scrubs any surviving
    email-looking or ``https://`` token, and bounds the length.
    """
    text = str(exc).strip()
    first = text.splitlines()[0] if text else ""
    cut = len(first)
    for marker in ("Config:", "Env:"):
        idx = first.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    first = first[:cut]
    first = _scrub_sensitive(first)
    first = first.strip()
    if not first:
        first = type(exc).__name__
    if len(first) > limit:
        first = first[: limit - 1].rstrip() + "…"
    return first


# Per-scaffold-run guard so the "could not connect to the workspace" warning
# prints once per run even though catalog detection, the grounding bake, and
# the governance receipt each probe the workspace. The scaffold command sets a
# fresh set for the run; outside a run (None) every failure warns, preserving
# the direct-call behaviour other commands rely on.
_scaffold_connect_warned: ContextVar[set[str] | None] = ContextVar(
    "_scaffold_connect_warned", default=None,
)


def _make_ws_for_scaffold(profile: str | None):
    """Build a WorkspaceClient for scaffold-time introspection, or None."""
    try:
        return _make_scaffold_workspace_client(profile)
    except Exception as exc:
        warned = _scaffold_connect_warned.get()
        key = profile if isinstance(profile, str) and profile.strip() else "<default>"
        if warned is None or key not in warned:
            if warned is not None:
                warned.add(key)
            click.echo(
                "  (warning: could not connect to the workspace — "
                f"{_sanitize_exc_message(exc)})",
                err=True,
            )
        return None


def _scaffold_trace_warehouse_default(ws) -> str:
    env_value = os.environ.get("MLFLOW_TRACING_SQL_WAREHOUSE_ID")
    env_value = env_value.strip() if env_value is not None else ""
    if env_value:
        return env_value
    if ws is None:
        return ""
    try:
        warehouses = list(ws.warehouses.list())
    except Exception:
        return ""
    for warehouse in warehouses:
        state = getattr(warehouse, "state", "")
        state_name = str(getattr(state, "name", state)).upper()
        warehouse_id = getattr(warehouse, "id", "") or ""
        if state_name == "RUNNING" and warehouse_id:
            return str(warehouse_id)
    for warehouse in warehouses:
        warehouse_id = getattr(warehouse, "id", "") or ""
        if warehouse_id:
            return str(warehouse_id)
    return ""


def _ws_is_connected(ws) -> bool:
    """Lightweight liveness check — returns True if the workspace client can talk to the API."""
    try:
        ws.current_user.me()
        return True
    except Exception:
        return False


def _list_databricks_profiles() -> list[tuple[str, str, bool]]:
    """Return (name, host, valid) for each profile via 'databricks auth profiles'.

    Falls back to parsing ~/.databrickscfg (name only, valid=unknown) if the
    CLI is unavailable.
    """
    import subprocess as _sp
    try:
        out = _sp.run(
            ["databricks", "auth", "profiles"],
            capture_output=True, text=True, timeout=15, check=False,
        ).stdout
        results = []
        for line in out.splitlines():
            parts = line.split()
            # Output columns: Name  Host  Valid  (header row has no URL)
            if len(parts) >= 3 and parts[-1] in ("YES", "NO") and parts[1].startswith("http"):
                results.append((parts[0], parts[1], parts[-1] == "YES"))
        if results:
            return results
    except Exception:
        pass
    # Fallback: parse ~/.databrickscfg directly
    import configparser
    cfg_path = Path.home() / ".databrickscfg"
    if not cfg_path.exists():
        return []
    try:
        c = configparser.ConfigParser()
        c.read(cfg_path)
        return [(s, c.get(s, "host", fallback=""), False)
                for s in c.sections() if not s.startswith("__")]
    except Exception:
        return []


def _gate_workspace_for_scaffold(profile: str | None):
    """Ensure we have a live workspace connection before catalog/schema prompts.

    If no connection is found, lists existing ~/.databrickscfg profiles to pick
    from, or offers to run ``databricks configure`` in-place. Loops until
    connected or Ctrl-C. Returns a verified WorkspaceClient.
    """
    import subprocess as _sp

    from databricks.sdk import WorkspaceClient

    def _try_connect(p: str | None, timeout: int = 10):
        import concurrent.futures

        def _do():
            try:
                ws = WorkspaceClient(profile=p) if p else WorkspaceClient()
                me = ws.current_user.me()
                return ws, me.user_name or ws.config.host
            except Exception as exc:
                return None, str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(_do)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                return None, f"timed out after {timeout}s — host may be unreachable"

    click.echo("  Checking workspace connection…", nl=False)
    ws, info = _try_connect(profile)
    if ws is not None:
        click.echo(f"\r  Connected as {info}                    ")
        return ws
    click.echo(f"\r  No connection ({info})")

    click.echo(
        "\nNo Databricks workspace connection found"
        + (f" (profile: {profile!r})" if profile else "")
        + " — need to authenticate before choosing a catalog.\n"
    )

    while True:
        profiles = _list_databricks_profiles()
        if profiles:
            click.echo("Available Databricks profiles:")
            for i, (name, host, valid) in enumerate(profiles, 1):
                status = "✓ valid" if valid else "  expired"
                short_host = host.replace("https://", "").split(".")[0] if host else ""
                click.echo(f"  {i:2}. {name:<28} {status}  {short_host}")
            new_idx = len(profiles) + 1
            click.echo(f"  {new_idx:2}. Add / refresh a profile  (databricks auth login)")
            default = next((i for i, (_, _, v) in enumerate(profiles, 1) if v), 1)
            idx = click.prompt(
                "Choose",
                type=click.IntRange(1, new_idx),
                default=default,
            )
            if idx < new_idx:
                chosen, host, valid = profiles[idx - 1]
                if not valid:
                    click.echo(f"  Profile '{chosen}' is expired — refreshing via 'databricks auth login --profile {chosen}'")
                    _sp.run(["databricks", "auth", "login", "--profile", chosen], check=False)
                    click.echo()
                click.echo(f"  Connecting with profile '{chosen}'…", nl=False)
                ws, info = _try_connect(chosen)
                if ws is not None:
                    click.echo(f"\r  Connected as {info}                    ")
                    return ws
                click.echo(f"\r  Still couldn't connect with '{chosen}': {info}")
                click.echo()
                continue
        else:
            click.echo("  No profiles found.")

        # Add / refresh path
        click.echo()
        _sp.run(["databricks", "auth", "login"], check=False)
        click.echo()
        ws, info = _try_connect(None)
        if ws is not None:
            click.echo(f"  Connected as {info}")
            return ws
        click.echo("  Still no connection — try selecting a different profile.")


def _schema_manifest_for_scaffold(
    catalog: str, schema: str, profile: str | None = None
) -> "dict | None":
    """Introspect ``catalog.schema`` via the Tables API and return a manifest
    with tables and UC function signatures, or ``None`` when nothing is readable.

    Calls the module-level ``introspect_schema_columns`` (so tests can stub it).
    """
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        return None
    tables = introspect_schema_columns(ws, catalog, schema)
    functions = introspect_function_signatures(ws, catalog, schema)
    if functions is None:
        return None
    if not tables and not functions:
        return None
    return {
        "catalog": catalog,
        "schema": schema,
        "tables": tables,
        "functions": functions,
    }


def _bake_schema_into_project(
    project_dir: Path, config: Any, profile: str | None
) -> bool:
    """Write ``.apx/schema.json`` into a generated project so a YAML-spec
    deploy/run is grounded (the DataAgent declares its UC tables and skips
    runtime ``DESCRIBE``; the dev-UI DATA panel shows the tables).

    ``generate_project`` intentionally writes no ``.apx/``, so without this the
    YAML path runs ungrounded. Best-effort: returns False (and the agent falls
    back to live introspection) when the template has no resolved catalog/schema
    or the schema can't be read. The bundle step copies ``.apx/`` into ``.build/``.
    """
    template = config.template if isinstance(config.template, dict) else None
    if not template:
        return False
    catalog = template.get("catalog")
    schema = template.get("schema")
    if not (isinstance(catalog, str) and isinstance(schema, str)):
        return False
    if "$" in catalog or "$" in schema:  # unresolved $CATALOG/$SCHEMA placeholders
        return False
    manifest = _schema_manifest_for_scaffold(catalog, schema, profile)
    if manifest is None:
        return False
    from ._okf import dump_schema_cache

    apx_dir = project_dir / ".apx"
    apx_dir.mkdir(parents=True, exist_ok=True)
    (apx_dir / "schema.json").write_text(dump_schema_cache(manifest))
    return True


def _bake_deploy_function_signatures(
    project_dir: Path,
    *,
    agent: Any | None,
    profile: str | None,
    log: Any,
) -> bool:
    """Refresh schema and explicitly declared UC functions before deployment."""
    from ._okf import dump_schema_cache
    from ._resources import collect_resource_specs
    from ._schema import (
        introspect_named_function_signatures,
        load_baked_schema,
    )

    manifest = load_baked_schema(project_dir)
    if manifest is None:
        from .data_agent import DataAgent
        manifest = {
            "catalog": agent.catalog if isinstance(agent, DataAgent) else None,
            "schema": agent.schema if isinstance(agent, DataAgent) else None,
            "tables": {},
        }
    catalog = manifest.get("catalog")
    schema = manifest.get("schema")
    has_schema = isinstance(catalog, str) and isinstance(schema, str)
    declared = sorted({
        spec.identifier
        for spec in (collect_resource_specs(agent) if agent is not None else [])
        if spec.kind == "uc_function"
    })
    if not has_schema and not declared:
        return False
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        raise click.ClickException(
            "could not create a Databricks author client to bake UC function "
            "signatures"
        )
    if isinstance(catalog, str) and isinstance(schema, str):
        functions = introspect_function_signatures(ws, catalog, schema)
        if functions is None:
            raise click.ClickException(
                f"could not bake every UC function in {catalog}.{schema}; "
                "deployment stopped before replacing the existing signatures"
            )
    else:
        functions = {}
    declared_signatures = introspect_named_function_signatures(ws, declared)
    existing_functions = dict(manifest.get("functions") or {})
    unresolved = [
        name for name in declared
        if name not in declared_signatures
        and name not in functions
        and name not in existing_functions
    ]
    if unresolved:
        raise click.ClickException(
            "could not bake declared UC function signature(s): "
            + ", ".join(unresolved)
        )
    for name in declared:
        if name not in declared_signatures and name in existing_functions:
            functions[name] = existing_functions[name]
    functions.update(declared_signatures)
    if not functions and not declared and catalog is None:
        return False
    manifest["functions"] = functions
    apx_dir = project_dir / APX_DIR
    apx_dir.mkdir(parents=True, exist_ok=True)
    (apx_dir / "schema.json").write_text(dump_schema_cache(manifest))
    log(f"# function signatures: baked {len(functions)} into .apx/schema.json")
    return True


def _materialize_yaml_project(
    yaml_path: Path, config: Any, profile: str | None
) -> Path:
    """Materialize a YAML spec beside itself and return its project directory.

    YAML remains the source of truth; generated Python/DAB files are refreshed
    from it on each run or deploy. The sibling directory retains ``.apx``
    grounding so ``refresh-schema`` and OKF enrichment work across invocations.
    """
    from ._project_gen import generate_project

    target = yaml_path.with_suffix("")
    if target.is_symlink():
        raise click.ClickException(
            f"Refusing to materialize into symlinked project directory: {target}"
        )
    if target.exists() and not target.is_dir():
        raise click.ClickException(
            f"Cannot materialize YAML project: {target} exists and is not a directory."
        )
    if target.exists() and any(target.iterdir()) and not (
        (target / "pyproject.toml").exists() and (
            (target / "databricks.yml").exists()
            or (
                config.target == "durable_agent_server" and (target / "agent.py").is_file()
                and _declares_durable(target)
            )
        )
    ):
        raise click.ClickException(
            f"Refusing to overwrite non-apx directory {target}. "
            "Choose a different YAML filename or move the directory."
        )

    target.mkdir(parents=True, exist_ok=True)
    generate_project(config, target, source_dir=yaml_path.parent)
    if _bake_schema_into_project(target, config, profile):
        click.echo(f"# refreshed .apx/schema.json in {target}", err=True)
    click.echo(
        f"# Materialized {yaml_path.name} at {target}/ "
        "(YAML remains the source of truth)",
        err=True,
    )
    return target


def _resolve_project_directory(spec: str | None, profile: str | None = None) -> Path:
    """Resolve a CLI source to the canonical project directory.

    YAML specs are materialized; directory specs are used as-is; omitted specs
    resolve to the current project. Target-specific deploy adapters consume the
    returned directory after this source-resolution step.
    """
    from ._doctor import _is_apx_project

    cwd = Path.cwd()
    if spec is None:
        return cwd
    path = Path(spec)
    if path.suffix.lower() in {".yaml", ".yml"}:
        from ._yaml_spec import SpecValidationError, load_spec

        if not path.exists():
            raise click.ClickException(f"Spec file not found: {spec}")
        try:
            config = load_spec(path)
        except SpecValidationError as e:
            raise click.ClickException(f"Invalid spec {path}: {e}") from e
        return _materialize_yaml_project(path, config, profile)
    if path.is_dir():
        return path.resolve()
    candidate = cwd / path
    if candidate.is_dir() and _is_apx_project(candidate):
        return candidate.resolve()
    raise click.ClickException(
        f"No runnable agent project found for {spec!r}. "
        "Pass a project directory or a .yaml spec."
    )


def _example_tool_block(catalog: str, schema: str, table: str | None) -> "tuple[str, str]":
    """Bake a 'talk to your data' example tool against a real table.

    Returns ``(prelude, extra_tools_arg)`` — the imports + tool function source,
    and the ``, extra_tools=[fn]`` snippet to splice into the DataAgent call.
    Empty strings when there's no known table (caller leaves the bare agent).
    """
    if not table:
        return ("", "")
    import re as _re
    fn = "sample_" + (_re.sub(r"\W", "_", table).strip("_") or "rows")
    prelude = (
        "from apx_agent import Dependencies\n"
        "from apx_agent.sql_tools import run_sql\n"
        "\n\n"
        f"def {fn}(ws: Dependencies.Workspace) -> dict:\n"
        f'    """Preview a few rows of `{catalog}.{schema}.{table}` — your first tool.\n'
        "\n"
        "    Runs as the calling user, so Unity Catalog enforces *their* grants\n"
        "    (auth passthrough — no token handling here). Add params + richer SQL\n"
        "    to make it your own, or generate more tools on the Edit page.\n"
        '    """\n'
        f'    return run_sql(ws, "SELECT * FROM `{catalog}`.`{schema}`.`{table}` LIMIT 5")\n'
        "\n\n"
    )
    return (prelude, f", extra_tools=[{fn}]")


# ---------------------------------------------------------------------------
# Workspace listing helpers — used by _interactive_resolve and apx-agent agents list
# ---------------------------------------------------------------------------

_SKIP_CATALOGS: frozenset[str] = frozenset({"system", "__databricks_internal"})
_SKIP_SCHEMAS: frozenset[str] = frozenset({"information_schema"})


def _ws_list_catalogs(ws: "Any", limit: int | None = None) -> list[str]:
    try:
        names = [c.name for c in ws.catalogs.list() if c.name and c.name not in _SKIP_CATALOGS]
        names.sort()
        return names if limit is None else names[:limit]
    except Exception as exc:
        click.echo(f"  (warning: could not list catalogs — {exc})", err=True)
        return []


def _pick_from_list(items: list[str], prompt: str) -> str:
    """Present a numbered list, with manual entry for long workspaces."""
    if not items:
        raise click.ClickException("No items found in the workspace.")
    for i, item in enumerate(items, 1):
        click.echo(f"  {i:2}. {item}")
    click.echo("   m. Enter a name manually")
    raw = click.prompt(prompt, default="1").strip()
    if raw.lower() in {"m", "manual"}:
        while True:
            value = click.prompt("Name").strip()
            if value:
                return value
            click.echo("  Name cannot be empty.")
    try:
        idx = int(raw) - 1
        if not 0 <= idx < len(items):
            raise ValueError
    except ValueError:
        raise click.ClickException(f"Invalid selection: {raw!r}")
    return items[idx]


_ONBOARDING_GEN_PROMPT = """\
You are helping a Databricks Field Engineer onboard a brand-new non-profit \
organization that has no existing Databricks presence. You will be given \
answers from a short interview with the organization. Produce TWO outputs, \
each in its own fenced code block, in this exact order:

1. A ```markdown``` block containing a PHASED EXECUTION PLAN for onboarding \
   this organization onto apx-agent. Propose the specific phases based on \
   their answers, but include AT LEAST:
   - A phase for landing their existing data into Unity Catalog (referencing \
     whatever current tools they named — Kiva, Blackbaud, spreadsheets, etc.).
   - A phase for standing up a CoworkerAgent grounded in that landed data.
   Each phase should have a short name, a one-paragraph objective, and a \
   rough effort estimate (e.g. "1-2 weeks"). Do NOT use triple-backtick code \
   fences inside this markdown content itself.

2. A ```toml``` block containing a DRAFT CoworkerTemplate.Spec config with \
   EXACTLY these keys (flat TOML key = value pairs, no nesting, no tables):

   catalog = "TBD-catalog"
   schema = "TBD-schema"
   persona = "<a one-line analyst persona based on their primary stakeholder>"
   join_key = "<a plausible join key field name>"
   objective = "<2-3 sentences on what this coworker should surface, from their pain point>"
   memory = "persistent"

   catalog and schema MUST be exactly the literal placeholder strings above \
   — no UC data has been landed yet, and phase 1 of the plan is deciding \
   where it will go. Do not invent real-looking catalog/schema names.

Here is what the organization said:
{spec}

Output ONLY the two fenced blocks (```markdown ... ``` then ```toml ... ```). \
No other text before, between, or after them.
"""


_CLI_LLM_SERVICE = "system.ai.claude-sonnet-4-6"


def _query_gateway_llm(ws: "Any", prompt_text: str, *, max_tokens: int, hint: str) -> str:
    """One Unity Gateway chat completion; raises ClickException on failure."""
    from ._llm import AI_GATEWAY_CHAT_PATH

    try:
        response = ws.api_client.do(
            "POST",
            AI_GATEWAY_CHAT_PATH,
            body={
                "model": _CLI_LLM_SERVICE,
                "messages": [{"role": "user", "content": prompt_text}],
                "max_tokens": max_tokens,
            },
        )
        choices = response.get("choices") if isinstance(response, dict) else None
        content = choices[0].get("message", {}).get("content") if choices else None
        if not isinstance(content, str):
            raise click.ClickException("LLM returned an empty response.")
        return content.strip()
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(
            f"LLM generation failed: {exc}\n"
            "Ensure you have a valid Databricks profile with EXECUTE on the "
            f"Unity Gateway model service {_CLI_LLM_SERVICE}{hint}."
        ) from exc


def _query_onboarding_llm(ws: "Any", prompt_text: str) -> str:
    """One LLM call for onboarding generation; raises ClickException on failure."""
    return _query_gateway_llm(ws, prompt_text, max_tokens=2000, hint="")


def _onboarding_response_error(split: "_SplitOnboardingResponse", *, retry: bool) -> "str | None":
    """Human-readable validation error for a parsed onboarding response, or
    None if both artifacts are usable. The plan markdown must be non-blank
    (it has no syntax to fail, but the LLM can still omit it) and the TOML
    spec must parse and validate — a missing/invalid EITHER artifact triggers
    the same one-retry recovery path in _generate_onboarding_plan."""
    source = "retry response" if retry else "response"
    if not (split.plan_markdown or "").strip():
        return f"no ```markdown block found in the {source}"
    if split.spec_toml is None:
        return f"no ```toml block found in the {source}"
    return _validate_spec_toml(split.spec_toml)


class _OnboardingPlan(NamedTuple):
    """The full result of one apx-agent onboard interview + generation pass."""
    org_name: str
    plan_markdown: str
    spec_toml: str
    validation_error: "str | None"


def _generate_onboarding_plan(profile: "str | None") -> _OnboardingPlan:
    """Interview the user about a new non-profit, then generate a phased plan
    + a draft CoworkerTemplate.Spec block, validating the latter with one retry."""
    click.echo("\nLet's learn about your organization. Answer a few questions:\n")
    org_name = click.prompt("Organization name")
    mission = click.prompt("What does your organization do? (one or two sentences)")
    current_tools = click.prompt(
        "What tools do you currently use to run day-to-day operations? "
        "(e.g. Kiva, Blackbaud, spreadsheets, QuickBooks, something else)"
    )
    pain_point = click.prompt("What's the most painful, manual part of your day-to-day work?")
    unanswerable_question = click.prompt(
        "What's a question you wish you could answer instantly but can't today?"
    )
    record_scale = click.prompt(
        "Roughly how many records do you track — donors, loans, beneficiaries, "
        "whatever's core to your work?"
    )
    stakeholder = click.prompt(
        "Who's the primary stakeholder who'd use this system day-to-day? "
        "(executive director, ops lead, program manager, etc.)"
    )

    spec_context = (
        f"Organization name: {org_name}\n"
        f"What they do: {mission}\n"
        f"Current tools: {current_tools}\n"
        f"Biggest pain point: {pain_point}\n"
        f"Question they wish they could answer: {unanswerable_question}\n"
        f"Rough record scale: {record_scale}\n"
        f"Primary stakeholder: {stakeholder}"
    )

    click.echo("\nGenerating onboarding plan...\n")
    from databricks.sdk import WorkspaceClient

    try:
        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    except Exception as exc:
        raise click.ClickException(
            f"Could not connect to the workspace: {exc}\n"
            "Ensure you have a valid Databricks profile with access to "
            "databricks-claude-sonnet-4-6."
        ) from exc

    prompt_text = _ONBOARDING_GEN_PROMPT.format(spec=spec_context)
    response_text = _query_onboarding_llm(ws, prompt_text)
    split = _split_onboarding_response(response_text)
    error = _onboarding_response_error(split, retry=False)

    if error is not None:
        retry_prompt = (
            f"{prompt_text}\n\n"
            f"Your previous response's TOML block failed validation with this "
            f"error: {error}\n\n"
            "Return the full response again (both fenced blocks, in the same "
            "order), fixing the TOML block so it parses and matches the "
            "required fields exactly."
        )
        response_text = _query_onboarding_llm(ws, retry_prompt)
        split = _split_onboarding_response(response_text)
        error = _onboarding_response_error(split, retry=True)

    return _OnboardingPlan(
        org_name=org_name,
        plan_markdown=split.plan_markdown or "",
        spec_toml=split.spec_toml or "",
        validation_error=error,
    )


class _GenerateClassification(NamedTuple):
    """Structured extraction from a natural-language agent description."""
    template: str
    name: str
    persona: "str | None"
    objective: "str | None"
    join_key: "str | None"
    catalog_hint: "str | None"
    schema_hint: "str | None"
    missing: "tuple[str, ...]"


_CLASSIFY_PROMPT = """\
You are classifying a natural-language agent request for apx-agent.
Given the user's description, return ONLY this JSON (no markdown fences):

{{
  "template": "base" | "data" | "coworker",
  "name": "<kebab-case-slug>",
  "persona": "<one-line analyst persona, or null>",
  "objective": "<2-3 sentences on what it should surface, or null>",
  "join_key": "<field name joining two systems, or null - coworker only>",
  "catalog_hint": "<a catalog name if the description names one, else null>",
  "schema_hint": "<a schema name if named, else null>",
  "missing": ["<field names you could not confidently fill: persona, objective, or join_key>"]
}}

Rules:
- "coworker" requires joining two distinct systems on a key - if the
  description doesn't clearly describe two systems, classify as "data"
  (grounded in one UC schema) or "base" (no data source) instead.
- Only list a field in "missing" if the template you chose actually needs it
  (never list join_key for template=data or base).

Description: {description}

Output ONLY the JSON object. No explanation, no markdown fences.
"""


def _query_generate_llm(ws: "Any", prompt_text: str, *, max_tokens: int = 1500) -> str:
    """One LLM call for `generate` / `enrich`; raises ClickException on failure."""
    return _query_gateway_llm(
        ws,
        prompt_text,
        max_tokens=max_tokens,
        hint=", or use `apx-agent agents scaffold` for the deterministic wizard instead",
    )


_GENERATE_TEMPLATES = ("base", "data", "coworker")


def _parse_classification(text: str) -> "_GenerateClassification | None":
    """Best-effort JSON parse into a _GenerateClassification, or None on failure."""
    try:
        data = json.loads(text)
        if data["template"] not in _GENERATE_TEMPLATES:
            return None
        return _GenerateClassification(
            template=data["template"],
            name=data["name"],
            persona=data.get("persona"),
            objective=data.get("objective"),
            join_key=data.get("join_key"),
            catalog_hint=data.get("catalog_hint"),
            schema_hint=data.get("schema_hint"),
            missing=tuple(data.get("missing") or ()),
        )
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def _classify_agent_description(profile: "str | None", description: str) -> _GenerateClassification:
    """LLM call #1: classify a natural-language description into structured fields."""
    from databricks.sdk import WorkspaceClient

    try:
        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    except Exception as exc:
        raise click.ClickException(
            f"Could not connect to the workspace: {exc}\n"
            "Ensure you have a valid Databricks profile with access to "
            "databricks-claude-sonnet-4-6."
        ) from exc

    prompt = _CLASSIFY_PROMPT.format(description=description)
    text = _query_generate_llm(ws, prompt)
    parsed = _parse_classification(text)
    if parsed is not None:
        return parsed

    retry_prompt = (
        f"{prompt}\n\nYour previous response failed to parse as the required "
        f"JSON shape. Return ONLY the JSON object, no markdown fences, no "
        f"explanation."
    )
    text = _query_generate_llm(ws, retry_prompt)
    parsed = _parse_classification(text)
    if parsed is not None:
        return parsed

    raise click.ClickException(
        "The LLM's classification response could not be parsed as JSON after "
        "one retry. Try rephrasing your description, or use "
        "`apx-agent agents scaffold` for the deterministic wizard instead."
    )


class _ResolvedDataSource(NamedTuple):
    """Concrete catalog/schema for a materialized agent — never a $VAR placeholder."""
    catalog: "str | None"
    schema: "str | None"


def _resolve_generate_data_source(
    classification: _GenerateClassification,
    catalog: "str | None", schema: "str | None", profile: "str | None",
    *,
    allow_demo: bool = False,
) -> _ResolvedDataSource:
    """Resolve catalog/schema for `generate`, always landing on something
    concrete for template in {data, coworker} — never a bare $CATALOG, since
    a materialized agent.py embeds it as a literal Python string.

    Never silently falls back to ``samples.nyctaxi``. Pass ``allow_demo=True``
    (``--demo``) for the samples demo schema when nothing else resolves.
    """
    if classification.template == "base":
        return _ResolvedDataSource(catalog=None, schema=None)

    if catalog and schema:
        return _ResolvedDataSource(catalog=catalog, schema=schema)

    if classification.catalog_hint and classification.schema_hint:
        return _ResolvedDataSource(
            catalog=classification.catalog_hint, schema=classification.schema_hint,
        )

    found = _discover_default_data(profile)
    if found:
        found_catalog, found_schema, _table = found
        is_demo = found_catalog == "samples" and found_schema == "nyctaxi"
        if not is_demo or allow_demo:
            return _ResolvedDataSource(catalog=found_catalog, schema=found_schema)

    if allow_demo:
        return _ResolvedDataSource(catalog="samples", schema="nyctaxi")

    raise click.ClickException(
        "Could not resolve a Unity Catalog data source for this agent.\n"
        "Pass --catalog and --schema for the schema the agent should ground "
        "in, name them in the description so the classifier can hint them, "
        "or pass --demo to use samples.nyctaxi."
    )


def _assert_generate_data_source_readable(
    data_source: _ResolvedDataSource,
    profile: "str | None",
    *,
    allow_demo: bool,
) -> None:
    """Fail closed when generate's resolved catalog.schema is unreachable.

    ``--demo`` may target samples.nyctaxi even when the workspace probe fails;
    every other path must prove the schema is listable under the CLI identity.
    """
    if data_source.catalog is None or data_source.schema is None:
        return
    if (
        allow_demo
        and data_source.catalog == "samples"
        and data_source.schema == "nyctaxi"
    ):
        return
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        raise click.ClickException(
            f"Could not connect to the workspace to validate "
            f"{data_source.catalog}.{data_source.schema}.\n"
            "Authenticate (`databricks auth login`) or pass --demo for "
            "samples.nyctaxi without a live UC check."
        )
    try:
        list(ws.tables.list(
            catalog_name=data_source.catalog, schema_name=data_source.schema,
        ))
    except Exception as e:
        raise click.ClickException(
            f"Unity Catalog schema {data_source.catalog}.{data_source.schema} "
            f"is not readable under this identity: {e}\n"
            "Pass a catalog/schema you can SELECT from, or --demo."
        ) from e


_COWORKER_GEN_AUTHOR_PROMPT = """\
You are an expert at designing Databricks coworker agents. Generate a YAML
spec for a coworker agent that joins two enterprise data systems.

Use EXACTLY this structure (no extra keys, no markdown fences):

name: <kebab-case-name>
description: >
  <1-2 sentence description ending with a period.>
model: databricks-claude-sonnet-4-6
instructions: >
  You are <persona>. Surface discrepancies together with the join key so the reader can trace them.
examples:
  - "<example question 1>"
  - "<example question 2>"

template:
  name: coworker
  catalog: {catalog}
  schema: {schema}
  persona: <persona one-liner>
  join_key: <join key field name>
  objective: >
    <2-3 sentences about the core reconciliation objective.>
  memory: persistent
  include_functions: true

guardrails:
  injection_detection: true

tools: []

Here is the user's coworker definition:
{spec}

Output ONLY the YAML. No explanation, no markdown fences.
"""

_DATA_GEN_PROMPT = """\
You are an expert at designing Databricks data agents. Generate a YAML spec
for a data agent grounded in one Unity Catalog schema.

Use EXACTLY this structure (no extra keys, no markdown fences):

name: <kebab-case-name>
description: >
  <1-2 sentence description ending with a period.>
model: databricks-claude-sonnet-4-6
instructions: >
  <2-3 sentences on what this agent answers and how it should behave.>
examples:
  - "<example question 1>"
  - "<example question 2>"

template:
  name: data
  catalog: {catalog}
  schema: {schema}

guardrails:
  injection_detection: true

tools: []

Here is the user's description:
{spec}

Output ONLY the YAML. No explanation, no markdown fences.
"""

_BASE_GEN_PROMPT = """\
You are an expert at designing apx-agent agents. Generate a YAML spec for a
plain agent with no Unity Catalog data source.

Use EXACTLY this structure (no extra keys, no markdown fences):

name: <kebab-case-name>
description: >
  <1-2 sentence description ending with a period.>
model: databricks-claude-sonnet-4-6
instructions: >
  <2-3 sentences on what this agent does and how it should behave.>
examples:
  - "<example question 1>"
  - "<example question 2>"

guardrails:
  injection_detection: true

tools: []

Here is the user's description:
{spec}

Output ONLY the YAML. No explanation, no markdown fences.
"""

_GEN_AUTHOR_PROMPTS: "dict[str, str]" = {
    "coworker": _COWORKER_GEN_AUTHOR_PROMPT,
    "data": _DATA_GEN_PROMPT,
    "base": _BASE_GEN_PROMPT,
}


def _author_agent_yaml(
    profile: "str | None",
    classification: _GenerateClassification,
    data_source: _ResolvedDataSource,
    filled: "dict[str, str]",
) -> str:
    """LLM call #2: author the full YAML spec text for the classified template."""
    import yaml
    from ._yaml_spec import SpecValidationError, load_spec
    from databricks.sdk import WorkspaceClient

    try:
        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    except Exception as exc:
        raise click.ClickException(
            f"Could not connect to the workspace: {exc}\n"
            "Ensure you have a valid Databricks profile with access to "
            "databricks-claude-sonnet-4-6."
        ) from exc

    persona = filled.get("persona", classification.persona)
    objective = filled.get("objective", classification.objective)
    join_key = filled.get("join_key", classification.join_key)

    spec_context_lines = [f"Name: {classification.name}"]
    if persona:
        spec_context_lines.append(f"Persona: {persona}")
    if objective:
        spec_context_lines.append(f"Objective: {objective}")
    if join_key:
        spec_context_lines.append(f"Join key: {join_key}")
    spec_context = "\n".join(spec_context_lines)

    prompt_template = _GEN_AUTHOR_PROMPTS[classification.template]
    # All three templates' .format() calls take the same three kwargs —
    # _BASE_GEN_PROMPT simply doesn't reference {catalog}/{schema} in its
    # text, and str.format() silently ignores unused kwargs, so passing all
    # three unconditionally is simpler and correct for every template kind.
    prompt = prompt_template.format(
        spec=spec_context,
        catalog=data_source.catalog or "$CATALOG",
        schema=data_source.schema or "$SCHEMA",
    )

    yaml_text = _query_generate_llm(ws, prompt)

    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(yaml_text)
        tmp_path = Path(f.name)
    try:
        load_spec(tmp_path, strict=False)
        return yaml_text
    except (SpecValidationError, yaml.YAMLError) as e:
        retry_prompt = (
            f"{prompt}\n\nYour previous response failed validation with this "
            f"error: {e}\n\nReturn the full YAML again, fixing the error. "
            f"Output ONLY the YAML, no markdown fences."
        )
        yaml_text = _query_generate_llm(ws, retry_prompt)
        tmp_path.write_text(yaml_text)
        try:
            load_spec(tmp_path, strict=False)
            return yaml_text
        except (SpecValidationError, yaml.YAMLError) as e2:
            raise click.ClickException(
                f"The LLM's authored spec failed validation twice: {e2}\n\n"
                f"Raw output:\n{yaml_text}"
            ) from e2
    finally:
        tmp_path.unlink(missing_ok=True)


def _pick_coworker_gallery() -> "tuple[str, Path]":
    """List bundled coworker gallery YAMLs and return (name, path) of the selection."""
    import importlib.resources as _ir
    gallery_dir = Path(_ir.files("apx_agent").joinpath("coworker_gallery"))  # type: ignore[arg-type]
    yamls = sorted(gallery_dir.glob("*.yaml"))
    if not yamls:
        raise click.ClickException("No coworker gallery files found.")
    import yaml as _yaml
    entries: list[tuple[str, str, Path]] = []
    for p in yamls:
        try:
            data = _yaml.safe_load(p.read_text())
            cname = data.get("name", p.stem)
            desc = str(data.get("description", "")).strip().splitlines()[0]
        except Exception:
            cname, desc = p.stem, ""
        entries.append((cname, desc, p))
    click.echo("\nAvailable coworker templates:")
    for i, (cname, desc, _) in enumerate(entries, 1):
        click.echo(f"  {i:2}. {cname:<35} {desc}")
    raw = click.prompt("Select coworker", default="1")
    try:
        idx = int(raw) - 1
        if not 0 <= idx < len(entries):
            raise ValueError
    except ValueError:
        raise click.ClickException(f"Invalid selection: {raw!r}")
    cname, _, path = entries[idx]
    return cname, path


def _find_gallery_yaml_by_name(name: str) -> "Path | None":
    """Find a coworker gallery YAML by file stem or declared ``name`` key."""
    import importlib.resources as _ir
    import yaml as _yaml

    gallery_dir = Path(_ir.files("apx_agent").joinpath("coworker_gallery"))  # type: ignore[arg-type]
    for p in sorted(gallery_dir.glob("*.yaml")):
        if p.stem == name:
            return p
        try:
            if _yaml.safe_load(p.read_text()).get("name") == name:
                return p
        except Exception:
            continue
    return None


def _coworker_toml_path(value: str) -> "Path | None":
    """Return a Path when *value* names a coworker TOML file, else None.

    Gallery names stay gallery names; a ``.toml`` suffix or an existing file
    path is treated as the onboard → scaffold handoff surface.
    """
    path = Path(value)
    if value.endswith(".toml") or path.is_file():
        return path
    return None


def _scaffold_from_coworker_toml(
    toml_path: Path,
    name: str,
    catalog: "str | None",
    schema: "str | None",
) -> "AgentConfig":
    """Load an onboard ``*-coworker.toml`` into an AgentConfig for materialize."""
    import tomllib

    from apx_agent.coworker import CoworkerTemplate
    from ._models import AgentConfig

    if not toml_path.is_file():
        raise click.ClickException(
            f"No coworker TOML at {toml_path}. Pass a path to a "
            "`*-coworker.toml` from `apx-agent onboard`, or a gallery name."
        )
    text = toml_path.read_text()
    first_line = text.splitlines()[0] if text.strip() else ""
    if "UNVALIDATED" in first_line:
        raise click.ClickException(
            f"{toml_path} is marked UNVALIDATED. Fix the Spec and remove the "
            "UNVALIDATED header before scaffolding."
        )
    if toml_path.name.endswith(".DRAFT.toml"):
        raise click.ClickException(
            f"{toml_path} is a DRAFT (failed onboard validation). Fix it and "
            "rename to `*-coworker.toml` before scaffolding."
        )
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise click.ClickException(f"Invalid coworker TOML {toml_path}: {e}") from e
    if catalog:
        parsed["catalog"] = catalog
    if schema:
        parsed["schema"] = schema
    try:
        spec = CoworkerTemplate.Spec(**parsed)
    except Exception as e:
        raise click.ClickException(
            f"Coworker TOML failed Spec validation: {e}"
        ) from e
    if spec.catalog.startswith("TBD-") or spec.schema_name.startswith("TBD-"):
        raise click.ClickException(
            f"{toml_path} still has TBD-catalog / TBD-schema placeholders.\n"
            "Pass --catalog and --schema for where the two source systems "
            "will land (or edit the TOML), then re-run scaffold."
        )
    persona = spec.persona
    join_key = spec.join_key
    instructions = ""
    if persona:
        instructions = f"You are {persona}."
        if join_key:
            instructions += f" Surface discrepancies together with the {join_key} so the reader can trace them."
    template: dict[str, Any] = {
        "name": "coworker",
        "catalog": spec.catalog,
        "schema": spec.schema_name,
        "memory": spec.memory,
        "include_functions": spec.include_functions,
    }
    if persona is not None:
        template["persona"] = persona
    if join_key is not None:
        template["join_key"] = join_key
    if spec.objective is not None:
        template["objective"] = spec.objective
    if spec.warehouse_id is not None:
        template["warehouse_id"] = spec.warehouse_id
    if spec.genie_space is not None:
        template["genie_space"] = spec.genie_space
    if spec.vector_index is not None:
        template["vector_index"] = spec.vector_index
    if spec.knowledge is not None:
        template["knowledge"] = spec.knowledge
    return AgentConfig(
        name=name,
        description=(
            spec.objective.strip() if spec.objective else f"Coworker agent {name}."
        ),
        model="databricks-claude-sonnet-4-6",
        instructions=instructions,
        template=template,
        tools=[],
    )


class _GovernanceReceipt(NamedTuple):
    """Claim-vs-reality outcome after materializing a project.

    ``ok`` is True when no blockers were found; blockers are only missing
    project files (``agent.py`` / ``pyproject.toml``) — an incomplete project.
    UC access problems (no workspace connection, an inaccessible or missing
    catalog/schema) are warnings: the project was created and runs ungrounded
    until auth/access is fixed. Grounding bake is surfaced in the printed
    receipt but does not affect ``ok``. ``--deploy`` refuses unless the
    receipt is green — ``ok`` and no warnings — because the identity check
    could not confirm access.
    """
    ok: bool
    blockers: tuple[str, ...]
    warnings: tuple[str, ...] = ()


def _emit_governance_receipt(
    target: Path,
    config: "AgentConfig | None" = None,
    *,
    catalog: "str | None" = None,
    schema: "str | None" = None,
    profile: "str | None",
) -> _GovernanceReceipt:
    """Print a claim-vs-reality receipt after materializing a project.

    Proves project files exist, surfaces the declared UC data source, reports
    whether grounding baked, and runs a best-effort tables.list as the CLI
    identity (OBO smoke for the authoring path). Returns a structured
    receipt so ``--deploy`` can fail closed when the receipt is not green.
    """
    blockers: list[str] = []
    receipt_warnings: list[str] = []
    click.echo()
    click.echo("## Governance receipt")
    click.echo(f"  project:   {target}")
    agent_py = target / "agent.py"
    pyproject = target / "pyproject.toml"
    agent_ok = agent_py.is_file()
    pyproject_ok = pyproject.is_file()
    click.echo(
        f"  files:     agent.py={'ok' if agent_ok else 'MISSING'}; "
        f"pyproject.toml={'ok' if pyproject_ok else 'MISSING'}"
    )
    if not agent_ok:
        blockers.append("agent.py missing")
    if not pyproject_ok:
        blockers.append("pyproject.toml missing")

    if config is not None:
        tmpl = config.template or {}
        cat = catalog or tmpl.get("catalog")
        sch = schema or tmpl.get("schema")
    else:
        cat = catalog
        sch = schema
    cat = cat if isinstance(cat, str) and cat.strip() else None
    sch = sch if isinstance(sch, str) and sch.strip() else None

    if cat and sch:
        click.echo(f"  data:      {cat}.{sch}")
    else:
        click.echo("  data:      (none — base / no UC template)")

    schema_path = target / APX_DIR / "schema.json"
    okf_root = target / APX_DIR / "okf"
    if schema_path.is_file():
        try:
            baked = json.loads(schema_path.read_text())
            n_tables = len(baked.get("tables") or {})
            click.echo(
                f"  grounding: {schema_path.relative_to(target)} "
                f"({n_tables} table{'s' if n_tables != 1 else ''})"
            )
        except Exception as e:
            click.echo(f"  grounding: {schema_path.name} present but unreadable ({e})")
    elif cat and sch:
        click.echo("  grounding: .apx/schema.json missing (agent may run ungrounded)")
    else:
        click.echo("  grounding: n/a")

    # Semantic OKF tip: schema bake alone is thin — Joins/Examples make the
    # agent actually grounded. Offer enrich when the bundle lacks them.
    if okf_root.is_dir() and cat and sch:
        from ._okf import okf_grounding

        g = okf_grounding(okf_root)
        has_joins = bool(g and any((v.get("joins") or "").strip() for v in g.values()))
        if not has_joins:
            click.echo(
                "  tip:       uv run apx-agent agents enrich "
                "\"describe joins and example questions for this schema\""
            )

    if cat and sch:
        ws = _make_ws_for_scaffold(profile)
        if ws is None:
            receipt_warnings.append("no workspace connection for identity smoke")
            click.echo(
                "  identity:  skipped (no workspace connection) — "
                "run `uv run apx-agent doctor` after auth"
            )
        else:
            who = "CLI identity"
            try:
                me = ws.current_user.me()
                who = getattr(me, "user_name", None) or getattr(me, "name", None) or who
            except Exception:
                pass
            # The user name is commonly an email — never print it (#1367).
            who = _scrub_sensitive(str(who))
            try:
                names = [
                    t.name for t in ws.tables.list(catalog_name=cat, schema_name=sch)
                    if getattr(t, "name", None)
                ]
                click.echo(
                    f"  identity:  listed {len(names)} table(s) in "
                    f"{cat}.{sch} as {who}"
                )
            except Exception as e:
                summary = _sanitize_exc_message(e)
                receipt_warnings.append(f"identity cannot list {cat}.{sch}: {summary}")
                click.echo(
                    f"  identity:  FAILED listing {cat}.{sch} as {who}: {summary}"
                )
    receipt = _GovernanceReceipt(
        ok=not blockers, blockers=tuple(blockers),
        warnings=tuple(receipt_warnings),
    )
    if receipt.blockers:
        click.echo(
            f"  status:    blocked ({len(receipt.blockers)}) — project incomplete:"
        )
        for blocker in receipt.blockers:
            click.echo(f"  - {blocker}")
    elif receipt.warnings:
        for warning in receipt.warnings:
            click.echo(f"  warning:   {warning}")
        click.echo(
            f"  Project created; receipt has {len(receipt.warnings)} warning(s)"
        )
    else:
        click.echo("  status:    green")
    click.echo(
        f"  next:      cd {target.name} && uv sync && uv run apx-agent doctor"
    )
    return receipt


def _deploy_receipt_gated(
    target: Path,
    receipt: _GovernanceReceipt,
    *,
    profile: "str | None",
    scaffold_target: str = "apps",
) -> str:
    """Run Apps deploy only when the governance receipt is green.

    Green means no blockers (missing project files) and no warnings (the
    identity check could not confirm workspace access). Returns the live app
    URL (empty when the app was not started). Extends the printed receipt
    with app URL + readyz outcome. Raises on a non-green receipt, non-apps
    target, or deploy/readyz failure.
    """
    if scaffold_target != "apps":
        raise click.UsageError(
            "--deploy only works with --target apps "
            "(model-serving deploy stays a separate `agents deploy` step)."
        )
    if not receipt.ok:
        detail = "\n".join(f"  • {b}" for b in receipt.blockers)
        raise click.ClickException(
            "--deploy refused: the project is incomplete:\n"
            f"{detail}\n"
            "Fix the blockers (missing project files), then re-run with "
            "--deploy, or deploy later via `uv run apx-agent agents deploy`."
        )
    if receipt.warnings:
        detail = "\n".join(f"  • {w}" for w in receipt.warnings)
        raise click.ClickException(
            "--deploy refused: the identity check could not confirm workspace "
            f"access:\n{detail}\n"
            "The project was created. Authenticate (`databricks auth login`) "
            "or pick a catalog/schema you can read, then deploy later with "
            "`uv run apx-agent agents deploy`."
        )
    click.echo()
    click.echo("## Deploy (receipt-gated)")
    prev = Path.cwd()
    os.chdir(target)
    try:
        app_url = _deploy_apps(
            module="agent:agent",
            profile=profile,
            bundle_target="dev",
            no_run=False,
            auto_update_yml=False,
            auto_build_wheel=True,
            auto_experiment=True,
            vars=(),
            env_pairs=(),
            secret_env_pairs=(),
            json_output=False,
            readyz_gate=True,
            register_uc=True,
            uc_name=None,
        )
    finally:
        os.chdir(prev)
    click.echo()
    click.echo("## Deploy receipt")
    click.echo(f"  app_url:   {app_url or '(none)'}")
    click.echo("  readyz:    passed")
    return app_url


def _echo_post_materialize_next_steps(
    name: str,
    *,
    scaffold_target: str = "apps",
) -> None:
    """Print local next-step guidance when ``--deploy`` was not requested."""
    click.echo(
        f"Next: cd {name} && uv sync && uv run apx-agent agents run    # serve locally"
    )
    click.echo(
        "Tip: run `uv run apx-agent doctor` to check your environment before deploying."
    )
    if scaffold_target == "apps":
        click.echo(
            "      uv run apx-agent agents deploy                  # → Databricks Apps"
        )
    else:
        click.echo(
            "      uv run apx-agent agents deploy --model <endpoint> "
            "--name <catalog.schema.model>"
        )


@main.command()
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile for the LLM call. Falls back to $DATABRICKS_CONFIG_PROFILE.",
)
@click.option(
    "--dir", "directory",
    default=".",
    type=click.Path(file_okay=False),
    help="Directory to write the plan + spec files into. Default: current directory.",
)
@click.option("--force", is_flag=True, help="Overwrite existing output files.")
def onboard(profile: "str | None", directory: str, force: bool) -> None:
    """Interview a new non-profit org and generate a phased onboarding plan.

    Asks a few plain-language business questions, then writes:

    \b
    - <org-slug>-onboarding-plan.md — a human-readable phased execution plan.
    - <org-slug>-coworker.toml — a draft CoworkerTemplate.Spec block (written
      as <org-slug>-coworker.DRAFT.toml instead if it fails validation).

    Next step after review: apx-agent agents scaffold --coworker <path-to-toml>
    --catalog CAT --schema SCHEMA (replace TBD placeholders).
    """
    from apx_agent._publish import _slug

    result = _generate_onboarding_plan(profile)
    if not result.plan_markdown.strip():
        raise click.ClickException(
            "LLM returned no usable onboarding plan (even after retry). Re-run."
        )
    slug = _slug(result.org_name)
    out_dir = Path(directory)
    out_dir.mkdir(parents=True, exist_ok=True)

    plan_path = out_dir / f"{slug}-onboarding-plan.md"
    if plan_path.exists() and not force:
        raise click.ClickException(f"{plan_path} already exists. Pass --force to overwrite.")
    plan_path.write_text(result.plan_markdown)
    click.echo(f"\nWrote {plan_path}")

    if result.validation_error is None:
        spec_path = out_dir / f"{slug}-coworker.toml"
    else:
        spec_path = out_dir / f"{slug}-coworker.DRAFT.toml"
    if spec_path.exists() and not force:
        raise click.ClickException(f"{spec_path} already exists. Pass --force to overwrite.")

    spec_content = result.spec_toml
    if result.validation_error is not None:
        spec_content = (
            f"# UNVALIDATED — generated spec failed validation: {result.validation_error}\n"
            "# Review and fix before use.\n\n" + spec_content
        )
    spec_path.write_text(spec_content)

    if result.validation_error is None:
        click.echo(f"Wrote {spec_path}")
        click.echo(
            f"\nNext step: apx-agent agents scaffold --coworker {spec_path} "
            f"--catalog CAT --schema SCHEMA"
        )
    else:
        click.echo(
            f"Wrote {spec_path} (UNVALIDATED — {result.validation_error})\n"
            "Review and fix the spec block before using it."
        )


@main.command()
@click.argument("description", required=False, default=None)
@click.option(
    "--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
    help="Databricks CLI profile for the LLM calls and workspace probing.",
)
@click.option("--catalog", default=None, help="Catalog for the agent's data source. Skips auto-detection.")
@click.option("--schema", default=None, help="Schema for the agent's data source. Skips auto-detection.")
@click.option(
    "--demo", is_flag=True, default=False,
    help="Allow samples.nyctaxi when no catalog/schema resolves. "
         "Without --demo, generate fails closed instead of silent demo fallback.",
)
@click.option(
    "--dir", "directory", default=".", type=click.Path(file_okay=False),
    help="Directory to write the project into. Default: current directory.",
)
@click.option("--force", is_flag=True, help="Overwrite an existing project directory.")
@click.option(
    "--deploy", is_flag=True, default=False,
    help="After a green governance receipt, deploy to Databricks Apps "
         "(bundle-target=dev) and append the live app URL + readyz to the "
         "receipt. Refuses when the receipt has blockers (missing files) or "
         "warnings (the identity check could not confirm access); the project "
         "is still created and can be deployed later with `agents deploy`. "
         "Default is local only.",
)
def generate(
    description: "str | None", profile: "str | None",
    catalog: "str | None", schema: "str | None",
    demo: bool,
    directory: str, force: bool, deploy: bool,
) -> None:
    """Describe an agent in plain English; an LLM authors it as a real project.

    Classifies your description into a template (base/data/coworker), asks
    only for whatever it couldn't confidently fill in, then authors and
    materializes a durable, hand-editable project — the same output shape
    `apx-agent agents scaffold` produces, just described in English instead
    of flags.

    Data/coworker agents require a resolvable Unity Catalog source
    (``--catalog``/``--schema``, classifier hints, or a non-demo discovery
    hit). Pass ``--demo`` to opt into ``samples.nyctaxi``.

    Pass ``--deploy`` to receipt-gate an Apps deploy after materialize.
    """
    from ._yaml_spec import load_spec

    if not description:
        description = cast(str, click.prompt("Describe the agent you want (plain English)"))

    click.echo("\nClassifying your description...")
    classification = _classify_agent_description(profile, description)

    data_source = _resolve_generate_data_source(
        classification, catalog, schema, profile, allow_demo=demo,
    )
    _assert_generate_data_source_readable(data_source, profile, allow_demo=demo)

    filled: "dict[str, str]" = {}
    field_prompts = {
        "persona": "Analyst persona (e.g. a revenue operations analyst)",
        "objective": "What should the agent surface? (e.g. unbilled deals)",
        "join_key": "Join key between the two systems (e.g. account_id)",
    }
    for field in classification.missing:
        prompt_text = field_prompts.get(field)
        if prompt_text:
            filled[field] = click.prompt(prompt_text)

    click.echo("Generating agent spec...")
    yaml_text = _author_agent_yaml(profile, classification, data_source, filled)

    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(yaml_text)
        tmp_yaml_path = Path(f.name)
    try:
        config = load_spec(tmp_yaml_path, strict=False)
    finally:
        tmp_yaml_path.unlink(missing_ok=True)

    # config.name comes from the LLM-authored YAML — sanitize before using it
    # as a filesystem path component, matching scaffold's existing guard.
    target = Path(directory) / Path(config.name).name
    _materialize_agent(
        config, target, force=force, profile=profile, deploy=deploy,
    )


def _pick_template() -> str:
    """List registered templates and return the user's selection."""
    from ._template import template_registry
    templates = template_registry.list()
    if not templates:
        raise click.ClickException("No templates registered.")
    click.echo("\nAvailable templates:")
    for i, t in enumerate(templates, 1):
        click.echo(f"  {i:2}. {t.name:<12} {t.title} — {t.description}")
    raw = click.prompt("Select template", default="1")
    try:
        idx = int(raw) - 1
        if not 0 <= idx < len(templates):
            raise ValueError
    except ValueError:
        raise click.ClickException(f"Invalid selection: {raw!r}")
    return templates[idx].name


def _scaffold_sanity_check(
    ws: "Any | None",
    template: str,
    catalog: str | None,
    schema: str | None,
) -> None:
    """Warn about common mistakes without blocking the user."""
    needs_data = template in ("data", "coworker")
    if needs_data and not catalog:
        click.echo("  Warning: --catalog is not set. The agent will have no data source.", err=True)
        return
    if needs_data and catalog == "hive_metastore":
        click.echo(
            "  Warning: hive_metastore is a legacy catalog. "
            "Consider migrating your tables to Unity Catalog for full governance.",
            err=True,
        )
    if needs_data and catalog and schema and ws is not None:
        tables = _ws_list_tables(ws, catalog, schema)
        if not tables:
            click.echo(
                f"  Warning: no tables found in {catalog}.{schema}. "
                "The agent will be grounded on an empty schema — add data first.",
                err=True,
            )


def _ws_list_schemas(ws: "Any", catalog: str, limit: int | None = None) -> list[str]:
    try:
        names = [
            s.name for s in ws.schemas.list(catalog_name=catalog)
            if s.name and s.name not in _SKIP_SCHEMAS
        ]
        names.sort()
        return names if limit is None else names[:limit]
    except Exception as exc:
        click.echo(
            f"  (warning: could not list schemas in {catalog} — "
            f"{_sanitize_exc_message(exc)})",
            err=True,
        )
        return []


def _ws_list_tables(ws: "Any", catalog: str, schema: str, limit: int = 100) -> list[Any]:
    try:
        return list(ws.tables.list(catalog_name=catalog, schema_name=schema))[:limit]
    except Exception as exc:
        click.echo(
            f"  (warning: could not list tables in {catalog}.{schema} — "
            f"{_sanitize_exc_message(exc)})",
            err=True,
        )
        return []


def _ws_list_functions(ws: "Any", catalog: str, schema: str, limit: int = 100) -> list[Any]:
    try:
        return list(ws.functions.list(catalog_name=catalog, schema_name=schema))[:limit]
    except Exception as exc:
        click.echo(
            f"  (warning: could not list functions in {catalog}.{schema} — "
            f"{_sanitize_exc_message(exc)})",
            err=True,
        )
        return []


def _scaffold_wizard(
    ws: "Any | None",
    target: "str | None",
    template: "str | None",
    catalog: "str | None",
    schema: "str | None",
) -> "tuple[str, str, str | None, str | None, str | None, str | None, str | None]":
    """Directive first-time setup wizard.

    Asks one question at a time, only for values not already pinned by a
    flag. Returns ``(target, template, catalog, schema, persona, objective, join_key)``.
    """
    # --- deployment target: Databricks Apps (Model Serving was removed) ---
    target = "apps"

    # --- agent template ---
    if template is None:
        if target == "apps":
            click.echo("\nAgent type:")
            click.echo("  1. Base       — plain agent, you bring the tools")
            click.echo("  2. Data       — grounded in your UC schema, SQL tools included")
            click.echo("  3. Coworker   — joins two source systems; persona + join key + objective")
            idx = click.prompt("Template", type=click.IntRange(1, 3), default=2)
            template = {1: "base", 2: "data", 3: "coworker"}[idx]
        else:
            template = "data"

    # --- catalog / schema / persona / objective / join_key (not needed for base) ---
    if template in ("data", "coworker"):
        # Gate: require a live workspace connection before asking for catalog/schema.
        # We extract the profile from the ws config if one was already passed in.
        if ws is None or not _ws_is_connected(ws):
            existing_profile = getattr(getattr(ws, "config", None), "profile", None) if ws else None
            ws = _gate_workspace_for_scaffold(existing_profile)
        catalog, schema, persona, objective, join_key = _interactive_resolve(
            ws, catalog, schema, None, None, None, template
        )
    else:
        persona = objective = join_key = None

    return target, template, catalog, schema, persona, objective, join_key


def _interactive_resolve(
    ws: "Any | None",
    catalog: "str | None",
    schema: "str | None",
    persona: "str | None",
    objective: "str | None",
    join_key: "str | None",
    template: str,
) -> "tuple[str | None, str | None, str | None, str | None, str | None]":
    """Prompt for any missing catalog/schema/persona/objective/join_key.

    Already-provided values pass through unchanged. Falls back to free-text
    prompts when ws is None or the listing is empty. Returns
    ``(catalog, schema, persona, objective, join_key)``.
    """
    if catalog is None:
        cat_list = _ws_list_catalogs(ws) if ws is not None else []
        if cat_list:
            click.echo("Available catalogs:")
            for i, c in enumerate(cat_list, 1):
                click.echo(f"  {i:2}. {c}")
            click.echo("   m. Enter a catalog name manually")
            raw = click.prompt("Choose a catalog", default="1").strip()
            if raw.lower() in {"m", "manual"}:
                catalog = click.prompt("Catalog").strip()
                while not catalog:
                    click.echo("  Catalog cannot be empty.")
                    catalog = click.prompt("Catalog").strip()
            else:
                try:
                    catalog = cat_list[int(raw) - 1]
                except (ValueError, IndexError):
                    raise click.ClickException(f"Invalid selection: {raw!r}") from None
        else:
            click.echo("  (no catalogs found in your workspace — enter a name manually)")
            while True:
                catalog = click.prompt("Catalog").strip()
                if catalog:
                    break
                click.echo("  Catalog cannot be empty.")

    if schema is None:
        sch_list = _ws_list_schemas(ws, catalog) if (ws is not None and catalog) else []
        if sch_list:
            click.echo(f"Available schemas in {catalog}:")
            for i, s in enumerate(sch_list, 1):
                click.echo(f"  {i:2}. {s}")
            click.echo("   m. Enter a schema name manually")
            raw = click.prompt("Choose a schema", default="1").strip()
            if raw.lower() in {"m", "manual"}:
                schema = click.prompt("Schema").strip()
                while not schema:
                    click.echo("  Schema cannot be empty.")
                    schema = click.prompt("Schema").strip()
            else:
                try:
                    schema = sch_list[int(raw) - 1]
                except (ValueError, IndexError):
                    raise click.ClickException(f"Invalid selection: {raw!r}") from None
        else:
            click.echo(f"  (no schemas found in {catalog} — enter a name manually)")
            while True:
                schema = click.prompt("Schema").strip()
                if schema:
                    break
                click.echo("  Schema cannot be empty.")

    if template == "coworker":
        if persona is None:
            raw = click.prompt(
                "Persona — who is this agent?\n"
                "  e.g. 'a payroll operations analyst', 'a fraud detection analyst'\n"
                "  Leave blank to skip",
                default="",
                show_default=False,
            )
            persona = raw.strip() or None

        if join_key is None:
            raw = click.prompt(
                "Join key — the business entity linking the two source systems\n"
                "  e.g. 'employee ID', 'opportunity ID', 'asset serial number'\n"
                "  Leave blank to skip",
                default="",
                show_default=False,
            )
            join_key = raw.strip() or None

        if objective is None:
            raw = click.prompt(
                "Objective — what is this agent designed to do?\n"
                "  e.g. 'surface mismatches between hours worked and paychecks issued'\n"
                "       'detect fraudulent transactions and flag anomalies'\n"
                "  Leave blank to skip",
                default="",
                show_default=False,
            )
            objective = raw.strip() or None

    return catalog, schema, persona, objective, join_key


def _write_okf_bundle_for_scaffold(target: Path, manifest: dict, *, force: bool) -> None:
    """Write the OKF bundle (source of truth) next to the derived schema.json cache."""
    from datetime import datetime, timezone
    from ._okf import write_okf_bundle

    okf_root = target / ".apx" / "okf"
    if okf_root.exists() and not force:
        click.echo(f"  skip   {okf_root} (exists; pass --force to overwrite)")
        return
    write_okf_bundle(manifest, okf_root, timestamp=datetime.now(timezone.utc).isoformat())
    click.echo(f"  write  {okf_root} (OKF bundle)")




def _is_inside_framework_repo(target: Path) -> bool:
    """True when ``target.parent`` is the apx-agent framework's ``python/``
    directory — the one layout where the editable ``path = ".."`` source in
    the scaffolded pyproject resolves to a real Python project.

    Anywhere else, the editable source breaks ``uv sync`` (the parent isn't
    a Python project), so the scaffold needs to emit a git+https install
    instead. Detection is: parent has a pyproject whose ``[project].name``
    is ``apx-agent``.
    """
    try:
        parent_pyproject = target.resolve().parent / "pyproject.toml"
        if not parent_pyproject.is_file():
            return False
        import tomllib
        data = tomllib.loads(parent_pyproject.read_text())
        return data.get("project", {}).get("name") == "apx-agent"
    except Exception:
        return False


def _find_nearby_framework_python(start: Path) -> Path | None:
    """Walk up from ``start`` looking for an apx-agent framework checkout.

    Returns the framework's ``python/`` subdir if found — the directory the
    user almost always wants to scaffold INSIDE, because the scaffolded
    pyproject's editable ``path = ".."`` source only resolves there. Returns
    ``None`` if no checkout is found anywhere on the path to the filesystem
    root, in which case the scaffold falls through to the git+https install.
    """
    import tomllib
    for candidate in [start.resolve(), *start.resolve().parents]:
        py_pyproject = candidate / "python" / "pyproject.toml"
        if not py_pyproject.is_file():
            continue
        try:
            data = tomllib.loads(py_pyproject.read_text())
        except Exception:
            continue
        if data.get("project", {}).get("name") == "apx-agent":
            return candidate / "python"
    return None


def _scaffold_install_ref() -> str:
    """Git ref to pin in scaffolded pyprojects when installing apx-agent from
    GitHub.

    Prefer a resolved VCS commit SHA (PEP 610 ``direct_url.json``) so
    generated repos pin a reproducible build. Fall back to ``vX.Y.Z`` when
    the running install is a clean release tag, else ``main``.
    """
    discovered = discover_framework_sha()
    if discovered.sha:
        return discovered.sha
    try:
        v = importlib.metadata.version("apx-agent")
    except Exception:
        return "main"
    return f"v{v}" if re.match(r"^\d+\.\d+\.\d+$", v) else "main"


def _scaffold_apps(
    target: Path, name: str, force: bool, catalog: str, schema: str,
    table: str | None = None, template: str = "data",
    persona: str | None = None, objective: str | None = None,
    join_key: str | None = None,
    instructions: str | None = None,
    ci: CiProvider | None = "github",
    trace_warehouse_default: str | None = None,
    profile: str | None = None,
    runtime: str = "responses_agent",
    declared_user_scopes: tuple[str, ...] = (),
) -> None:
    """Write a Databricks Apps-ready project layout into ``target``.

    Native projects use the packaged launcher. ResponsesAgent compatibility
    projects include ``agent_server/``, ``scripts/``, ``databricks.yml`` and
    optional Bundle CI templates.
    """
    if template == "base":
        prelude = extra_tools = ""
        manifest = None
    else:
        prelude, extra_tools = _example_tool_block(catalog, schema, table)
        manifest = _schema_manifest_for_scaffold(catalog, schema, profile)

    # Pick the apx-agent install ref that will let ``uv sync`` succeed from
    # this scaffold directory. Inside the framework repo, use the editable
    # parent-dir source (fast dev loop). Outside, embed a pinned git+https
    # URL in the dep line so the user doesn't need a sibling checkout.
    if _is_inside_framework_repo(target):
        apx_dep = '"apx-agent[eval]",'
        apx_source = (
            "[tool.uv.sources]\n"
            "# Editable local install — keeps `uv sync` working from this directory.\n"
            "# At deploy time apx-agent agents deploy builds a wheel and rewrites .build/pyproject.toml\n"
            "# to reference it (since the App container can't resolve \"..\").\n"
            'apx-agent = { path = "..", editable = true }\n'
        )
    else:
        ref = _scaffold_install_ref()
        apx_dep = (
            f'"apx-agent[eval] @ '
            f'git+https://github.com/stuagano/apx-agent.git@{ref}#subdirectory=python",'
        )
        apx_source = (
            "# [tool.uv.sources] intentionally omitted — the git+https URL in\n"
            "# [project].dependencies above is the install source. Bump the @ref\n"
            "# in that URL to upgrade (prefer a commit SHA); then\n"
            "# `uv lock --upgrade-package apx-agent && uv sync`. See docs/upgrade.md.\n"
        )

    persona_arg = f", persona={repr(persona)}" if persona else ""
    objective_arg = f", objective={repr(objective)}" if objective else ""
    join_key_arg = f", join_key={repr(join_key)}" if join_key else ""
    instructions_arg = f", instructions={repr(instructions)}" if instructions else ""
    instructions_value = repr(instructions) if instructions else repr("You are a helpful assistant.")

    name_slug = _apx_name_slug(name)
    workspace_app_name = name_slug.replace("_", "-")
    trace_table_prefix = _apx_trace_table_prefix(name)

    # Emit the knowledge knob iff the bundle is actually being written (manifest is not None).
    # This keeps pyproject.toml coherent: the knob resolves iff the bundle exists on disk.
    knowledge_line = 'knowledge = "./.apx/okf"\n' if manifest is not None else ""
    knowledge_arg = ', knowledge="./.apx/okf"' if manifest is not None else ""

    # Splice UC catalog/schema as DAB variables only when this template
    # actually has a data source (#323) — a base LlmAgent scaffold has no
    # catalog/schema and would otherwise get dead config in databricks.yml.
    catalog_schema_vars_block = (
        _SCAFFOLD_CATALOG_SCHEMA_VARS_BLOCK if (catalog and schema) else ""
    )
    catalog_schema_env_block = (
        _SCAFFOLD_CATALOG_SCHEMA_ENV_BLOCK if (catalog and schema) else ""
    )
    catalog_schema_config_block = (
        f'catalog = "{catalog}"\nschema = "{schema}"\n' if (catalog and schema) else ""
    )
    registered_model_config_block = (
        f'registered_model = "{catalog}.{schema}.{name_slug}"\n'
        if (catalog and schema) else ""
    )
    trace_location_args = (
        f"catalog_name=\"{catalog}\", "
        f"schema_name=\"{schema}\", "
        f"table_prefix=\"{trace_table_prefix}\""
        if (catalog and schema) else ""
    )

    # Runtime settings live on the agent (3b-3c): literal kwargs on the root constructor, so
    # deploy's static pre-import read sees target/session. The native runtime injects its own.
    settings_arg = "" if runtime == "durable_agent_server" else (
        ', target="responses_agent", model="databricks-claude-sonnet-4-6", '
        'description="An apx-agent on Databricks Apps.", '
        'examples=["Show me a few sample rows from the data you can access", "What questions can you answer?"]'
    )
    registration = catalog_schema_config_block + registered_model_config_block
    deploy_block = f"[tool.apx.deploy]\n{registration}\n" if registration else ""

    def _sub(template: str) -> str:
        return (
            template.replace("<CATALOG_SCHEMA_VARS_BLOCK>\n", catalog_schema_vars_block)
            .replace("<CATALOG_SCHEMA_ENV_BLOCK>\n", catalog_schema_env_block)
            .replace("<CATALOG_SCHEMA_CONFIG_BLOCK>", catalog_schema_config_block)
            .replace("<REGISTERED_MODEL_CONFIG_BLOCK>", registered_model_config_block)
            .replace("<WORKSPACE_APP_NAME>", workspace_app_name)
            .replace("<APP_NAME>", name)
            .replace("<APP_NAME_SLUG>", name_slug)
            .replace("<CATALOG>", catalog)
            .replace("<SCHEMA>", schema)
            .replace("<TRACE_LOCATION_ARGS>", trace_location_args)
            .replace("<TRACE_TABLE_PREFIX>", trace_table_prefix)
            .replace("<TRACE_WAREHOUSE_DEFAULT>", trace_warehouse_default or "")
            .replace("<EXAMPLE_TOOL>", prelude)
            .replace("<EXTRA_TOOLS>", extra_tools)
            .replace("<PERSONA_ARG>", persona_arg)
            .replace("<OBJECTIVE_ARG>", objective_arg)
            .replace("<JOIN_KEY_ARG>", join_key_arg)
            .replace("<INSTRUCTIONS_ARG>", instructions_arg)
            .replace("<INSTRUCTIONS_VALUE>", instructions_value)
            .replace("<APX_AGENT_DEP>", apx_dep)
            .replace("<APX_AGENT_SOURCE>", apx_source)
            .replace("<KNOWLEDGE_LINE>", knowledge_line)
            .replace("<KNOWLEDGE_ARG>", knowledge_arg)
            .replace("<SETTINGS_ARG>", settings_arg)
            .replace("<DEPLOY_BLOCK>", deploy_block)
        )

    # No session store is emitted (ADR 0001: no new Lakebase stores). The commented
    # memory block is added only when a UC catalog/schema is known.
    pyproject = _sub(_SCAFFOLD_APPS_PYPROJECT)

    from ._project_gen import _START_HOST_CONTENT, _START_SERVER_CONTENT

    files: dict[str, str] = {
        "pyproject.toml": pyproject,
        "databricks.yml": _sub(_SCAFFOLD_APPS_DATABRICKS_YML),
        ".env.example": _SCAFFOLD_APPS_ENV_EXAMPLE,
        ".gitignore": _SCAFFOLD_GITIGNORE,
        "README.md": _sub(_SCAFFOLD_APPS_README),
        # ADK-style layout: the user's agent definition lives at top-level
        # ``agent.py``. ``agent_server/`` is framework boilerplate only.
        "agent.py": (
            _sub(_SCAFFOLD_APPS_AGENT_BASE) if template == "base"
            else _sub(_SCAFFOLD_APPS_AGENT_COWORKER if template == "coworker" else _SCAFFOLD_APPS_AGENT)
        ),
        "agent_server/__init__.py": "",
        "agent_server/start_host.py": _START_HOST_CONTENT,
        "agent_server/start_server.py": _START_SERVER_CONTENT,
        "scripts/__init__.py": "",
        "scripts/quickstart.py": _sub(_SCAFFOLD_APPS_QUICKSTART),
        "tests/test_agent_imports.py": _sub(_SCAFFOLD_APPS_TEST_IMPORT),
    }
    if runtime != "durable_agent_server":
        # The TOML's generic instructions used to overlay every Apps agent at finalize; keep that
        # final prompt exactly (3b-3c is a no-behavior-change move).
        files["agent.py"] += '\nagent.overlay_instructions("You are a helpful assistant.")\n'
        if catalog and schema:
            files["agent.py"] += _sub(_SCAFFOLD_MEMORY_HINT)
    if runtime == "durable_agent_server":
        from ._models import AgentConfig
        from ._project_gen import _build_pyproject

        config = AgentConfig(
            name=name, target=runtime,
            # Only an explicit --profile probes the gateway (#955); no implicit network.
            model=_pick_default_model(profile) if profile else _DEFAULT_MODEL_CANDIDATES[0],
            knowledge="./.apx/okf" if manifest is not None else None,
        )
        native_dep = apx_dep.replace("apx-agent[eval]", "apx-agent[eval,agentbricks]", 1)
        native_pyproject = _build_pyproject(config).replace(
            '"apx-agent[eval,agentbricks]",', native_dep,
        ) + "\n" + apx_source
        agent_source = files["agent.py"]
        # Runtime settings live on the agent (3b-3b): literal kwargs on the root constructor,
        # so deploy's static target read finds them without importing agent.py.
        name_kwarg = f'    name="{name}"'
        if name_kwarg in agent_source:
            agent_source = agent_source.replace(
                name_kwarg, f"{name_kwarg}, model={config.model!r}, target={runtime!r}", 1)
        if agent_source.startswith('"""'):
            agent_source = agent_source.split('"""', 2)[2]
        else:
            agent_source = "\n" + agent_source
        files = {
            "agent.py": f'"""{name} — agent behavior, hosted by the packaged APX launcher."""' + agent_source,
            "pyproject.toml": native_pyproject,
            ".gitignore": _SCAFFOLD_GITIGNORE,
            "README.md": (
                f"# {name}\n\n"
                "Edit `agent.py` for behavior and `pyproject.toml` for runtime settings.\n\n"
                "```sh\nuv sync\nuv run apx-agent agents run\n"
                "uv run apx-agent agents deploy --target apps --profile <profile>\n```\n"
            ),
        }
    if catalog and schema:
        files[".apx/sql/apx_agent_timeline.sql"] = _sub(_SCAFFOLD_APX_OBSERVABILITY_SQL)
    if manifest is not None:
        from ._okf import dump_schema_cache
        files[".apx/schema.json"] = dump_schema_cache(manifest)
    if ci is not None:
        files.update(render_ci_files(name, ci))
    for rel_path, content in files.items():
        path = target / rel_path
        if path.exists() and not force:
            click.echo(f"  skip   {path} (exists; pass --force to overwrite)")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        click.echo(f"  write  {path}")
    if manifest is not None:
        _write_okf_bundle_for_scaffold(target, manifest, force=force)
    if runtime == "durable_agent_server":
        from ._project_gen import write_agentbricks_project

        write_agentbricks_project(target, extra_user_scopes=declared_user_scopes)  # a standard Agent Bricks project (ADR 0001)


def _materialize_agent(
    config: "AgentConfig", target: Path, *, force: bool,
    source_dir: Path | None = None, profile: str | None = None,
    deploy: bool = False,
) -> None:
    """Compile *config* into a durable, hand-editable project at *target*.

    Shared by ``scaffold``'s gallery pick and ``generate`` — both start from
    an arbitrary structured spec (a gallery YAML, an LLM-authored YAML) that
    ``_scaffold_apps``'s scalar templating can't represent. Wraps
    ``generate_project()`` (the compiler ``run``/``deploy`` already use for
    standalone ``.yaml`` specs) and adds the auxiliary files it doesn't write
    but ``_scaffold_apps`` does, so output quality doesn't depend on which
    authoring path produced the config.

    When ``deploy`` is True, a green governance receipt gates an Apps deploy.
    """
    from ._models import is_native_durable_project
    from ._project_gen import generate_project

    if target.exists() and not force and any(target.iterdir()):
        raise click.ClickException(
            f"{target} already exists and is not empty. Pass --force to overwrite."
        )
    target.mkdir(parents=True, exist_ok=True)

    generate_project(config, target, source_dir=source_dir)

    aux_files = {
        ".env.example": _SCAFFOLD_APPS_ENV_EXAMPLE,
        ".gitignore": _SCAFFOLD_GITIGNORE,
        "README.md": _SCAFFOLD_APPS_README.replace("<APP_NAME>", config.name),
        "scripts/__init__.py": "",
        "scripts/quickstart.py": _SCAFFOLD_APPS_QUICKSTART.replace("<APP_NAME>", config.name),
    }
    if is_native_durable_project(config):
        # Native projects (dedicated, or any Apps API deploy — App Space
        # included, #1363) share the Bundle-free aux set with generate_project
        # and destroy. Only the generated-files sentence differs: the Apps API
        # host keeps its own entrypoint, so server.py/app.yaml are NOT project
        # files there — app.yaml is staged into .build at deploy time.
        generated_note = (
            "This is a standard Agent Bricks project: `agentbricks doctor .` passes. "
            "`server.py` and `app.yaml` are generated by APX; `agent.toml` is yours to edit.\n"
        )
        if config.deploy is not None and config.deploy.backend == "apps_api":
            generated_note = (
                "This project deploys through the Apps API without a Bundle: `agent.toml` "
                "is yours to edit; APX generates the `app.yaml` entrypoint into the staged "
                "build at deploy time.\n"
            )
        aux_files = {
            ".gitignore": _SCAFFOLD_GITIGNORE,
            "README.md": (
                f"# {config.name}\n\n"
                "Edit `agent.py` for agent behavior and `pyproject.toml` for runtime settings.\n\n"
                "```sh\nuv sync\nuv run apx-agent agents run\n"
                "uv run apx-agent agents deploy --target apps --profile <profile>\n```\n\n"
                f"{generated_note}"
            ),
        }
    for rel_path, content in aux_files.items():
        path = target / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or force:
            path.write_text(content)

    # Ground the materialized agent the same way scaffold/run/deploy do: bake
    # .apx/schema.json so the DataAgent declares its UC tables (no runtime
    # DESCRIBE; the dev-UI DATA panel shows them). generate_project() writes no
    # .apx/, so without this a gallery-picked or generated data/coworker project
    # runs ungrounded. Best-effort — falls back to live introspection when the
    # template has no resolved catalog/schema or the schema can't be read.
    if _bake_schema_into_project(target, config, profile):
        click.echo("  baked .apx/schema.json from the UC schema", err=True)

    click.echo()
    click.echo(f"Scaffolded {config.name} at {target} (target=apps).")
    receipt = _emit_governance_receipt(target, config, profile=profile)
    if deploy:
        _deploy_receipt_gated(target, receipt, profile=profile)
        return
    _echo_post_materialize_next_steps(config.name)


def _scaffold_runtime_config(config: "AgentConfig", runtime: str | None) -> "AgentConfig":
    """Default new specs to native while preserving explicitly declared contracts."""
    from ._models import AgentConfig

    selected = runtime or (config.target if "target" in config.model_fields_set else "durable_agent_server")
    try:
        return AgentConfig.model_validate(config.model_dump() | {"target": selected})
    except ValueError as exc:
        raise click.ClickException(
            f"The declaration is incompatible with {selected}: {exc}. "
            "Use --runtime responses_agent for compatibility or update the declaration."
        ) from exc


def _scaffold_from_gallery(
    gallery_yaml_path: Path,
    name: str,
    catalog: "str | None",
    schema: "str | None",
) -> "AgentConfig":
    """Patch a gallery YAML's name/catalog/schema/memory-table fields and
    return the validated AgentConfig — ready for _materialize_agent."""
    import yaml as _yaml
    from ._models import AgentConfig

    data = _yaml.safe_load(gallery_yaml_path.read_text())
    data["name"] = name
    if catalog and "template" in data:
        data["template"]["catalog"] = catalog
    if schema and "template" in data:
        data["template"]["schema"] = schema
    # warehouse_id is optional and auto-detected at runtime; remove the $VAR placeholder
    if "template" in data and "warehouse_id" in data["template"]:
        del data["template"]["warehouse_id"]
    # patch memory/session table names to use the agent name + resolved catalog/schema
    safe_name = name.replace("-", "_")
    cat = catalog or "$CATALOG"
    sch = schema or "$SCHEMA"
    for section in ("memory", "session"):
        if section in data and "table_name" in data[section]:
            suffix = "memory" if section == "memory" else "sessions"
            data[section]["table_name"] = f"{cat}.{sch}.apx_{safe_name}_{suffix}"
    return AgentConfig.model_validate(data)


def _prompt_for_instructions() -> str | None:
    """Ask what the agent should do. Returns None when left blank (fill later)."""
    raw = click.prompt(
        "\nWhat should this agent do?  (its instructions)\n"
        "  e.g. 'Answer questions about Salesforce opportunities and pipeline health.'\n"
        "  Leave blank to fill in the YAML later",
        default="",
        show_default=False,
    )
    return raw.strip() or None


class _ScaffoldDataSource(NamedTuple):
    catalog: str
    schema: str
    table: str | None


def _resolve_scaffold_data_source(
    template: str, catalog: str | None, schema: str | None, profile: str | None
) -> _ScaffoldDataSource:
    """Resolve the scaffold's data source: explicit > auto-detect > demo fallback.

    The ``base`` template has no data source (returns empty catalog/schema). A
    materialized agent.py needs a concrete catalog/schema — unlike a YAML spec it
    can't defer to ``$CATALOG``/``$SCHEMA`` — so this runs before the gallery
    pick. Echoes the chosen source (with guidance on the unreachable-workspace
    fallback) as a side effect, matching the prior inline behaviour.
    """
    if template == "base":
        return _ScaffoldDataSource(catalog or "", schema or "", None)
    if catalog and schema:
        table = _probe_first_table(catalog, schema, profile)
        extra = f" (example tool over `{table}`)" if table else ""
        click.echo(f"# data source: {catalog}.{schema}{extra}")
        return _ScaffoldDataSource(catalog, schema, table)
    found = _discover_default_data(profile)
    if found:
        catalog, schema, table = found
        extra = f" (example tool over `{table}`)" if table else ""
        click.echo(
            f"# data source: {catalog}.{schema} — auto-detected from your "
            f"workspace{extra}"
        )
        return _ScaffoldDataSource(catalog, schema, table)
    click.echo(
        "# data source: samples.nyctaxi (fallback — couldn't reach the "
        "workspace; run `databricks auth login` if you haven't authenticated, "
        "or pass --catalog/--schema to ground the agent in your own data)"
    )
    return _ScaffoldDataSource("samples", "nyctaxi", None)


def _echo_scaffold_next_steps(
    name: str,
    target: Path,
    scaffold_target: str,
    *,
    catalog: str | None = None,
    schema: str | None = None,
    profile: str | None = None,
    deploy: bool = False,
) -> None:
    """Receipt + optional receipt-gated deploy + next-step guidance."""
    click.echo()
    click.echo(f"Scaffolded {name} at {target} (target={scaffold_target}).")
    receipt = _emit_governance_receipt(
        target, catalog=catalog, schema=schema, profile=profile,
    )
    if deploy:
        _deploy_receipt_gated(
            target, receipt, profile=profile, scaffold_target=scaffold_target,
        )
        return
    _echo_post_materialize_next_steps(name, scaffold_target=scaffold_target)


@agents.command()
@click.argument("name")
@click.option(
    "--dir", "directory",
    default=".",
    type=click.Path(file_okay=False),
    help="Target directory. Default: current directory.",
)
@click.option(
    "--target", "scaffold_target",
    type=click.Choice(["apps", "model-serving"]),
    callback=_reject_model_serving("agents scaffold"),
    default=None,
    help=(
        "Deployment destination: 'apps' generates a native Agent Bricks project. "
        "--runtime responses_agent (deprecated) keeps the compatibility Bundle and dev UI."
    ),
)
@click.option("--runtime", type=click.Choice(["durable_agent_server", "responses_agent"]), default=None,
              help="Apps runtime: durable_agent_server for new projects; responses_agent is deprecated. Existing projects retain their runtime.")
@click.option("--force", is_flag=True, help="Overwrite existing files.")
@click.option(
    "--here", is_flag=True,
    help=(
        "Stay in the current directory even if an apx-agent framework "
        "checkout is detected nearby. By default the scaffold redirects "
        "into the framework's python/ subdir so the editable install "
        "resolves; use --here to override and emit a git+https install."
    ),
)
@click.option(
    "--catalog", default=None,
    help="Catalog for the default DataAgent. Skips workspace auto-detection.",
)
@click.option(
    "--schema", default=None,
    help="Schema for the default DataAgent. Skips workspace auto-detection.",
)
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile used to probe the workspace for a default "
         "catalog/schema. Falls back to $DATABRICKS_CONFIG_PROFILE.",
)
@click.option(
    "--template", "scaffold_template",
    type=click.Choice(["base", "data", "coworker", "list"]),
    default=None,
    help=(
        "Agent kind: 'base', 'data', 'coworker', or 'list' to pick interactively. "
        "Shorthand: --coworker / --data."
    ),
)
@click.option(
    "--coworker", "coworker_spec", default=None, is_eager=False,
    metavar="[list|NAME|PATH.toml]",
    help=(
        "Pick a coworker: 'list' to browse the gallery, a gallery name, "
        "or a path to a `*-coworker.toml` from `apx-agent onboard`. "
        "TOML paths with TBD-catalog/TBD-schema require --catalog/--schema. "
        "For natural-language authoring, use `apx-agent generate` instead."
    ),
)
@click.option("--data", "use_data", is_flag=True, default=False,
              help="Shorthand for --template data.")
@click.option(
    "--lakebase/--no-lakebase", "lakebase", default=None,
    help="Deprecated (ADR 0001): scaffolds no longer emit Lakebase stores. --lakebase is "
    "rejected; --no-lakebase is accepted and does nothing. Declare a managed session store instead.",
)
@click.option(
    "--interactive/--no-interactive", "interactive", default=None,
    help="Run the setup wizard (target, template, catalog, schema, persona). "
         "Defaults to on when stdin is a TTY.",
)
@click.option(
    "--deploy", is_flag=True, default=False,
    help="After a green governance receipt, deploy to Databricks Apps "
         "(bundle-target=dev) and append the live app URL + readyz to the "
         "receipt. Requires --target apps. Refuses when the receipt has "
         "blockers (missing files) or warnings (the identity check could not "
         "confirm access); the project is still created and can be deployed "
         "later with `agents deploy`. Default is local only.",
)
@click.option(
    "--ci",
    "ci_provider",
    type=click.Choice(["github", "gitlab", "none"]),
    default=None,
    help=(
        "Bundle CI templates for ResponsesAgent Apps scaffolds (default: github; native: none). "
        "'github' writes .github/workflows (PR→main unit, PR→release staging "
        "deploy, push→release gated prod). 'gitlab' writes .gitlab-ci.yml. "
        "'none' skips CI files."
    ),
)
@click.option(
    "--genie", "genie_scope", is_flag=True, default=False,
    help="Pre-declare the genie user API scope in the generated agent.toml, so a "
         "genie_space= added to agent.py later deploys without an agent.toml edit.",
)
@click.option(
    "--vector-search", "vector_search_scope", is_flag=True, default=False,
    help="Pre-declare the vector-search user API scope in the generated agent.toml, "
         "so a vector_index= added to agent.py later deploys without an agent.toml edit.",
)
def scaffold(
    name: str, directory: str, scaffold_target: str | None, force: bool, here: bool,
    catalog: str | None, schema: str | None, profile: str | None,
    scaffold_template: str | None, coworker_spec: str | None, use_data: bool,
    lakebase: bool | None, interactive: bool | None, deploy: bool,
    ci_provider: str | None, runtime: str | None,
    genie_scope: bool, vector_search_scope: bool,
) -> None:
    """Generate a new agent project at <NAME>.

    With ``--target apps`` (the default) writes agent.py and pyproject.toml for
    the native Agent Bricks runtime. Use ``--runtime responses_agent`` for the
    compatibility Bundle/dev UI.

    The default agent is a ``DataAgent`` grounded in real data: unless you pass
    ``--catalog``/``--schema``, the workspace is probed (best-effort) for a
    catalog/schema you can read — preferring ``samples.nyctaxi`` — so a fresh
    ``apx-agent agents run`` can answer a real question immediately.

    Pass ``--deploy`` to receipt-gate an Apps deploy after scaffold.
    """
    # One connect warning per scaffold run (#1367): catalog detection, the
    # grounding bake, and the governance receipt each probe the workspace.
    guard_token = _scaffold_connect_warned.set(set())
    try:
        _scaffold_impl(
            name, directory, scaffold_target, force, here, catalog, schema,
            profile, scaffold_template, coworker_spec, use_data, lakebase,
            interactive, deploy, ci_provider, runtime,
            genie_scope, vector_search_scope,
        )
    finally:
        _scaffold_connect_warned.reset(guard_token)


def _scaffold_impl(
    name: str, directory: str, scaffold_target: str | None, force: bool, here: bool,
    catalog: str | None, schema: str | None, profile: str | None,
    scaffold_template: str | None, coworker_spec: str | None, use_data: bool,
    lakebase: bool | None, interactive: bool | None, deploy: bool,
    ci_provider: str | None, runtime: str | None,
    genie_scope: bool, vector_search_scope: bool,
) -> None:
    if lakebase:
        from ._memory_wiring import LAKEBASE_DEPRECATION  # noqa: PLC0415

        raise click.UsageError(f"--lakebase: {LAKEBASE_DEPRECATION}")
    target = Path(directory) / name

    # Auto-redirect into the framework's python/ subdir when the user is
    # standing in (or under) an apx-agent checkout but not at the right level.
    # Without this, a scaffold at e.g. ~/apx-agent/MyAgent embeds an editable
    # `path = ".."` that resolves to ~/apx-agent — which isn't a Python project
    # — and `uv sync` fails with a confusing "not a Python project" error.
    if not here and directory == ".":
        framework_python = _find_nearby_framework_python(Path.cwd())
        if framework_python is not None and framework_python != Path.cwd().resolve():
            new_target = framework_python / name
            click.echo(
                f"Note: scaffolding inside the apx-agent repo → {new_target}  "
                f"(use --here to scaffold at the current location instead)",
                err=True,
            )
            target = new_target

    # ``name`` may be a path (e.g. "examples/my-agent"); the project/agent name
    # baked into the templates must be the bare directory name, or it produces
    # an invalid PEP 508 ``[project].name`` that breaks ``uv sync``.
    project_name = Path(name).name

    # Build the scaffold-time WorkspaceClient at most once and reuse it across
    # the list-picker, explicit-sanity-check, and wizard branches (#522). Some
    # flag combinations (e.g. --template + --catalog + --interactive) reach two
    # of these branches in one invocation; without caching each constructed its
    # own client and re-ran the workspace handshake. None is a valid cached
    # value (offline / unreachable) — cache it too so we don't retry per branch.
    _ws_cache: "list[Any]" = []

    def _scaffold_ws() -> "Any":
        if not _ws_cache:
            _ws_cache.append(_make_ws_for_scaffold(profile))
        return _ws_cache[0]

    # Resolve shorthand template flags before any other logic.
    if coworker_spec is not None:
        scaffold_template = "coworker"
    elif use_data:
        scaffold_template = "data"

    if target.exists() and not force:
        if any(target.iterdir()):
            raise click.ClickException(
                f"{target} already exists and is not empty. Pass --force to overwrite."
            )
    target.mkdir(parents=True, exist_ok=True)

    # -----------------------------------------------------------------------
    # Step 0: template/catalog/schema pickers and sanity check.
    # Triggered by passing "list" as the value for any of these options.
    # -----------------------------------------------------------------------
    if scaffold_template == "list" or catalog == "list" or schema == "list":
        ws = _scaffold_ws()
        if scaffold_template == "list":
            scaffold_template = _pick_template()
        if catalog == "list":
            click.echo("\nAvailable catalogs:")
            catalog = _pick_from_list(_ws_list_catalogs(ws), "Select catalog")
        if schema == "list":
            click.echo(f"\nAvailable schemas in {catalog}:")
            schema = _pick_from_list(_ws_list_schemas(ws, catalog or ""), "Select schema")
        click.echo(f"\n→ apx-agent agents scaffold {name} --template {scaffold_template or 'coworker'} --catalog {catalog} --schema {schema}\n")
        _scaffold_sanity_check(ws, scaffold_template or "coworker", catalog, schema)
    elif scaffold_template and (catalog or schema):
        # Even without "list", run the sanity check when template+catalog are explicit.
        _scaffold_sanity_check(_scaffold_ws(), scaffold_template, catalog, schema)

    # -----------------------------------------------------------------------
    # Step 1: run the setup wizard or apply CLI defaults.
    # The wizard fires in a TTY (or with --interactive) and asks for anything
    # not already pinned by a flag. --no-interactive / CI stdin skips it.
    # -----------------------------------------------------------------------
    persona: str | None = None
    objective: str | None = None
    interactive_mode = interactive if interactive is not None else (sys.stdin.isatty() and scaffold_template is None)

    join_key: str | None = None
    if interactive_mode:
        _ws = _scaffold_ws()
        scaffold_target, scaffold_template, catalog, schema, persona, objective, join_key = _scaffold_wizard(
            ws=_ws,
            target=scaffold_target,
            template=scaffold_template,
            catalog=catalog,
            schema=schema,
        )
        # Sanity-check the wizard's output the same way the --catalog list path does.
        _scaffold_sanity_check(_ws, scaffold_template, catalog, schema)
    else:
        scaffold_target = scaffold_target or "apps"
        scaffold_template = scaffold_template or "data"

    instructions: str | None = _prompt_for_instructions() if interactive_mode else None

    # -----------------------------------------------------------------------
    # Step 2: validate the combination before touching the filesystem.
    # -----------------------------------------------------------------------
    if scaffold_target == "model-serving" and scaffold_template == "coworker":
        raise click.ClickException(
            "--template coworker requires --target apps "
            "(model-serving coworker scaffold is a follow-up)."
        )
    if deploy and scaffold_target != "apps":
        raise click.UsageError(
            "--deploy only works with --target apps "
            "(model-serving deploy stays a separate `agents deploy` step)."
        )

    from ._inspection import static_agent_setting

    existing = _read_apx_agent_config(target / "pyproject.toml")
    # A literal target= on agent.py's root constructor is the declaration (3b-3b); the TOML is the fallback.
    existing_runtime = static_agent_setting(target / "agent.py", "target") or (
        existing.get("target", "responses_agent") if existing else None)
    if existing_runtime is None and any((target / path).exists() for path in ("databricks.yml", "agent.py")):
        existing_runtime = "responses_agent"
    if runtime is not None and existing_runtime is not None and runtime != existing_runtime:
        raise click.UsageError("Scaffold does not migrate existing runtimes; create a separate project for --runtime " + runtime)
    scaffold_runtime = runtime or existing_runtime or (
        "durable_agent_server" if scaffold_target == "apps" else "responses_agent"
    )
    if scaffold_target == "model-serving" and scaffold_runtime != "responses_agent":
        raise click.UsageError("Model Serving requires --runtime responses_agent.")
    if scaffold_runtime == "durable_agent_server":
        if ci_provider not in (None, "none"):
            raise click.UsageError("Bundle CI templates require --runtime responses_agent; native scaffolds omit them.")

    # --genie/--vector-search pre-declare the matching user API scopes in the
    # generated agent.toml (#1330), reusing the resource kind → scope map.
    from ._resources import _KIND_TO_SCOPE

    declared_scopes = tuple(sorted(
        _KIND_TO_SCOPE[kind]
        for enabled, kind in ((genie_scope, "genie_space"), (vector_search_scope, "vector_search_index"))
        if enabled
    ))
    if declared_scopes and scaffold_runtime != "durable_agent_server":
        raise click.UsageError(
            "--genie/--vector-search pre-declare agent.toml user API scopes; "
            "only the native (durable_agent_server) runtime writes agent.toml.")
    if declared_scopes and coworker_spec:
        raise click.UsageError("--genie/--vector-search do not apply to --coworker scaffolds.")

    # Native deploys always get the agent-bricks- prefix (#1333): surface the
    # deployed name and its remaining budget now, not at deploy time.
    if scaffold_target == "apps" and scaffold_runtime == "durable_agent_server":
        from ._agentbricks_deploy import (  # noqa: PLC0415
            AGENT_BRICKS_MAX_APP_NAME_LEN,
            AGENT_BRICKS_PREFIX,
            agent_bricks_app_name,
        )

        deployed_name = agent_bricks_app_name(project_name)
        budget = AGENT_BRICKS_MAX_APP_NAME_LEN - len(deployed_name)
        if budget < 0:
            click.echo(
                f"  Warning: {deployed_name} is {len(deployed_name)} characters — over the "
                f"{AGENT_BRICKS_MAX_APP_NAME_LEN}-character Apps limit; deploy will reject it. "
                f"The {AGENT_BRICKS_PREFIX} prefix leaves "
                f"{AGENT_BRICKS_MAX_APP_NAME_LEN - len(AGENT_BRICKS_PREFIX)} characters for the "
                "declared name — pick a shorter one.",
                err=True,
            )
        else:
            click.echo(
                f"Note: native deploys add the {AGENT_BRICKS_PREFIX} prefix — "
                f"{project_name} deploys as {deployed_name} "
                f"({len(deployed_name)}/{AGENT_BRICKS_MAX_APP_NAME_LEN} characters used, {budget} remaining).",
                err=True,
            )


    # -----------------------------------------------------------------------
    # Step 3: onboard TOML handoff — before demo data-source resolve so TBD
    # placeholders are not silently overwritten by samples.nyctaxi.
    # -----------------------------------------------------------------------
    if coworker_spec is not None and coworker_spec not in ("", "list"):
        toml_coworker = _coworker_toml_path(coworker_spec)
        if toml_coworker is not None:
            config = _scaffold_from_coworker_toml(
                toml_coworker, project_name, catalog, schema,
            )
            config = _scaffold_runtime_config(config, runtime or existing_runtime)
            _materialize_agent(
                config, target, force=force, profile=profile, deploy=deploy,
            )
            return

    # -----------------------------------------------------------------------
    # Step 4: resolve the data source — explicit > auto-detect > demo fallback.
    # Runs before gallery / template materialize so agent.py always gets a
    # concrete catalog/schema (str, not Optional).
    # -----------------------------------------------------------------------
    catalog, schema, table = _resolve_scaffold_data_source(
        scaffold_template, catalog, schema, profile
    )

    # -----------------------------------------------------------------------
    # Step 5: gallery pick — materialize a full project directly.
    # -----------------------------------------------------------------------
    if coworker_spec is not None and coworker_spec not in ("",):
        if coworker_spec == "list":
            # --coworker list → interactive gallery picker
            _, gallery_yaml_path = _pick_coworker_gallery()
        else:
            # --coworker <name> → find by name in the gallery
            found = _find_gallery_yaml_by_name(coworker_spec)
            if found is None:
                raise click.ClickException(
                    f"No coworker named {coworker_spec!r} in the gallery, "
                    "and it is not a path to a .toml Spec. "
                    "Use --coworker list to browse, or pass a "
                    "`*-coworker.toml` from `apx-agent onboard`."
                )
            gallery_yaml_path = found
        config = _scaffold_from_gallery(
            gallery_yaml_path, project_name, catalog, schema,
        )
        config = _scaffold_runtime_config(config, runtime or existing_runtime)
        _materialize_agent(
            config, target, force=force, profile=profile, deploy=deploy,
        )
        return

    if scaffold_target == "apps":
        native = scaffold_runtime == "durable_agent_server"
        ci_provider = ci_provider or ("none" if native else "github")
        ci: CiProvider | None = None
        if ci_provider in ("github", "gitlab"):
            ci = cast(CiProvider, ci_provider)
        trace_warehouse_default = _scaffold_trace_warehouse_default(_scaffold_ws())
        _scaffold_apps(
            target, project_name, force, catalog, schema, table,
            template=scaffold_template, persona=persona, objective=objective,
            join_key=join_key, instructions=instructions, ci=ci,
            trace_warehouse_default=trace_warehouse_default,
            profile=profile, runtime=scaffold_runtime,
            declared_user_scopes=declared_scopes,
        )
    else:
        raise click.UsageError(_MODEL_SERVING_REMOVED.format(command="agents scaffold"))

    _echo_scaffold_next_steps(
        name, target, scaffold_target,
        catalog=catalog, schema=schema, profile=profile, deploy=deploy,
    )


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _probe_import(module_spec: str) -> None:
    """Import the ASGI module in-process to surface agent.py errors clearly.

    `module_spec` is "module:variable"; we import the module half so a broken
    `agent.py` produces a clean file+line message instead of a uvicorn
    subprocess traceback. The CWD must already be on sys.path (the caller
    ensures this for the real run via app_dir).

    Under --reload uvicorn re-imports in a child process, so module-level code
    runs in both the probe and the child; this is fine for the framework's
    lifespan/AgentServer pattern which defers connections out of import time.
    """
    import importlib
    import traceback

    mod_name = _parse_module_spec(module_spec)[0]
    cwd = str(Path.cwd())
    added = cwd not in sys.path
    if added:
        sys.path.insert(0, cwd)
    try:
        importlib.import_module(mod_name)
    except Exception as e:  # noqa: BLE001 — surface any import-time failure
        tb = traceback.format_exc(limit=5).splitlines()
        file_frame = next(
            (line for line in reversed(tb) if line.strip().startswith('File "')),
            None,
        )
        detail = f"{type(e).__name__}: {e}"
        if file_frame:
            detail = f"{file_frame.strip()}\n    {detail}"
        raise click.ClickException(
            _fix_msg(
                f"Failed to import your agent module `{mod_name}`.",
                detail,
                "Fix the error in your agent code shown above, then re-run "
                "`uv run apx-agent agents run`.",
            )
        ) from e
    finally:
        if added:
            sys.path.remove(cwd)


@agents.command("refresh-schema")
@click.option("--profile", default=None,
              help="Databricks CLI profile to introspect with. "
                   "Falls back to $DATABRICKS_CONFIG_PROFILE.")
@click.option("--prune-missing-tables", is_flag=True, default=False,
              help="DESTRUCTIVE: delete OKF table concepts that the live schema "
                   "no longer lists (drops local-only / hand-authored tables). "
                   "Off by default — a refresh preserves them.")
def refresh_schema(profile: str | None, prune_missing_tables: bool) -> None:
    """Re-introspect this project's catalog.schema and rewrite .apx/schema.json.

    Run inside a scaffolded project. Reads the existing manifest to learn which
    catalog/schema to refresh, re-introspects via the Tables API, and updates the
    manifest so table grounding and function signatures reflect the live schema.

    Non-destructive by default: each table's enriched body (Overview/Joins/etc.)
    is preserved and local-only tables not in the live schema are kept. Pass
    ``--prune-missing-tables`` to delete those dropped-table concepts.
    """
    from ._schema import load_baked_schema, APX_DIR, SCHEMA_MANIFEST_NAME
    from ._okf import dump_schema_cache

    existing = load_baked_schema(Path.cwd())
    if not existing or not existing.get("catalog") or not existing.get("schema"):
        raise click.ClickException(
            "No .apx/schema.json found. This command only applies to a full "
            "project scaffold, not the default YAML-spec scaffold.\n"
            "\n"
            "  To create one:  apx-agent agents scaffold <name> --target apps "
            "--catalog CAT --schema SCHEMA\n"
            "  Then cd into it and run:  apx-agent agents refresh-schema"
        )
    catalog, schema = existing["catalog"], existing["schema"]
    manifest = _schema_manifest_for_scaffold(catalog, schema, profile=profile)
    if manifest is None:
        raise click.ClickException(
            f"could not read tables for {catalog}.{schema} — check your profile "
            f"and Unity Catalog grants."
        )
    if isinstance(existing.get("functions"), dict) and not isinstance(
        manifest.get("functions"), dict
    ):
        raise click.ClickException(
            "could not refresh function signatures; existing .apx/schema.json "
            "was preserved"
        )
    existing_functions = existing.get("functions")
    refreshed_functions = manifest.get("functions")
    if isinstance(existing_functions, dict) and isinstance(refreshed_functions, dict):
        primary_prefix = f"{catalog}.{schema}."
        for name, signature in existing_functions.items():
            if not name.startswith(primary_prefix):
                refreshed_functions.setdefault(name, signature)
    apx = Path.cwd() / APX_DIR
    okf_root = apx / "okf"
    if okf_root.is_dir():
        from datetime import datetime, timezone
        from ._okf import refresh_okf_schema, okf_manifest
        refresh_okf_schema(
            okf_root, manifest,
            timestamp=datetime.now(timezone.utc).isoformat(),
            prune=prune_missing_tables,
        )
        regen = okf_manifest(okf_root)
        if regen is not None:
            if isinstance(manifest.get("functions"), dict):
                regen["functions"] = manifest["functions"]
            (apx / SCHEMA_MANIFEST_NAME).write_text(dump_schema_cache(regen))
        n = len(regen["tables"]) if regen else 0
        click.echo(f"refreshed {okf_root} (+ schema.json cache) — {n} table{'s' if n != 1 else ''} from {catalog}.{schema}")
        return
    out = Path.cwd() / APX_DIR / SCHEMA_MANIFEST_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(dump_schema_cache(manifest))
    n = len(manifest["tables"])
    click.echo(f"refreshed {out} — {n} table{'s' if n != 1 else ''} from {catalog}.{schema}")


@agents.command("migrate-to-okf")
@click.option("--force", is_flag=True, help="Overwrite an existing .apx/okf bundle.")
def migrate_to_okf(force: bool) -> None:
    """Convert this project's .apx/schema.json into an .apx/okf/ bundle.

    Reads the existing manifest, emits an OKF v0.1 bundle (the new source of
    truth), then regenerates .apx/schema.json as the derived cache. Idempotent;
    refuses to clobber an existing bundle without --force.
    """
    from datetime import datetime, timezone
    from ._okf import write_okf_bundle, okf_manifest, dump_schema_cache

    apx = Path.cwd() / APX_DIR
    manifest_path = apx / "schema.json"
    okf_root = apx / "okf"
    if not manifest_path.is_file():
        raise click.ClickException(
            "No .apx/schema.json found. This command only applies to a full "
            "project scaffold (apx-agent agents scaffold <name> --target apps "
            "--catalog CAT --schema SCHEMA), not the default YAML-spec scaffold."
        )
    if okf_root.exists() and not force:
        raise click.ClickException(".apx/okf already exists. Use --force to overwrite.")
    manifest = json.loads(manifest_path.read_text())
    ts = datetime.now(timezone.utc).isoformat()
    write_okf_bundle(manifest, okf_root, timestamp=ts)
    regen = okf_manifest(okf_root)
    if regen is not None:
        manifest_path.write_text(dump_schema_cache(regen))
    click.echo(f"Wrote OKF bundle to {okf_root} (schema.json regenerated as derived cache).")


@agents.command("migrate-agent-toml")
@click.option("--module", default="agent:agent", show_default=True, help="Agent module spec.")
def migrate_agent_toml(module: str) -> None:
    """Write an authored agent.toml from [tool.apx.agent] (one time; never overwrites)."""
    from . import _apps_authorization
    from ._agent_toml import write_agent_toml
    from ._inspection import _load_agent_config

    cwd = Path.cwd()
    if not (cwd / "pyproject.toml").is_file():
        raise click.ClickException("No pyproject.toml here.")
    try:
        config = _effective_config(cwd, module)  # the agent's own settings, merged with the TOML
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if config is None:
        raise click.ClickException("No agent settings to write: define `agent` in agent.py.")
    # The same loader and plan inputs as `agents deploy`.
    agent = _load_finalized_agent(module)
    try:
        plan = _apps_authorization.compile_authorization_plan(
            agent, model=config.model, agent_identity=config.identity)
        path = write_agent_toml(cwd, config, plan, agent)
    except (FileExistsError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"wrote {path}")


_MIGRATE_LANGGRAPH_PROMPT = (
    "Use the skill at apx-migrate/SKILL.md to wrap this project's existing LangGraph graph in an apx "
    "GraphAgent. Keep the graph unchanged, route every tool through GraphAgent(tools=...), and finish when "
    "`apx-agent agents migrate-langgraph . --check` exits 0. Report the decisions the skill lists."
)


@agents.command("migrate-langgraph")
@click.argument("directory", default=".", type=click.Path(file_okay=False, path_type=Path))
@click.option("--check", is_flag=True,
              help="Verify the migration: load and compile the GraphAgent, write the entrypoint, run both doctors.")
def migrate_langgraph(directory: Path, check: bool) -> None:
    """Move an existing LangGraph app onto an apx GraphAgent (#1037).

    Without --check, writes apx-migrate/SKILL.md for a coding agent and prints the prompt; the graph
    itself is never rewritten by apx. With --check, verifies the result and exits 1 on any failure.
    """
    root = directory.resolve()
    if not (root / "pyproject.toml").is_file():
        raise click.ClickException(f"No pyproject.toml in {root}: run this in the existing LangGraph project.")
    if check:
        sys.exit(_check_langgraph_migration(root))
    skill = root / "apx-migrate" / "SKILL.md"
    if skill.is_symlink():
        raise click.ClickException(f"Refusing to write a symlinked {skill}")
    if skill.exists():
        click.echo(f"kept existing {skill}")
    else:
        from importlib.resources import files

        skill.parent.mkdir(exist_ok=True)
        skill.write_text((files("apx_agent") / "_skills" / "migrate-langgraph" / "SKILL.md").read_text())
        click.echo(f"wrote {skill}")
    click.echo("\nPaste this prompt into your coding agent:\n")
    click.echo(_MIGRATE_LANGGRAPH_PROMPT)


def _check_langgraph_migration(root: Path) -> int:
    """Load and compile the project's GraphAgent, write its entrypoint, then run both doctors; 0 if all pass."""
    import inspect

    from ._agents import GraphAgent
    from ._compile import compile_to_langgraph
    from ._doctor import Status
    from ._doctor_durable import check_durable_readiness
    from ._inspection import _load_agent_config
    from ._project_gen import _load_project_agent, write_agentbricks_project
    from ._settings import resolve_settings

    def row(status: str, name: str, detail: str) -> None:
        click.echo(f"{status:<5}{name}: {detail}")

    agent = _load_project_agent(root)
    if not isinstance(agent, GraphAgent):
        raise click.ClickException(
            f"agent.py defines a {type(agent).__name__}; a LangGraph migration targets a GraphAgent "
            "(see apx-migrate/SKILL.md)")
    row("ok", "agent", f"GraphAgent {agent._name}")
    try:
        # build() runs here: the offline request below never runs a typed agent, so this is where an
        # ungoverned tool or a non-graph return is caught.
        compile_to_langgraph(agent, ws=None, model="apx-migrate-check")
    except (TypeError, ValueError) as exc:
        raise click.ClickException(f"compile: {exc}") from exc
    row("ok", "compile", "build() returned a compiled graph and every bound tool is governed")
    try:
        write_agentbricks_project(root)
    except ValueError as exc:
        raise click.ClickException(f"project files: {exc}") from exc
    row("ok", "project files", "server.py, app.yaml, agent.toml, .agentbricks/project.toml (existing files kept)")
    config = resolve_settings(agent, _load_agent_config(pyproject_path=root / "pyproject.toml"))
    if "model" in inspect.signature(agent._build).parameters and "model" not in config.model_fields_set:
        # #1174: build() would silently swap the graph's own model for apx's default endpoint.
        row("warn", "model", f"build() receives apx's default model {config.model}; set GraphAgent(model=...) "
                             "or [tool.apx.deploy] model to the endpoint the graph used")

    failed = False
    for check in check_durable_readiness(root):
        row(check.status.value, check.name, check.detail)
        failed = failed or check.status is Status.FAIL

    cli = Path(sys.executable).parent / "agentbricks"
    if not cli.exists():
        row("fail", "agentbricks doctor", "the agentbricks CLI is not installed; install apx-agent[agentbricks]")
        return 1
    proc = subprocess.run([str(cli), "--output", "json", "doctor", str(root)], capture_output=True, text=True,
                          env={**os.environ, "AGENTBRICKS_DISABLE_AGENT_HINT": "1"}, check=False)
    try:
        checks = json.loads(proc.stdout)["checks"]
    except (ValueError, KeyError) as exc:
        raise click.ClickException(f"agentbricks doctor gave no report: {proc.stderr[-500:]}") from exc
    bad = [c for c in checks if c["status"] != "pass"]
    for c in bad:
        row("fail", f"agentbricks doctor {c['id']}", c["detail"])
    row("fail" if bad else "ok", "agentbricks doctor", f"{len(checks) - len(bad)}/{len(checks)} checks pass")
    return 1 if failed or bad else 0


@agents.command("ontology-jumpstart")
@click.argument("model_json", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--catalog", required=True, help="APX catalog envelope for generated grounding.")
@click.option("--schema", required=True, help="APX schema envelope for generated grounding.")
@click.option(
    "--output",
    "apx_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path(".apx"),
    show_default=True,
    help="Directory that will receive okf/ and schema.json.",
)
@click.option("--force", is_flag=True, help="Overwrite an existing output okf/ bundle.")
def ontology_jumpstart(
    model_json: Path,
    catalog: str,
    schema: str,
    apx_dir: Path,
    force: bool,
) -> None:
    """Create APX OKF grounding from a Databricks industry model.json.

    Use with model files from
    databricks-industry-solutions/lakehouse-industry-data-models. The command is
    local-only: it writes ``.apx/okf`` plus the derived ``.apx/schema.json`` cache
    and does not call a Databricks workspace.
    """
    from ._industry_models import write_industry_model_apx

    okf_root = apx_dir / "okf"
    if okf_root.exists() and not force:
        raise click.ClickException(f"{okf_root} already exists. Use --force to overwrite.")
    if okf_root.exists():
        if okf_root.is_symlink():
            raise click.ClickException(f"{okf_root} is a symlink; refusing to overwrite.")
        if okf_root.is_dir():
            shutil.rmtree(okf_root)
        else:
            okf_root.unlink()
    manifest = write_industry_model_apx(
        model_json,
        apx_dir,
        catalog=catalog,
        schema=schema,
    )
    n = len(manifest["tables"])
    click.echo(
        f"Wrote ontology jumpstart to {okf_root} (+ schema.json cache) "
        f"from {model_json} - {n} table{'s' if n != 1 else ''}."
    )


class _OkfProject(NamedTuple):
    catalog: str
    schema: str
    okf_root: Path


def _require_okf_project() -> _OkfProject:
    """Resolve ``.apx`` grounding + OKF root for comment pull/push commands."""
    from ._schema import load_baked_schema, APX_DIR

    existing = load_baked_schema(Path.cwd())
    if not existing or not existing.get("catalog") or not existing.get("schema"):
        raise click.ClickException(
            "No .apx grounding found. This command only applies to a full "
            "project scaffold (apx-agent agents scaffold <name> --target apps "
            "--catalog CAT --schema SCHEMA), not the default YAML-spec scaffold."
        )
    okf_root = Path.cwd() / APX_DIR / "okf"
    if not okf_root.is_dir():
        raise click.ClickException(
            "No .apx/okf bundle found. Run `apx-agent agents migrate-to-okf` first."
        )
    return _OkfProject(
        catalog=existing["catalog"],
        schema=existing["schema"],
        okf_root=okf_root,
    )


def _read_live_uc_comments(ws: "Any", catalog: str, schema: str) -> dict:
    """Tables-API snapshot ``{table: {_table: …, col: …}}`` for comment sync."""
    comments: dict = {}
    try:
        for t in ws.tables.list(catalog_name=catalog, schema_name=schema):
            name = getattr(t, "name", None)
            if not name:
                continue
            cmap: dict = {"_table": getattr(t, "comment", None) or ""}
            for c in (getattr(t, "columns", None) or []):
                if getattr(c, "name", None):
                    cmap[c.name] = getattr(c, "comment", None) or ""
            comments[name] = cmap
    except Exception as e:
        raise click.ClickException(f"Could not read comments for {catalog}.{schema}: {e}")
    return comments


@agents.command("pull-comments")
@click.option("--profile", default=None,
              help="Databricks CLI profile to read UC comments with. "
                   "Falls back to $DATABRICKS_CONFIG_PROFILE.")
@click.option("--overwrite", is_flag=True,
              help="Replace already-curated OKF descriptions with UC comments "
                   "(default: only fill empty cells).")
def pull_comments(profile: str | None, overwrite: bool) -> None:
    """Enrich this project's OKF bundle from Unity Catalog COMMENTs (read-only).

    Reads table/column comments from UC via the Tables API and fills empty
    # Schema Description cells + a # Overview per table. Non-destructive: curated
    descriptions are kept unless --overwrite. Does NOT write to Unity Catalog.
    """
    from ._okf import apply_uc_comments

    project = _require_okf_project()
    catalog, schema, okf_root = project.catalog, project.schema, project.okf_root
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        raise click.ClickException(
            f"Could not connect to a workspace to read comments for {catalog}.{schema}."
        )
    comments = _read_live_uc_comments(ws, catalog, schema)
    n = apply_uc_comments(okf_root, comments, overwrite=overwrite)
    click.echo(
        f"pull-comments: enriched {n} table{'s' if n != 1 else ''} in {okf_root} "
        f"from {catalog}.{schema} (read-only)."
    )


@agents.command("push-comments")
@click.option("--profile", default=None,
              help="Databricks CLI profile for reading/writing UC comments. "
                   "Falls back to $DATABRICKS_CONFIG_PROFILE.")
@click.option("--warehouse-id", default=None,
              help="SQL warehouse for COMMENT writes. Auto-detected when omitted.")
@click.option("--diff", "diff_only", is_flag=True,
              help="Print the planned COMMENT writes and exit without applying.")
@click.option("--yes", is_flag=True,
              help="Apply the planned writes without an interactive confirmation.")
def push_comments(
    profile: str | None,
    warehouse_id: str | None,
    diff_only: bool,
    yes: bool,
) -> None:
    """Push curated OKF descriptions to Unity Catalog COMMENTs (writes).

    Diffs this project's OKF bundle against live UC comments, prints the plan,
    then asks for confirmation before applying (unless ``--yes``). ``--diff``
    prints the plan and exits. Empty OKF cells are never pushed, so a sync
    never blanks an existing UC comment. Writes run as the CLI identity via
    the SQL warehouse (requires UC MODIFY).
    """
    from ._okf import (
        diff_okf_uc_comments,
        format_comment_diff,
        okf_comments_for_uc,
    )
    from ._sql import run_sql
    from ._sql_escape import sql_escape

    project = _require_okf_project()
    catalog, schema, okf_root = project.catalog, project.schema, project.okf_root
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        raise click.ClickException(
            f"Could not connect to a workspace to read comments for {catalog}.{schema}."
        )
    desired = okf_comments_for_uc(okf_root)
    live = _read_live_uc_comments(ws, catalog, schema)
    changes = diff_okf_uc_comments(desired, live)
    click.echo(format_comment_diff(changes))
    if not changes:
        click.echo(f"push-comments: {catalog}.{schema} already matches OKF.")
        return
    if diff_only:
        click.echo("push-comments: --diff only; no writes.")
        return
    if not yes and not click.confirm(
        f"Apply {len(changes)} COMMENT write(s) to {catalog}.{schema}?",
        default=False,
    ):
        click.echo("push-comments: aborted; no writes.")
        return

    _ident = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    for c in changes:
        if not _ident.match(c.table):
            raise click.ClickException(f"invalid table identifier: {c.table!r}")
        if c.column is not None and not _ident.match(c.column):
            raise click.ClickException(f"invalid column identifier: {c.column!r}")

    applied = 0
    failed = 0
    for c in changes:
        fqn = f"`{catalog}`.`{schema}`.`{c.table}`"
        lit = sql_escape(c.new)
        if c.column is None:
            stmt = f"COMMENT ON TABLE {fqn} IS '{lit}'"
        else:
            stmt = f"ALTER TABLE {fqn} ALTER COLUMN `{c.column}` COMMENT '{lit}'"
        try:
            run_sql(ws, stmt, warehouse_id=warehouse_id)
            applied += 1
        except Exception as e:
            failed += 1
            click.echo(f"  failed {c.table}"
                       + (f".{c.column}" if c.column else "")
                       + f": {e}", err=True)
    click.echo(
        f"push-comments: applied {applied}/{len(changes)} to {catalog}.{schema}"
        + (f" ({failed} failed)" if failed else "")
        + "."
    )
    if failed:
        raise click.ClickException(
            f"push-comments: {failed} COMMENT write(s) failed."
        )


def _run_checked(argv: list[str], *, cwd: Path) -> str:
    """Run *argv* in *cwd*; raise ClickException on non-zero exit."""
    proc = subprocess.run(
        argv, cwd=str(cwd), capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise click.ClickException(f"{' '.join(argv)} failed: {detail}")
    return (proc.stdout or "").strip()


def _git_repo_root(cwd: Path) -> Path:
    """Return the git toplevel that contains *cwd*."""
    return Path(_run_checked(["git", "rev-parse", "--show-toplevel"], cwd=cwd))


def _write_push_drift_report(
    okf_root: Path,
    *,
    catalog: str,
    schema: str,
    plan: str,
) -> Path:
    """Write a reviewable OKF→UC drift report under the OKF bundle."""
    path = okf_root / "DRIFT.md"
    path.write_text(
        f"# OKF → UC comment drift\n\n"
        f"Source of truth: local OKF (`.apx/okf`).\n"
        f"Target: `{catalog}.{schema}`.\n\n"
        f"Generated by `apx-agent agents drift-pr --direction push`.\n\n"
        f"## Plan\n\n```\n{plan}\n```\n\n"
        f"## Apply\n\n"
        f"After review, from the project root (does **not** run from this PR "
        f"alone — UC writes need a live warehouse):\n\n"
        f"```bash\n"
        f"uv run apx-agent agents push-comments --yes\n"
        f"```\n"
    )
    return path


def _commit_paths_and_open_pr(
    *,
    repo: Path,
    branch: str,
    title: str,
    body: str,
    paths: list[Path],
    dry_run: bool,
) -> str | None:
    """Commit *paths* on a new branch and open a GitHub PR via ``gh``.

    Returns the PR URL, or ``None`` on ``dry_run``. Paths must exist under
    *repo*. Only those paths are staged — unrelated dirty files are ignored.
    """
    rels: list[str] = []
    for p in paths:
        resolved = p.resolve()
        try:
            rels.append(str(resolved.relative_to(repo.resolve())))
        except ValueError as e:
            raise click.ClickException(
                f"path {p} is outside the git repo at {repo}"
            ) from e
    if dry_run:
        click.echo(f"drift-pr: dry-run — would branch {branch!r}")
        click.echo(f"drift-pr: dry-run — would commit: {', '.join(rels)}")
        click.echo(f"drift-pr: dry-run — would open PR: {title}")
        click.echo(body)
        return None

    _run_checked(["git", "checkout", "-b", branch], cwd=repo)
    _run_checked(["git", "add", "--", *rels], cwd=repo)
    staged = _run_checked(
        ["git", "diff", "--cached", "--name-only", "--", *rels], cwd=repo,
    )
    if not staged.strip():
        raise click.ClickException(
            "drift-pr: nothing staged after preparing changes — aborting."
        )
    _run_checked(["git", "commit", "-m", title], cwd=repo)
    _run_checked(["git", "push", "-u", "origin", "HEAD"], cwd=repo)
    url = _run_checked(
        ["gh", "pr", "create", "--title", title, "--body", body],
        cwd=repo,
    )
    return url


@agents.command("drift-pr")
@click.option(
    "--direction",
    type=click.Choice(["push", "pull"]),
    required=True,
    help=(
        "'push': OKF is source of truth — commit a DRIFT.md plan and open a PR "
        "proposing `push-comments --yes`. "
        "'pull': UC is source of truth — apply `pull-comments` into OKF files "
        "and open a PR with those edits."
    ),
)
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile. Falls back to $DATABRICKS_CONFIG_PROFILE.",
)
@click.option(
    "--overwrite", is_flag=True, default=False,
    help="With --direction pull: replace curated OKF text with UC comments "
         "(same semantics as `pull-comments --overwrite`).",
)
@click.option(
    "--dry-run", is_flag=True, default=False,
    help="Compute drift and print the PR plan without git/gh side effects. "
         "For pull, temporarily applies then restores OKF table files.",
)
def drift_pr(
    direction: str,
    profile: str | None,
    overwrite: bool,
    dry_run: bool,
) -> None:
    """Open a PR when OKF comments drift from live Unity Catalog.

    Scheduled form of the pull/push comment loop: detect drift, commit a
    reviewable change set, and open a GitHub PR. Never writes COMMENT ON to UC
    from this command — ``--direction push`` only proposes ``push-comments``.

    Requires ``git`` + ``gh`` on PATH (unless ``--dry-run``), and a workspace
    connection that can list table comments.
    """
    from datetime import datetime, timezone

    from ._okf import (
        apply_uc_comments,
        diff_okf_uc_comments,
        format_comment_diff,
        okf_comments_for_uc,
    )

    project = _require_okf_project()
    catalog, schema, okf_root = project.catalog, project.schema, project.okf_root
    ws = _make_ws_for_scaffold(profile)
    if ws is None:
        raise click.ClickException(
            f"Could not connect to a workspace to read comments for {catalog}.{schema}."
        )
    live = _read_live_uc_comments(ws, catalog, schema)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    repo = _git_repo_root(Path.cwd())

    if direction == "push":
        desired = okf_comments_for_uc(okf_root)
        changes = diff_okf_uc_comments(desired, live)
        plan = format_comment_diff(changes)
        click.echo(plan)
        if not changes:
            click.echo(f"drift-pr: {catalog}.{schema} already matches OKF — no PR.")
            return
        report = _write_push_drift_report(
            okf_root, catalog=catalog, schema=schema, plan=plan,
        )
        branch = f"okf-drift/push-{stamp}"
        title = f"okf: propose push-comments for {catalog}.{schema} ({len(changes)} change(s))"
        body = (
            f"## Summary\n"
            f"- Detected {len(changes)} OKF→UC comment drift(s) in "
            f"`{catalog}.{schema}`.\n"
            f"- Added `.apx/okf/DRIFT.md` with the plan.\n"
            f"- After merge/review, apply with "
            f"`uv run apx-agent agents push-comments --yes` "
            f"(this PR does not write to UC).\n"
        )
        try:
            url = _commit_paths_and_open_pr(
                repo=repo,
                branch=branch,
                title=title,
                body=body,
                paths=[report],
                dry_run=dry_run,
            )
        finally:
            if dry_run and report.is_file():
                report.unlink()
        if url:
            click.echo(f"drift-pr: opened {url}")
        return

    # direction == "pull"
    tables_dir = okf_root / "tables"
    snapshots: dict[Path, str] = {}
    if tables_dir.is_dir():
        for p in tables_dir.glob("*.md"):
            snapshots[p] = p.read_text()
    n = apply_uc_comments(okf_root, live, overwrite=overwrite)
    changed_paths = [
        p for p, before in snapshots.items()
        if p.is_file() and p.read_text() != before
    ]
    # New files shouldn't appear from apply_uc_comments (only existing tables).
    if dry_run:
        for p, before in snapshots.items():
            p.write_text(before)
        if n == 0 or not changed_paths:
            click.echo(
                f"drift-pr: dry-run — no OKF enrichment from {catalog}.{schema}."
            )
            return
        click.echo(
            f"drift-pr: dry-run — would update {len(changed_paths)} OKF table "
            f"file(s) from {catalog}.{schema} and open a PR."
        )
        for p in changed_paths:
            click.echo(f"  {p.relative_to(Path.cwd())}")
        return
    if n == 0 or not changed_paths:
        click.echo(
            f"drift-pr: OKF already reflects UC comments for {catalog}.{schema} "
            f"— no PR."
        )
        return
    branch = f"okf-drift/pull-{stamp}"
    title = (
        f"okf: pull UC comments into OKF for {catalog}.{schema} "
        f"({len(changed_paths)} table(s))"
    )
    body = (
        f"## Summary\n"
        f"- Pulled live Unity Catalog comments for `{catalog}.{schema}` into "
        f"`.apx/okf` ({len(changed_paths)} table file(s)).\n"
        f"- overwrite={'yes' if overwrite else 'no (empty cells only)'}.\n"
        f"- Review the OKF diffs; merge to adopt UC as the local source of truth.\n"
    )
    url = _commit_paths_and_open_pr(
        repo=repo,
        branch=branch,
        title=title,
        body=body,
        paths=changed_paths,
        dry_run=False,
    )
    if url:
        click.echo(f"drift-pr: opened {url}")


_ENRICH_PROMPT = """\
You enrich an OKF (Open Knowledge Framework) bundle for a Databricks agent.

Catalog.schema: {catalog}.{schema}
User intent: {description}

Tables and columns (from the local schema bake):
{tables_block}

Return ONLY a JSON object (no markdown fences) of the form:
{{
  "tables": {{
    "<table_name>": {{
      "overview": "<1-3 sentence table purpose, optional>",
      "joins": "<how this table joins to others; keys and cardinality>",
      "examples": "<markdown under # Examples: prefer ### <question> then a ```sql fence>"
    }}
  }}
}}

Rules:
- Only include tables from the list above.
- Prefer joins + examples; overview only when it adds real semantic value.
- SQL examples must reference {catalog}.{schema}.<table> or unqualified table names
  that exist above — never invent tables/columns.
- Empty string values are omitted by the writer; prefer omitting unused keys.
- Output JSON only.
"""


def _parse_enrich_payload(text: str) -> dict[str, dict[str, str]]:
    """Parse LLM enrich JSON into ``{table: {overview?, joins?, examples?}}``."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise click.ClickException(
            f"enrich: LLM returned non-JSON: {e}\n\nRaw:\n{text}"
        ) from e
    tables = data.get("tables") if isinstance(data, dict) else None
    if not isinstance(tables, dict) or not tables:
        raise click.ClickException(
            "enrich: JSON must contain a non-empty \"tables\" object.\n\n"
            f"Raw:\n{text}"
        )
    out: dict[str, dict[str, str]] = {}
    for name, secs in tables.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(secs, dict):
            continue
        entry: dict[str, str] = {}
        for key in ("overview", "joins", "examples"):
            val = secs.get(key)
            if isinstance(val, str) and val.strip():
                entry[key] = val.strip()
        if entry:
            out[name.strip()] = entry
    if not out:
        raise click.ClickException(
            "enrich: no usable overview/joins/examples in LLM JSON.\n\n"
            f"Raw:\n{text}"
        )
    return out


@agents.command("enrich")
@click.argument("description", required=False, default=None)
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile for the LLM call. "
         "Falls back to $DATABRICKS_CONFIG_PROFILE.",
)
@click.option(
    "--overwrite", is_flag=True, default=False,
    help="Replace existing # Overview / # Joins / # Examples (default: "
         "only fill empty sections).",
)
@click.option(
    "--dry-run", is_flag=True, default=False,
    help="Author and print the enrichment plan without writing OKF files.",
)
@click.option(
    "--yes", is_flag=True, default=False,
    help="Write the authored enrichment without interactive confirmation.",
)
def enrich_okf(
    description: str | None,
    profile: str | None,
    overwrite: bool,
    dry_run: bool,
    yes: bool,
) -> None:
    """NL-enrich this project's OKF with Joins / Examples (and Overview).

    Authors semantic grounding into ``.apx/okf/tables/*.md`` from a plain-English
    description plus the baked schema. Does not write Unity Catalog comments —
    follow with ``push-comments --diff`` or ``drift-pr --direction push`` when
    you want UC to catch up.
    """
    from databricks.sdk import WorkspaceClient

    from ._okf import (
        apply_table_enrichment,
        golden_query_validation_errors,
        okf_manifest,
    )
    from ._schema import load_baked_schema

    if not description:
        description = cast(
            str,
            click.prompt(
                "Describe the joins / questions this agent should know about"
            ),
        )

    project = _require_okf_project()
    catalog, schema, okf_root = project.catalog, project.schema, project.okf_root
    manifest = load_baked_schema(Path.cwd()) or okf_manifest(okf_root)
    if not manifest or not manifest.get("tables"):
        raise click.ClickException(
            "No tables in .apx/schema.json / OKF manifest — nothing to enrich."
        )
    tables = manifest["tables"]
    lines: list[str] = []
    for tname in sorted(tables):
        cols = tables[tname]
        if isinstance(cols, list):
            col_s = ", ".join(str(c) for c in cols)
        else:
            col_s = str(cols)
        lines.append(f"- {tname}: {col_s}")
    tables_block = "\n".join(lines)
    prompt = _ENRICH_PROMPT.format(
        catalog=catalog,
        schema=schema,
        description=description.strip(),
        tables_block=tables_block,
    )

    try:
        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    except Exception as exc:
        raise click.ClickException(
            f"Could not connect to the workspace: {exc}\n"
            "Ensure you have a valid Databricks profile with access to "
            "databricks-claude-sonnet-4-6."
        ) from exc

    click.echo("enrich: authoring Joins/Examples via LLM...")
    raw = _query_generate_llm(ws, prompt, max_tokens=3000)
    payload = _parse_enrich_payload(raw)
    unknown = sorted(set(payload) - set(tables))
    if unknown:
        raise click.ClickException(
            "enrich: LLM returned unknown table name(s): "
            f"{', '.join(unknown)}. Refusing to write any OKF files."
        )
    sql_errors = golden_query_validation_errors(payload, manifest)
    if sql_errors:
        detail = "\n".join(f"  • {error}" for error in sql_errors)
        raise click.ClickException(
            "enrich: golden-query validation failed; refusing to write any "
            f"OKF files:\n{detail}"
        )

    click.echo(f"enrich: plan for {len(payload)} table(s):")
    for tname, secs in sorted(payload.items()):
        keys = ", ".join(sorted(secs))
        click.echo(f"  {tname}: {keys}")
    if dry_run:
        click.echo(json.dumps({"tables": payload}, indent=2))
        click.echo("enrich: --dry-run; no OKF writes.")
        return
    if not yes and not click.confirm(
        f"Write this enrichment into {len(payload)} OKF table file(s)?",
        default=False,
    ):
        click.echo("enrich: aborted; no OKF writes.")
        return

    n = apply_table_enrichment(okf_root, payload, overwrite=overwrite)
    click.echo(
        f"enrich: wrote sections into {n} table file(s) under {okf_root}."
    )
    click.echo(
        "Next: uv run apx-agent agents push-comments --diff   # review UC plan"
    )
    click.echo(
        "      uv run apx-agent agents drift-pr --direction push --dry-run"
    )


def _port_is_free(port: int, host: str) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _identify_port_occupant(port: int, host: str) -> dict:
    """Return info about the process on *port*.

    Keys: ``pid`` (int|None), ``name`` (str), ``is_apx`` (bool).
    Tries ``lsof`` + ``ps`` to get the PID/command, then a quick HTTP hit
    to ``/info`` or ``/health`` to read the agent name when it's an apx server.
    """
    import subprocess, urllib.request, json

    pid: int | None = None
    cmd = ""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"], capture_output=True, text=True, timeout=3
        )
        pids = [p.strip() for p in result.stdout.strip().splitlines() if p.strip()]
        if pids:
            pid = int(pids[0])
            ps = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True, text=True, timeout=2,
            )
            cmd = ps.stdout.strip()
    except Exception:
        pass

    # The native dev run's listener is `databricks apps run-local …` under a
    # `python -m databricks_agentbricks.cli dev` parent (#1371).
    is_apx = any(kw in cmd for kw in (
        "apx-agent", "apx_agent", "uvicorn", "start_server",
        "apps run-local", "databricks_agentbricks", "agentbricks",
    ))

    # Try reading the agent name from a live /info endpoint.
    agent_name: str | None = None
    for path in ("/info", "/health"):
        try:
            with urllib.request.urlopen(
                f"http://{host}:{port}{path}", timeout=1
            ) as resp:
                data = json.loads(resp.read())
                agent_name = (
                    data.get("name")
                    or data.get("agent_name")
                    or data.get("agent", {}).get("name")
                )
                if agent_name:
                    is_apx = True
                    break
        except Exception:
            pass

    if not agent_name and pid:
        # Try the working directory of the process (most reliable: it's the
        # project folder, so basename == agent name even when /info is down).
        try:
            cwd_result = subprocess.run(
                ["lsof", "-p", str(pid), "-d", "cwd", "-Fn"],
                capture_output=True, text=True, timeout=2,
            )
            for line in cwd_result.stdout.splitlines():
                if line.startswith("n") and line != "n/":
                    cwd_name = Path(line[1:]).name
                    if cwd_name and cwd_name not in (".", "/"):
                        agent_name = cwd_name
                        is_apx = True
                        break
        except Exception:
            pass

    if not agent_name and cmd:
        # Last resort: pull --app-dir value from the uvicorn command line.
        parts = cmd.split()
        for i, part in enumerate(parts):
            if part == "--app-dir" and i + 1 < len(parts):
                agent_name = Path(parts[i + 1]).name
                break

    display_name = agent_name or "agent"
    return {"pid": pid, "name": display_name, "cmd": cmd, "is_apx": is_apx}


def _find_free_port(preferred: int, *, host: str = "127.0.0.1", max_tries: int = 10) -> int:
    """Return a port to listen on, handling conflicts interactively when in a TTY.

    - Port is free: return it immediately.
    - Port is busy + TTY detected as apx-agent: offer kill-and-reclaim or next port.
    - Port is busy + TTY non-apx: offer next port or kill anyway.
    - Port is busy + non-TTY: auto-advance silently.
    """
    import signal, time

    if _port_is_free(preferred, host):
        return preferred

    # Port is in use.
    if sys.stdin.isatty():
        occupant = _identify_port_occupant(preferred, host)
        name = occupant["name"]
        pid = occupant["pid"]

        if occupant["is_apx"] and pid:
            click.echo(f"\nPort {preferred} is running: {name} (PID {pid})")
        elif pid:
            click.echo(f"\nPort {preferred} is in use by: {name} (PID {pid})")
        else:
            click.echo(f"\nPort {preferred} is already in use.")

        next_port = next(
            (p for p in range(preferred + 1, preferred + max_tries) if _port_is_free(p, host)),
            preferred + 1,
        )
        options = [f"Use port {next_port} instead"]
        if pid:
            options.append(f"Kill {name} (PID {pid}) and use port {preferred}")
        click.echo()
        for i, opt in enumerate(options, 1):
            click.echo(f"  {i}. {opt}")
        choice = click.prompt("\nChoose", type=click.IntRange(1, len(options)), default=1)

        if choice == 1:
            if next_port != preferred + 1:
                click.echo(f"Using port {next_port}.", err=True)
            return next_port
        else:
            # Kill the occupant and reclaim the preferred port.
            try:
                os.kill(pid, signal.SIGTERM)
                click.echo(f"  Sent SIGTERM to {name} (PID {pid})…", err=True)
                for _ in range(20):
                    time.sleep(0.25)
                    if _port_is_free(preferred, host):
                        break
                else:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            click.echo(f"  Port {preferred} is free.", err=True)
            return preferred

    # Non-interactive: silently advance.
    for candidate in range(preferred + 1, preferred + max_tries):
        if _port_is_free(candidate, host):
            click.echo(
                f"Port {preferred} is already in use — using {candidate} instead.",
                err=True,
            )
            return candidate
    return preferred


def _find_runnable_agents(cwd: Path) -> list[tuple[str, Path]]:
    """Return (name, project_dir) for every runnable agent project under cwd.

    Searches the cwd itself, then up to two levels of subdirectories (so both
    ./my-agent/ and ./python/my-agent/ are found). A directory is "runnable"
    when it declares a native runtime with agent.py, contains the legacy Apps
    layout, or contains the model-serving layout (app.py without databricks.yml).
    """

    def _is_runnable(d: Path) -> bool:
        return (
            (_declares_durable(d) and (d / "agent.py").is_file())
            or (d / "agent_server" / "start_server.py").exists()
            or ((d / "app.py").exists() and not (d / "databricks.yml").exists())
        )

    _SKIP = {"__pycache__", ".venv", "node_modules", ".git"}

    results: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _scan(d: Path, depth: int) -> None:
        if d in seen:
            return
        seen.add(d)
        if _is_runnable(d):
            results.append((d.name, d))
            return  # don't recurse into a runnable project
        if depth > 0:
            try:
                children = sorted(d.iterdir())
            except PermissionError:
                return
            for child in children:
                if child.is_dir() and child.name not in _SKIP and not child.name.startswith("."):
                    _scan(child, depth - 1)

    _scan(cwd, depth=2)
    return results


@agents.command()
@click.argument("spec", default=None, required=False, metavar="SPEC")
@click.option(
    "--module",
    default=None,
    help='ASGI app module spec, "module:variable". Auto-detected from the '
         'declared native runtime or legacy project layout when omitted.',
)
@click.option("--port", default=8000, type=int, help="Port. Default: 8000.")
@click.option("--host", default="127.0.0.1", help="Host. Default: 127.0.0.1.")
@click.option("--reload", is_flag=True, help="Enable auto-reload for dev.")
def run(spec: str | None, module: str | None, port: int, host: str, reload: bool) -> None:
    """Run the agent locally: durable projects on `agentbricks dev`, others via uvicorn.

    SPEC can be a project directory, a .yaml spec name (stem or full path), or
    'list' to pick interactively from all available agents in this directory.
    Omit SPEC to auto-detect the project in the current directory.
    """
    try:
        import uvicorn
    except ImportError as e:
        raise click.ClickException(
            "uvicorn is required for `apx-agent agents run`. Install with: "
            "uv add 'uvicorn[standard]'"
        ) from e

    # --- resolve SPEC to a project directory ---
    from ._doctor import _is_apx_project

    cwd = Path.cwd()
    spec_is_yaml = bool(spec) and spec.endswith((".yaml", ".yml"))

    if spec == "list":
        agents = _find_runnable_agents(cwd)
        if not agents:
            raise click.ClickException(
                "No runnable agent projects found in this directory.\n"
                "Run 'apx-agent agents scaffold <name>' to create one."
            )
        click.echo("Available agents:")
        for i, (name, path) in enumerate(agents, 1):
            rel = path.relative_to(cwd) if path != cwd else Path(".")
            click.echo(f"  {i:2}. {name}  ({rel})")
        idx = click.prompt("Choose", type=click.IntRange(1, len(agents)), default=1)
        _, project_dir = agents[idx - 1]
        os.chdir(project_dir)
    elif spec_is_yaml:
        # Materialize beside the YAML so grounding survives process restarts.
        assert spec is not None  # spec_is_yaml implies spec is truthy
        project_dir = _resolve_project_directory(spec)
        os.chdir(project_dir)
        # Pin config resolution to the generated project. The apps runtime's
        # _load_agent_config() otherwise walks up from __main__ (uvicorn / the
        # apx-agent bin) and can find a nearer [tool.apx.agent] than this one.
        os.environ["APX_PYPROJECT"] = str(project_dir / "pyproject.toml")
    elif spec is not None:
        project_dir = _resolve_project_directory(spec)
        if project_dir != cwd:
            os.chdir(project_dir)

    if module is None:
        module = _run_module_for_layout(Path.cwd())
        from ._inspection import _load_agent_config

        runtime_config = _load_agent_config(pyproject_path=Path.cwd() / "pyproject.toml")
        if runtime_config is not None and runtime_config.target == "durable_agent_server":
            # ADR 0001: the durable runtime runs on `agentbricks dev`; /_apx mounts on that app.
            if reload or host != "127.0.0.1":
                raise click.ClickException("--reload and --host are not supported on the Agent Bricks dev runtime.")
            _preflight_databricks_auth()
            from ._agentbricks_deploy import run_agentbricks_dev

            # The dev tool fails with its own "already in use" message that names
            # `agentbricks dev --app-port`; check first so the error names the
            # command the user actually ran (#1371).
            if not _port_is_free(port, host):
                free = next(
                    (p for p in range(port + 1, port + 20) if _port_is_free(p, host)),
                    None,
                )
                hint = (
                    f"apx-agent agents run --port {free}"
                    if free is not None
                    else "apx-agent agents run --port <free-port>"
                )
                raise click.ClickException(
                    f"Port {port} is already in use (possibly a previous `agents run` — "
                    f"stop it with `apx-agent agents stop --port {port}`). Run: {hint}"
                )
            click.echo("serving on agentbricks dev (from the declared durable runtime)", err=True)
            raise SystemExit(run_agentbricks_dev(Path.cwd(), runtime_config, port=port))
        click.echo(f"serving {module} (from the project layout)", err=True)
        if module != "app:app":  # the Apps launcher reads APX_MODEL
            model = os.environ.get("APX_MODEL", runtime_config.model if runtime_config is not None else _APPS_DEFAULT_MODEL)
            click.echo(
                f"# apps runtime uses APX_MODEL={model} (export APX_MODEL to override)",
                err=True,
            )
    _preflight_databricks_auth()
    # Default ON for the dev loop: the Trace panel is useless without per-tool
    # and per-LLM spans, and the runtime's manual ``safe_span`` wraps only emit
    # the outer wrapper. ``setdefault`` so anyone who really wants the bare
    # boot can ``APX_AGENT_MLFLOW_AUTOLOG=0 apx-agent agents run``. Deploy paths are
    # unaffected — they never go through this code.
    #
    # Important: the ``apps`` scaffold's ASGI module bypasses ``_wiring.create_app``
    # (it uses ``mlflow.genai.agent_server.AgentServer`` directly), so the
    # autolog call that lives in that lifespan never runs in the dev loop.
    # We call it here, in-process, *before* uvicorn imports the user's
    # ``agent`` module — autolog has to be active before LangChain components
    # are instantiated for the instrumentation to attach.
    os.environ.setdefault("APX_AGENT_MLFLOW_AUTOLOG", "1")
    _experiment = _read_apx_agent_config().get("experiment")
    if _experiment:
        try:
            import mlflow as _mlflow
            _mlflow.set_experiment(_experiment)
            click.echo(f"# MLflow experiment: {_experiment}", err=True)
        except Exception as exc:  # pragma: no cover — defensive
            click.echo(f"# MLflow set_experiment skipped: {exc}", err=True)
    try:
        from ._mlflow_tracing import autolog_if_env
        autolog_if_env()
    except Exception as exc:  # pragma: no cover — defensive
        click.echo(f"# MLflow autolog setup skipped: {exc}", err=True)
    # app_dir puts the project dir on sys.path so the scaffold's app module
    # resolves. The `apx` console-script's sys.path does NOT include the CWD
    # (unlike `python`/`uvicorn` invoked directly), so without this uvicorn
    # reports `Could not import module "app"`. app_dir also propagates to the
    # --reload subprocess, which a bare sys.path.insert here would not.
    _probe_import(module)
    port = _find_free_port(port, host=host)
    uvicorn.run(module, host=host, port=port, reload=reload, app_dir=str(Path.cwd()))


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


def _scan_apx_ports(
    host: str = "127.0.0.1",
    start: int = 8000,
    count: int = 20,
) -> list[dict]:
    """Return occupant info for every port in [start, start+count) that is in use."""
    occupied = []
    for port in range(start, start + count):
        if not _port_is_free(port, host):
            info = _identify_port_occupant(port, host)
            info["port"] = port
            occupied.append(info)
    return occupied


def _kill_pid(pid: int, name: str) -> bool:
    """SIGTERM → wait up to 5 s → SIGKILL. Returns True when port eventually freed."""
    import signal, time

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    for _ in range(20):
        time.sleep(0.25)
        try:
            os.kill(pid, 0)  # still alive?
        except ProcessLookupError:
            return True
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------


def _query_render_item(item: dict[str, Any], step: int) -> int:
    """Render one ResponsesAgent output item and return the current step."""
    import json
    import textwrap

    item_type = item.get("type")
    if item_type == "function_call":
        step += 1
        arguments = item.get("arguments")
        arguments_text = arguments if isinstance(arguments, str) else "{}"
        try:
            args = json.loads(arguments_text)
            args_str = ", ".join(f"{k}={v!r}" for k, v in args.items()) if args else ""
        except (json.JSONDecodeError, AttributeError):
            args_str = arguments if isinstance(arguments, str) else ""
        click.echo(f"  🔧 [{step}] {item['name']}({args_str})")
    elif item_type == "function_call_output":
        output = item.get("output")
        output_text = output if isinstance(output, str) else ""
        try:
            result = json.loads(output_text)
            if isinstance(result, dict):
                summary = ", ".join(
                    f"{k}={v!r}" for k, v in list(result.items())[:4]
                )
            elif isinstance(result, list):
                summary = f"{len(result)} items"
            else:
                summary = str(result)[:120]
        except json.JSONDecodeError:
            summary = output_text[:120]
        click.echo(f"     → {summary}")
    elif item_type == "message":
        for part in item.get("content", []):
            if part.get("type") != "output_text":
                continue
            part_text = part.get("text")
            if not isinstance(part_text, str):
                continue
            text = part_text.strip()
            if len(text) <= 120:
                click.echo(text)
                continue
            click.echo("")
            for line in text.splitlines():
                click.echo(
                    textwrap.fill(line, width=88, subsequent_indent="  ")
                    if line.strip()
                    else ""
                )
            click.echo("")
    return step


def _query_sse_events(response: Any) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from a byte-iterable SSE response."""
    import json

    data_lines: list[str] = []
    for raw_line in response:
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        line = line.rstrip("\r\n")
        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                data_lines.clear()
                if payload != "[DONE]":
                    event = json.loads(payload)
                    if isinstance(event, dict):
                        yield event
            continue
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if separator and field == "data":
            data_lines.append(value[1:] if value.startswith(" ") else value)

    if data_lines:
        payload = "\n".join(data_lines)
        if payload != "[DONE]":
            event = json.loads(payload)
            if isinstance(event, dict):
                yield event


def _query_render_stream(response: Any, *, raw: bool) -> None:
    """Render APX ResponsesAgent SSE events without repeating streamed text."""
    import json

    step = 0
    streamed_item_ids: set[str] = set()
    delta_line_open = False

    for event in _query_sse_events(response):
        if raw:
            click.echo(json.dumps(event))
            continue

        event_type = event.get("type")
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str) or not delta:
                continue
            item_id = event.get("item_id")
            if isinstance(item_id, str):
                streamed_item_ids.add(item_id)
            click.echo(delta, nl=False)
            delta_line_open = True
            continue

        if event_type == "response.output_item.done":
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            streamed_message = item.get("type") == "message" and (
                isinstance(item_id, str) and item_id in streamed_item_ids
            )
            if streamed_message:
                continue
            if delta_line_open:
                click.echo("")
                delta_line_open = False
            step = _query_render_item(item, step)

    if delta_line_open:
        click.echo("")


@agents.command("query")
@click.argument("question", default=None, required=False)
@click.option("--url", default="http://127.0.0.1:8000", show_default=True,
              help="Agent base URL (local dev server or deployed Databricks App).")
@click.option("--profile", default=None,
              help="Databricks CLI profile for bearer-token auth (required for deployed apps).")
@click.option("--stream", "use_stream", is_flag=True, default=False,
              help="Request a streaming response.")
@click.option("--raw", is_flag=True, default=False,
              help="Print raw JSON response instead of rendered output.")
def query_cmd(question: str | None, url: str, profile: str | None,
              use_stream: bool, raw: bool) -> None:
    """Send a question to a running agent and render the response.

    QUESTION is the user message. If omitted, it is read from stdin.

    \b
    Examples:
      apx-agent agents query "Why is ACME Re September data missing?"
      apx-agent agents query --url https://my-app.databricksapps.com --profile fevm "hi"
      echo "show all MGAs" | apx-agent agents query --url https://my-app.databricksapps.com --profile fevm
    """
    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    # --- resolve question ---
    if not question:
        import sys

        if not sys.stdin.isatty():
            question = sys.stdin.read().strip()
        if not question:
            raise click.ClickException("Provide a question as an argument or via stdin.")

    # --- auth ---
    parsed_url = urllib.parse.urlsplit(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise click.ClickException("--url must be an http:// or https:// URL.")
    if profile and parsed_url.scheme != "https":
        raise click.ClickException("--profile bearer authentication requires an https:// URL.")

    token: str | None = None
    if profile:
        try:
            result = _run_databricks_cmd(
                ["auth", "token", "--output", "json"], profile=profile,
            )
            if result.returncode != 0:
                raise ValueError(f"databricks exited {result.returncode}")
            token_value = json.loads(result.stdout)["access_token"]
            if not isinstance(token_value, str) or not token_value:
                raise ValueError("auth response contained no access_token")
            token = token_value
        except (
            FileNotFoundError,
            KeyError,
            ValueError,
        ) as e:
            raise click.ClickException(f"Could not get token for profile {profile!r}: {e}") from e

    # --- request ---
    endpoint = url.rstrip("/") + "/responses"
    body = json.dumps({
        "input": [{"role": "user", "content": question}],
        "stream": use_stream,
    }).encode()

    click.echo(f"\n❓ {question}")
    click.echo("─" * min(70, len(question) + 3))

    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if token is not None:
        # Sent on the initial HTTPS request only. Redirected requests cannot
        # inherit this header, including redirects to a different origin.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=120) as response:  # noqa: S310
            if use_stream:
                _query_render_stream(response, raw=raw)
                return
            data = json.loads(response.read())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        raise click.ClickException(f"HTTP {e.code} from {endpoint}:\n{body_text}") from e
    except urllib.error.URLError as e:
        raise click.ClickException(f"Could not reach {endpoint}: {e.reason}") from e

    if raw:
        click.echo(json.dumps(data, indent=2))
        return

    output = data.get("output")
    if not isinstance(output, list):
        return
    step = 0
    for item in output:
        if isinstance(item, dict):
            step = _query_render_item(item, step)


@agents.command()
@click.argument("agent_name", default=None, required=False, metavar="AGENT")
@click.option("--port", default=None, type=int, help="Target a specific port instead of searching.")
@click.option("--host", default="127.0.0.1", help="Host. Default: 127.0.0.1.")
@click.option("--all", "stop_all", is_flag=True, help="Stop every apx-agent process found.")
def stop(agent_name: str | None, port: int | None, host: str, stop_all: bool) -> None:
    """Stop a running apx-agent local server.

    AGENT is the project name (e.g. 'hello-world'). When omitted, stops
    whatever is running on --port (default: searches 8000-8019).

    Examples:

    \b
      apx-agent agents stop                  # stop whatever is on port 8000
      apx-agent agents stop hello-world      # find and stop hello-world
      apx-agent agents stop --port 8001      # stop whatever is on 8001
      apx-agent agents stop --all            # stop every apx-agent found
    """
    if port is not None:
        # Explicit port: just kill whatever is there.
        if _port_is_free(port, host):
            raise click.ClickException(f"Nothing is running on port {port}.")
        info = _identify_port_occupant(port, host)
        info["port"] = port
        candidates = [info]
    else:
        candidates = _scan_apx_ports(host)
        if not candidates:
            raise click.ClickException(
                "No apx-agent processes found on ports 8000-8019. "
                "If you ran `agents run --port <port>`, stop it with "
                "`apx-agent agents stop --port <port>`."
            )

    # Filter by name when given.
    if agent_name:
        slug = agent_name.lower().replace("-", "_")
        matched = [
            c for c in candidates
            if slug in (c.get("name") or "").lower().replace("-", "_")
            or slug in (c.get("cmd") or "").lower()
        ]
        if not matched:
            running = ", ".join(
                f"{c.get('name','?')} :{c['port']}" for c in candidates
            ) or "none"
            raise click.ClickException(
                f"No running agent matching '{agent_name}'. Running: {running}"
            )
        candidates = matched

    if not stop_all and len(candidates) > 1:
        click.echo("Multiple agents running — pick one (or use --all):\n")
        for i, c in enumerate(candidates, 1):
            click.echo(f"  {i:2}. {c.get('name','?'):<28} :{c['port']}")
        idx = click.prompt("\nChoose", type=click.IntRange(1, len(candidates)), default=1)
        candidates = [candidates[idx - 1]]

    for c in candidates:
        pid = c.get("pid")
        name = c.get("name") or "agent"
        p = c["port"]
        if pid:
            click.echo(f"Stopping {name} (PID {pid}, port {p})…")
            _kill_pid(pid, name)
            click.echo(f"  Stopped.")
        else:
            click.echo(
                f"Found process on port {p} but could not determine PID.\n"
                f"Run: lsof -ti :{p} | xargs kill"
            )


# ---------------------------------------------------------------------------
# apps
# ---------------------------------------------------------------------------


@agents.command("apps")
@click.option("--profile", default=None, help="Databricks CLI profile to use.")
@click.option("--host", default=None, help="Workspace URL (overrides profile).")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def apps_list(profile: str | None, host: str | None, fmt: str) -> None:
    """List Databricks Apps deployed in the workspace.

    Shows name, state, URL, and last-updated time for every app visible
    to the current credentials — every Databricks App, not just apx-managed
    agents; use --profile to pick a specific workspace. For only apx-managed
    agents (with tool/resource counts), see `apx-agent agents list --apps-only`.

    Examples:

    \b
      apx-agent agents apps                       # list apps in default workspace
      apx-agent agents apps --profile fe-stable   # list apps in fe-stable workspace
    """
    profile = profile or _read_apx_agent_config().get("profile") or os.environ.get("DATABRICKS_CONFIG_PROFILE")

    # _connect_workspace handles auth errors interactively; host override goes
    # via a separate Config when supplied.
    if host:
        try:
            from databricks.sdk import WorkspaceClient
            from databricks.sdk.config import Config
            cfg = Config(profile=profile, host=host)
            ws = WorkspaceClient(config=cfg)
        except Exception as exc:
            raise click.ClickException(f"Could not connect to {host}: {exc}")
    else:
        ws, cfg = _connect_workspace(profile)

    try:
        app_list = list(ws.apps.list())
    except Exception as exc:
        raise click.ClickException(f"Failed to list apps: {exc}")

    if not app_list:
        if fmt == "json":
            click.echo(json.dumps([]))
        else:
            click.echo("No Databricks Apps found in this workspace.")
            click.echo("Deploy one with:  apx-agent agents deploy")
        return

    # Resolve workspace host for URL construction.
    ws_host = cfg.host.rstrip("/") if cfg.host else ""

    def _resolve(app: Any) -> dict[str, Any]:
        name = app.name or "?"
        state = (
            (app.app_status.state.value if hasattr(app.app_status.state, "value") else str(app.app_status.state))
            if app.app_status and app.app_status.state
            else "UNKNOWN"
        )
        updated_iso: str | None = None
        updated_display = ""
        if app.update_time:
            try:
                from datetime import datetime, timezone
                ts = app.update_time
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
                if isinstance(ts, datetime):
                    updated_iso = ts.isoformat()
                    updated_display = ts.strftime("%Y-%m-%d %H:%M")
                else:
                    updated_display = str(ts)[:16]
            except Exception:
                pass
        url = getattr(app, "url", None) or ""
        if not url and ws_host and name:
            url = f"{ws_host}/apps/{name}"
        return {
            "name": name, "state": state, "updated": updated_iso,
            "updated_display": updated_display, "url": url,
        }

    rows = [_resolve(app) for app in sorted(app_list, key=lambda a: (a.name or ""))]

    if fmt == "json":
        click.echo(json.dumps([
            {"name": r["name"], "state": r["state"], "updated": r["updated"], "url": r["url"]}
            for r in rows
        ], indent=2))
        return

    # Colour-code state for quick scanning.
    state_colors = {
        "RUNNING": "green", "STARTING": "yellow", "DEPLOYING": "yellow",
        "ERROR": "red", "STOPPED": "red", "IDLE": "blue",
    }

    # Header
    click.echo(f"\n{'NAME':<32} {'STATE':<12} {'UPDATED':<20}  URL")
    click.echo("─" * 100)

    for r in rows:
        state_display = click.style(r["state"], fg=state_colors[r["state"]]) \
            if r["state"] in state_colors else r["state"]
        click.echo(f"{r['name']:<32} {state_display:<12} {r['updated_display']:<20}  {r['url']}")

    click.echo()


# ---------------------------------------------------------------------------
# eval
# ---------------------------------------------------------------------------


def _warn_empty_predictions(result: Any) -> None:
    """Print a warning when some eval predictions returned no output.

    MLflow's parallel eval harness can drop predictions to None on transient
    FMAPI/warehouse failures. Without this, the mean score alone misreads a
    concurrency artifact as a low-quality agent.
    """
    from apx_agent._eval import _count_empty_predictions

    empty = _count_empty_predictions(result)
    if empty is None or empty == 0:
        return
    total = len(result.result_df)
    click.echo(
        f"⚠ {empty}/{total} predictions returned no output "
        "(possible transient failures — throttle with "
        "MLFLOW_GENAI_EVAL_MAX_WORKERS)."
    )


def _record_scored_dataset(result: Any, evalset: str, dataset: Any) -> None:
    """Tag the eval run with the dataset it scored (``apx.eval_dataset.*``)."""
    from apx_agent._eval_datasets import record_eval_dataset

    run_id = getattr(result, "run_id", None)
    if run_id is None:
        return
    uri = evalset if dataset is None else dataset.dataset_id
    recorded = record_eval_dataset(run_id, key=evalset, uri=uri)
    if recorded is not None:
        click.echo(f"Scored dataset {recorded.key} (digest {recorded.version}) on run {run_id}.")


@eval_group.command("run")
@click.argument("evalset")
@click.option("--fixtures", is_flag=True, help="Check typed chain steps against recorded tool results; fail if any case is wrong.")
@click.option(
    "--module",
    default=None,
    help='Agent module spec. Default: "agent:agent". Only used for in-process eval. '
         'Mutually exclusive with --endpoint-url.',
)
@click.option(
    "--model", default=None,
    help="Databricks serving endpoint for the LLM. Defaults to model= on the agent. "
         "Mutually exclusive with --endpoint-url.",
)
@click.option(
    "--endpoint-url", default=None,
    help="Base URL of a deployed Databricks App (e.g. "
         "https://my-agent.<workspace>.databricksapps.com). When set, eval runs "
         "against the App's /invocations endpoint over HTTP. Mutually exclusive "
         "with --model and --module.",
)
@click.option(
    "--token", default=None,
    help="Databricks bearer token for --endpoint-url. Falls back to "
         "$DATABRICKS_TOKEN then `databricks auth token --profile $DATABRICKS_CONFIG_PROFILE`.",
)
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile for the token-resolution fallback when "
         "--endpoint-url is set. Falls back to $DATABRICKS_CONFIG_PROFILE.",
)
@click.option(
    "--stream/--no-stream", default=True,
    help="Stream the /invocations endpoint (default). --no-stream waits for a "
         "single JSON body. Only used with --endpoint-url.",
)
@click.option(
    "--user-token", default=None,
    help="Optional OBO user token to evaluate under a specific user identity. "
         "Only used for in-process eval.",
)
@click.option(
    "--experiment", default=None,
    help="MLflow experiment name/path. Falls back to experiment in [tool.apx] "
         "in pyproject.toml; falls back to MLflow's default when neither is set.",
)
@click.option(
    "--judge-model", default=None,
    help="LLM judge override for the default scorers. The default judge needs "
         "OPENAI_API_KEY; pass 'databricks' or a '<provider>:/<model>' URI (e.g. "
         "'databricks:/databricks-claude-sonnet-4-6') to use a Databricks/Anthropic "
         "judge instead. Only used for in-process eval.",
)
@click.option(
    "--genie-scorers", is_flag=True,
    help="Score with the Genie scorer bundle (SQL executes, result matches, declared "
         "tables only, outcome class) instead of the default judge scorers. Reads the "
         "turn from the run trace's apx.genie.* attributes; --judge-model is ignored.",
)
def eval_cmd(
    evalset: str,
    fixtures: bool,
    module: str | None,
    model: str | None,
    endpoint_url: str | None,
    token: str | None,
    profile: str | None,
    stream: bool,
    user_token: str | None,
    experiment: str | None,
    judge_model: str | None,
    genie_scorers: bool,
) -> None:
    """Evaluate your agent against EVALSET.

    EVALSET is a local eval file, or the catalog.schema.table name of an
    MLflow evaluation dataset in Unity Catalog. The run is tagged with the
    dataset it scored (apx.eval_dataset.*).

    Use --fixtures for recorded-tool checks with per-step results.
    Otherwise run MLflow scoring locally, or use --endpoint-url to score a
    deployed App. --model overrides the model in your project configuration.
    """
    if fixtures:
        live_options = {
            "--endpoint-url": endpoint_url, "--experiment": experiment,
            "--judge-model": judge_model, "--user-token": user_token,
            "--token": token, "--profile": profile,
            "--genie-scorers": genie_scorers or None,
        }
        offenders = [flag for flag, value in live_options.items() if value is not None]
        if click.get_current_context().get_parameter_source("stream") == click.core.ParameterSource.COMMANDLINE:
            offenders.append("--stream/--no-stream")
        if offenders:
            raise click.UsageError(f"--fixtures cannot be combined with {', '.join(offenders)}")
    # Mutex: --endpoint-url is incompatible with the in-process eval flags.
    if endpoint_url and (model or module):
        offenders = [f for f, v in [("--model", model), ("--module", module)] if v]
        raise click.UsageError(
            f"--endpoint-url is mutually exclusive with {', '.join(offenders)}. "
            "Pass --endpoint-url to evaluate against a deployed App, or "
            "--model/--module to compile and evaluate in-process — not both."
        )

    # Auto-detect JSON / JSONL / YAML / CSV. mlflow.genai.evaluate accepts
    # most of these via the data kwarg, but only some via path — we read
    # JSON/JSONL ourselves for predictability.
    from ._eval_datasets import EvalDatasetError, get_eval_dataset, is_dataset_name

    data: Any
    dataset: Any = None
    path = Path(evalset)
    suffix = path.suffix.lower()
    if path.is_dir():
        raise click.BadParameter(f"{evalset} is a directory.", param_hint="EVALSET")
    if not path.exists():
        if not is_dataset_name(evalset):
            raise click.BadParameter(
                f"{evalset} is neither an existing file nor a catalog.schema.table eval dataset name.",
                param_hint="EVALSET",
            )
        if fixtures:
            raise click.UsageError("--fixtures reads a local fixtures file, not an eval dataset.")
        try:
            dataset = get_eval_dataset(evalset)
        except EvalDatasetError as e:
            raise click.ClickException(str(e)) from e
    try:
        if dataset is not None:
            data = dataset
        elif suffix == ".jsonl":
            data = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        elif suffix == ".json":
            data = json.loads(path.read_text())
        else:
            # Forward path verbatim — mlflow handles CSV / Parquet / etc.
            data = evalset
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Failed to parse evalset {evalset}: {e}") from e

    from ._inspection import _resolve_agent_pyproject

    # A remote --endpoint-url eval must not import the local agent.
    if endpoint_url:
        config = _read_apx_agent_config()
    else:
        project = _resolve_agent_pyproject()
        config = _read_apx_agent_config(project)
        if project is not None:
            config = _with_agent_settings(config, project.parent)
    effective_experiment = experiment or config.get("experiment")

    scorers = None
    if genie_scorers:
        from ._genie_scorers import genie_scorers as _genie_bundle

        scorers = _genie_bundle()

    if endpoint_url:
        from apx_agent import eval_against_endpoint

        try:
            result = eval_against_endpoint(
                endpoint_url,
                data,
                token=token,
                profile=profile,
                stream=stream,
                scorers=scorers,
                experiment=effective_experiment,
            )
        except RuntimeError as e:
            raise click.ClickException(str(e)) from e
        click.echo(f"Eval complete. Result: {result}")
        _record_scored_dataset(result, evalset, dataset)
        _warn_empty_predictions(result)
        return

    # In-process eval path.
    effective_model = model if model is not None else config.get("model")
    if not effective_model:
        raise click.UsageError(
            "--model is required when model= on the agent is not configured. "
            "Pass --endpoint-url to evaluate a deployed App instead."
        )
    effective_module = module or "agent:agent"

    from apx_agent import evaluate

    agent = _load_finalized_agent(effective_module)
    if fixtures:
        from apx_agent import evaluate_chain

        try:
            report = evaluate_chain(agent, model=effective_model, fixtures=data)
        except (TypeError, ValueError) as exc:
            raise click.UsageError(str(exc)) from exc
        for case in report.cases:
            click.echo(f"{case.case_id}: {case.outcome}")
            for error in case.errors:
                click.echo(f"  {error}")
            for step in case.steps:
                for error in step.errors:
                    click.echo(f"  {' > '.join(step.step)}: {error}")
        click.echo("; ".join(f"{name}: {count}" for name, count in report.outcome_counts.items()))
        if report.outcome_counts.get("wrong", 0):
            raise click.exceptions.Exit(1)
        return
    result = evaluate(
        agent,
        model=effective_model,
        evalset=data,
        scorers=scorers,
        judge_model=judge_model,
        user_token=user_token,
        experiment=effective_experiment,
    )
    click.echo(f"Eval complete. Result: {result}")
    _record_scored_dataset(result, evalset, dataset)
    _warn_empty_predictions(result)


@eval_group.group("monitor", cls=_ApxGroup)
def eval_monitor_group() -> None:
    """Sampled production scoring with MLflow production monitoring (Beta).

    Starts, stops, and reports a registered scorer on the project's experiment.
    The Databricks monitoring service samples traces and writes assessments;
    allow 15-20 minutes after `start` before expecting them. `Scorer.start()`
    is experimental in MLflow 3.14 — revalidate before bumping MLflow.
    """


def _monitor_options(fn: Any) -> Any:
    fn = click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")(fn)
    fn = click.option("--profile", default=None, help="Databricks CLI profile. Defaults to the ambient auth.")(fn)
    fn = click.option(
        "--scorer", "scorer_name", default=None,
        help="Registered scorer name. start/stop default to the judge from the newest "
             "`label align` run; status lists every scorer.",
    )(fn)
    fn = click.option(
        "--experiment", default=None,
        help="MLflow experiment name/path or id. Falls back to experiment in [tool.apx], "
             "then MLFLOW_EXPERIMENT_ID.",
    )(fn)
    return fn


def _monitor_target(profile: str | None, experiment: str | None) -> str:
    from apx_agent import _eval_monitor

    _label_mlflow_setup(profile)
    try:
        return _eval_monitor.resolve_experiment(experiment or _read_apx_agent_config().get("experiment"))
    except _eval_monitor.MonitorError as e:
        raise click.ClickException(str(e)) from e


def _echo_monitor_report(report: Any, fmt: str) -> None:
    if fmt == "json":
        import dataclasses

        click.echo(json.dumps(dataclasses.asdict(report)))
        return
    click.echo(f"experiment:  {report.experiment_id}")
    click.echo(f"traces:      {report.trace_destination or 'MLflow experiment (not Unity Catalog)'}")
    click.echo(f"warehouse:   {report.warehouse_id or '-'}")
    if not report.scorers:
        click.echo("no registered scorers")
    for s in report.scorers:
        filt = f"  filter: {s.filter_string}" if s.filter_string else ""
        click.echo(f"  {s.name}: {s.status}  sample_rate={s.sample_rate}{filt}")


@eval_monitor_group.command("start")
@_monitor_options
@click.option(
    "--sample-rate", required=True, type=click.FloatRange(0, 1, min_open=True),
    help="Fraction of traces to score, in (0, 1]. Start small (for example 0.1).",
)
@click.option("--filter", "filter_string", default=None, help="MLflow search_traces filter_string for eligible traces.")
@click.option(
    "--warehouse-id", default=None,
    help="SQL warehouse for monitoring Unity Catalog traces; set on the experiment. "
         "Needs CAN USE on the warehouse and CAN EDIT on the experiment.",
)
@click.option(
    "--from", "scorer_spec", default=None,
    help="module:attr of a scorer defined in code; registered under --scorer if it is not yet registered.",
)
def eval_monitor_start(
    experiment: str | None, scorer_name: str | None, profile: str | None, fmt: str,
    sample_rate: float, filter_string: str | None, warehouse_id: str | None, scorer_spec: str | None,
) -> None:
    """Register (if needed) and start a scorer on sampled production traces."""
    from apx_agent import _eval_monitor

    eid = _monitor_target(profile, experiment)
    try:
        scorer_obj = _eval_monitor.load_scorer(scorer_spec) if scorer_spec else None
        if scorer_name is None:
            scorer_name = str(scorer_obj.name) if scorer_obj is not None else _eval_monitor.default_scorer_name(eid)
        report = _eval_monitor.start(
            experiment_id=eid, scorer_name=scorer_name, sample_rate=sample_rate,
            filter_string=filter_string, warehouse_id=warehouse_id, scorer_obj=scorer_obj,
        )
    except _eval_monitor.MonitorError as e:
        raise click.ClickException(str(e)) from e
    _echo_monitor_report(report, fmt)
    if fmt == "text":
        click.echo("Allow 15-20 minutes before expecting assessments on new traces.")


@eval_monitor_group.command("stop")
@_monitor_options
def eval_monitor_stop(experiment: str | None, scorer_name: str | None, profile: str | None, fmt: str) -> None:
    """Stop sampling (sample rate 0). Keeps the registered judge and existing assessments."""
    from apx_agent import _eval_monitor

    eid = _monitor_target(profile, experiment)
    try:
        report = _eval_monitor.stop(
            experiment_id=eid, scorer_name=scorer_name or _eval_monitor.default_scorer_name(eid),
        )
    except _eval_monitor.MonitorError as e:
        raise click.ClickException(str(e)) from e
    _echo_monitor_report(report, fmt)


@eval_monitor_group.command("status")
@_monitor_options
def eval_monitor_status(experiment: str | None, scorer_name: str | None, profile: str | None, fmt: str) -> None:
    """Show registered scorers, their sampling config, and the monitoring warehouse."""
    from apx_agent import _eval_monitor

    eid = _monitor_target(profile, experiment)
    try:
        report = _eval_monitor.status(experiment_id=eid, scorer_name=scorer_name)
    except _eval_monitor.MonitorError as e:
        raise click.ClickException(str(e)) from e
    _echo_monitor_report(report, fmt)


@eval_group.group("dataset", cls=_ApxGroup)
def eval_dataset_group() -> None:
    """Build MLflow evaluation datasets in Unity Catalog for `eval run`."""


@eval_dataset_group.command("add")
@click.argument("name")
@click.argument("evalsets", nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option("--from-traces", is_flag=True, help="Also add traces from the experiment (search_traces), with their expectations.")
@click.option("--filter", "filter_string", default=None, help="search_traces filter string for --from-traces.")
@click.option("--max-results", type=int, default=None, help="Most traces to read for --from-traces.")
@click.option("--labeled", is_flag=True, help="With --from-traces, keep only traces with a human (SME) assessment.")
@click.option(
    "--genie", "genie", is_flag=True,
    help="With --from-traces, harvest Genie turns (one record per turn: question, space, masked SQL, "
         "result shape, outcome, feedback) instead of whole traces.",
)
@click.option("--space-id", default=None, help="With --genie, keep only turns from this Genie space.")
@click.option("--scrub/--no-scrub", default=True, help="With --genie, scrub emails, phone numbers and long digit runs from questions (default on).")
@click.option(
    "--experiment", default=None,
    help="MLflow experiment name/path or id. The dataset is created in it and --from-traces reads it. "
         "Falls back to experiment in [tool.apx].",
)
def eval_dataset_add_cmd(name: str, evalsets: tuple[str, ...], from_traces: bool, filter_string: str | None,
                         max_results: int | None, labeled: bool, genie: bool, space_id: str | None,
                         scrub: bool, experiment: str | None) -> None:
    """Create or update eval dataset NAME (catalog.schema.table) from EVALSETS and traces.

    EVALSETS are JSON/JSONL eval files in the `eval run` format. Records with
    the same inputs merge into one; the dataset is created when it does not
    exist. With --from-traces --genie, Genie turns are harvested from the
    experiment's traces (see docs/running/eval-datasets.md).
    """
    from ._eval_datasets import (
        EvalDatasetError,
        add_eval_records,
        eval_rows_from_file,
        is_dataset_name,
        traces_for_dataset,
    )
    from ._mlflow_tracing import _resolve_experiment_id

    if not is_dataset_name(name):
        raise click.BadParameter(f"{name} is not a catalog.schema.table name.", param_hint="NAME")
    if genie and not from_traces:
        raise click.UsageError("--genie needs --from-traces.")
    if (space_id or not scrub) and not genie:
        raise click.UsageError("--space-id and --no-scrub need --genie.")
    if genie and labeled:
        raise click.UsageError("--genie already maps human feedback; --labeled only applies to whole-trace harvest.")
    if not evalsets and not from_traces:
        raise click.UsageError("Pass at least one EVALSET file or --from-traces.")
    if (filter_string or max_results or labeled) and not from_traces:
        raise click.UsageError("--filter, --max-results and --labeled need --from-traces.")
    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if from_traces and not effective_experiment:
        raise click.UsageError("--from-traces needs --experiment (or experiment in [tool.apx]).")
    try:
        experiment_id = _resolve_experiment_id(effective_experiment) if effective_experiment else None
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    try:
        for evalset in evalsets:
            rows = eval_rows_from_file(Path(evalset))
            add_eval_records(name, rows, experiment_id=experiment_id)
            click.echo(f"Merged {len(rows)} records from {evalset} into {name}.")
        if from_traces and genie:
            from ._genie_harvest import genie_turns_for_dataset

            harvest = genie_turns_for_dataset(
                str(experiment_id), filter_string=filter_string, max_results=max_results,
                space_id=space_id, scrub=scrub,
            )
            if not harvest.records:
                raise click.ClickException(
                    f"No Genie turns matched in experiment {effective_experiment}; nothing added."
                )
            add_eval_records(name, harvest.records, experiment_id=experiment_id)
            s = harvest.summary
            click.echo(
                f"Genie harvest: {s.traces_seen} traces, {s.turns_seen} turns seen; "
                f"{s.records} records ({s.deduped} deduped), {s.scrubbed} scrubbed, {s.skipped} skipped."
            )
            click.echo(f"Merged {len(harvest.records)} records from experiment {effective_experiment} into {name}.")
        elif from_traces:
            traces = traces_for_dataset(
                str(experiment_id), filter_string=filter_string, max_results=max_results, labeled=labeled,
            )
            if len(traces) == 0:
                raise click.ClickException(f"No traces matched in experiment {effective_experiment}; nothing added.")
            add_eval_records(name, traces, experiment_id=experiment_id)
            click.echo(f"Merged {len(traces)} traces from experiment {effective_experiment} into {name}.")
    except EvalDatasetError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"Score it with: apx-agent eval run {name}")


class _LoadedEvalDataset(NamedTuple):
    """Rows behind a DATASET argument plus the managed UC dataset (None for a file)."""
    data: "Any"
    managed: "Any"


def _load_eval_dataset(dataset: str) -> _LoadedEvalDataset:
    """Resolve a DATASET argument: a local eval file or a UC eval dataset name.

    Shared by `eval genie-space` and `handoff compare` so the file-or-dataset
    decision, its errors and the managed dataset they record cannot drift.
    """
    from ._eval_datasets import EvalDatasetError, eval_rows_from_file, get_eval_dataset, is_dataset_name

    path = Path(dataset)
    if path.exists():
        return _LoadedEvalDataset(data=eval_rows_from_file(path), managed=None)
    if not is_dataset_name(dataset):
        raise click.BadParameter(
            f"{dataset} is neither an existing file nor a catalog.schema.table eval dataset name.",
            param_hint="DATASET",
        )
    try:
        managed = get_eval_dataset(dataset)
    except EvalDatasetError as e:
        raise click.ClickException(str(e)) from e
    return _LoadedEvalDataset(data=managed, managed=managed)


@eval_group.command("genie-space")
@click.argument("space_id")
@click.argument("dataset")
@click.option(
    "--experiment", default=None,
    help="MLflow experiment name/path. Falls back to experiment in [tool.apx].",
)
@click.option("--max-turns", type=int, default=None, help="Score at most this many dataset records.")
@click.option(
    "--explain", is_flag=True,
    help="Also EXPLAIN each generated SQL on the space's warehouse (needs full SQL recorded).",
)
def eval_genie_space_cmd(space_id: str, dataset: str, experiment: str | None,
                         max_turns: int | None, explain: bool) -> None:
    """Score a Genie space against DATASET directly, as the invoking user.

    DATASET is a local eval file or the catalog.schema.table name of a Unity
    Catalog eval dataset — for example one harvested with
    `eval dataset add --from-traces --genie`. Each record's question is asked
    through the Conversation API with no agent in the loop, and the answers
    are scored with the Genie scorer bundle. The run is tagged with the
    dataset it scored (apx.eval_dataset.*).
    """
    from ._genie_eval import GenieEvalError, evaluate_genie_space

    data, managed = _load_eval_dataset(dataset)
    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    try:
        result = evaluate_genie_space(
            space_id, data, experiment=effective_experiment, max_turns=max_turns, explain=explain,
        )
    except GenieEvalError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"Eval complete. Result: {result}")
    _record_scored_dataset(result, dataset, managed)


@eval_group.command("sweep")
@click.argument("evalset", type=click.Path(exists=True, dir_okay=False))
@click.option("--model", "models", multiple=True, required=True, help="Repeat for each model to compare (at least two).")
@click.option("--module", default="agent:agent", show_default=True)
@click.option("--fixtures", is_flag=True, help="Read recorded-tool chain fixtures instead of live eval rows.")
@click.option("--experiment", default=None, help="MLflow experiment for live evaluation.")
@click.option("--judge-model", default=None, help="Use the same judge for every model's default scorers.")
@click.option("--user-token", default=None, help="OBO identity for live evaluation only.")
@click.option("--format", "fmt", type=click.Choice(["table", "json"]), default="table", show_default=True)
def eval_sweep_cmd(evalset: str, models: tuple[str, ...], module: str, fixtures: bool,
                   experiment: str | None, judge_model: str | None,
                   user_token: str | None, fmt: str) -> None:
    """Compare models using the same JSON/JSONL EVALSET and current authentication."""
    from contextlib import redirect_stdout
    from dataclasses import asdict
    import sys

    from apx_agent import evaluate_sweep

    path = Path(evalset)
    try:
        data = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.suffix.lower() == ".jsonl" else json.loads(path.read_text())
    except (ValueError, OSError) as exc:
        raise click.ClickException("Cannot read EVALSET as JSON/JSONL") from exc
    try:
        with redirect_stdout(sys.stderr):
            agent = _load_finalized_agent(module)
            results = evaluate_sweep(
                agent, models=list(models), fixtures=data if fixtures else None,
                evalset=None if fixtures else data, judge_model=judge_model, user_token=user_token,
                experiment=experiment if fixtures else experiment or _read_apx_agent_config().get("experiment"),
            )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    if fmt == "json":
        click.echo(json.dumps([asdict(row) for row in results], indent=2, allow_nan=False))
    else:
        click.echo("Model | Quality | p50 ms | p95 ms | Timed cases | LLM estimate USD | Priced cases | Status")
        for row in results:
            quality = json.dumps(row.outcome_counts or row.metrics, sort_keys=True)
            p50 = str(row.latency_p50_ms) if row.latency_p50_ms is not None else "unavailable"
            p95 = str(row.latency_p95_ms) if row.latency_p95_ms is not None else "unavailable"
            cost = f"{row.cost_usd:.6f}" if row.cost_usd is not None else "unavailable"
            status = "; ".join(row.errors) if row.errors else "complete"
            click.echo(f"{row.model} | {quality} | {p50} | {p95} | {row.latency_cases}/{row.case_count} | {cost} | {row.cost_cases}/{row.case_count} | {status}")
    if any(row.errors for row in results):
        raise click.exceptions.Exit(1)


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------


def _inject_framework_source(project_dir: Path, framework_python: Path) -> None:
    """Append [tool.uv.sources] to the generated pyproject.toml pointing at the
    framework source so _ensure_apx_wheel can build and bundle the wheel.

    Without this, deploying from source produces an App container that tries to
    install apx-agent from a registry where it may not be published yet.
    """
    pyproject = project_dir / "pyproject.toml"
    text = pyproject.read_text()
    if "[tool.uv.sources]" in text:
        return
    abs_src = framework_python.resolve()
    text += f'\n[tool.uv.sources]\napx-agent = {{ path = "{abs_src}", editable = true }}\n'
    pyproject.write_text(text)


def _deploy_from_yaml(
    yaml_path: Path,
    profile: str | None,
    bundle_target: str,
    no_run: bool,
    readyz_gate: bool,
    json_output: bool,
    assume_yes: bool,
) -> None:
    """Read *yaml_path*, materialize its project, and deploy it."""
    project_dir = _resolve_project_directory(str(yaml_path), profile)

    # When running inside the framework source repo, inject the editable
    # source so _ensure_apx_wheel can build and bundle the wheel.
    framework_python = _find_nearby_framework_python(Path.cwd())
    if framework_python is not None:
        _inject_framework_source(project_dir, framework_python)

    import os
    orig = os.getcwd()
    try:
        os.chdir(project_dir)
        _deploy_apps(
            module="agent:agent",
            profile=profile,
            bundle_target=bundle_target,
            no_run=no_run,
            auto_update_yml=False,  # generated yml is complete; agent.py is codegen'd
            auto_build_wheel=True,
            auto_experiment=True,
            vars=(),
            json_output=json_output,
            readyz_gate=readyz_gate,
        )
    finally:
        os.chdir(orig)





@agents.command()
@click.argument("spec", required=False, default=None, metavar="[SPEC.yaml]")
@click.option("--module", default=None, help='Agent module spec. Default '
              '"agent:agent" (ADK-style top-level layout).')
@click.option(
    "--target", "target", default=None,
    type=click.Choice(["model-serving", "apps"]),
    callback=_reject_model_serving("agents deploy"),
    help="Deployment destination (where the agent is hosted), auto-detected "
         "from the project when omitted. Distinct from the agent runtime in "
         "the agent's target. Apps hosts native durable_agent_server "
         "projects with Agent Bricks; existing Bundle projects keep their "
         "databricks.yml flow.",
)
@click.option(
    "--profile", default=None,
    help="Databricks workspace profile for Apps deployment. Required for "
         "native Agent Bricks deployment.",
)
@click.option(
    "--bundle-target", "--environment", default="dev",
    help="Deployment environment. Native Agent Bricks projects accept dev or "
         "prod. Existing Bundle projects use this as the databricks.yml target "
         "name. Default: dev. This is not the agent runtime "
         "(the agent's target).",
)
@click.option(
    "--no-run", is_flag=True,
    help="Skip Bundle rollout. Unsupported by Agent Bricks, which deploys "
         "and starts the native app together.",
)
@click.option(
    "--auto-update-yml", is_flag=True, default=False,
    help="Compatibility flag. Apps authorization reconciliation is automatic "
         "on every --target apps deploy. Existing resources, scopes, and "
         "permissions are preserved.",
)
@click.option(
    "--fix-scopes", is_flag=True, default=False,
    help="Union the user API scopes the agent implies into [auth.user] "
         "additional_api_scopes in agent.toml before the deploy preflight, so "
         "adding genie_space=/vector_index= to agent.py deploys without a hand "
         "edit. Rewrites only that one line. Only used by --target apps.",
)
@click.option(
    "--auto-build-wheel/--no-auto-build-wheel", default=True,
    help="Build a local APX wheel when the project needs one and stage it "
         "for deployment. Native projects stage their declared sources; "
         "Bundle projects use their build script. ON by default for Apps.",
)
@click.option(
    "--auto-experiment/--no-auto-experiment", default=True,
    help="Bind tracing to /Users/<current-user>/<app_name>-<environment>. "
         "Agent Bricks manages native tracing; existing Bundle projects "
         "resolve an experiment ID. Named App Spaces use preconfigured "
         "tracing. ON by default for Apps.",
)
@click.option(
    "--smoke-input", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
    help="JSON domain object for the native execution smoke; required for agents with input_schema.",
)
@click.option(
    "--readyz-gate/--no-readyz-gate", default=True,
    help="Post-deploy health gate, ON by default. After the app reaches "
         "RUNNING, GET <app_url>/readyz "
         "and FAIL the deploy if the runtime doesn't report ready. Native "
         "Agent Bricks deploys then POST one /api/invocations smoke and FAIL "
         "unless it returns a completed assistant message. A managed session "
         "store is read back for that same session. --no-readyz-gate skips "
         "both probes. /readyz itself does not call the model.",
)
@click.option(
    "--registry/--no-registry", "record_registry", default=True,
    help="After the app is live, record it in the workspace agent registry "
         "(created on first use in the workspace default catalog; readable by all "
         "users, writable by every apx agent's service principal).",
)
@click.option(
    "--registry-no-grants", "registry_no_grants", is_flag=True, default=False,
    help="Record the app in the agent registry but do not run GRANT. "
         "Same as registry_grants = false in [tool.apx.deploy]. "
         "Rows are written; catalog access is left to an owner.",
)
@click.option(
    "--register-uc/--no-register-uc", default=True,
    help="After the app is live, register a UC model-version *manifest* for it "
         "(mlflow.pyfunc.log_model + apx.* tags, tagged apx.serving=apps) so the Apps agent "
         "gets a version ledger and shows up in apx-agent agents list / uc topology / "
         "governance. NOT promoted to serving — the App serves traffic, the UC "
         "version is a record of what it's running. Skips with a notice if no "
         "UC name / model is configured. ON by default. Only used by "
         "--target apps.",
)
@click.option(
    "--uc-name", default=None,
    help="UC three-part name (catalog.schema.model) to register the Apps "
         "version manifest under. Overrides registered_model in [tool.apx.deploy] "
         "and the catalog/schema-composed default. Only used by --target apps.",
)
@click.option(
    "--var", "vars", multiple=True,
    help="Extra `--var key=value` pairs to forward to `databricks bundle "
         "deploy + bundle run`. Repeatable. Use to override resources, "
         "wire in a vector_search_index, etc. Unsupported by native projects.",
)
@click.option(
    "--env", "env_pairs", multiple=True, metavar="KEY=VALUE",
    help="Runtime env var for the deployed app. Repeatable. Native projects "
         "pass it to the staged deployment and reject declaration conflicts. "
         "For Bundle projects, merged into "
         "resources.apps.<app>.config.env in databricks.yml BEFORE the "
         "bundle deploy so the value reaches the running app. The merge "
         "PERSISTS in databricks.yml — commit it to keep it, revert the "
         "file to drop it. An entry whose name already exists in "
         "config.env is NEVER clobbered: it is skipped with a warning "
         "(edit databricks.yml to change it). Only used by --target apps.",
)
@click.option(
    "--secret-env", "secret_env_pairs", multiple=True, metavar="KEY=SCOPE/KEY",
    help="Secret-backed runtime env var: KEY=scope/key names a Databricks "
         "secret REFERENCE, never the secret value. Declares a secret app "
         "resource (permission READ) plus an env entry pointing at it via "
         "valueFrom, so the app resolves the value at runtime — the literal "
         "secret never appears in databricks.yml or the deploy output. Same "
         "persistence and never-clobber semantics as --env. Only used by "
         "--target apps with a Bundle; unsupported by Agent Bricks deployment.",
)
@click.option(
    "--json-output", is_flag=True, default=False,
    help="Emit a single JSON object on stdout summarising the run. "
         "Progress logs are routed to stderr.",
)
@click.option(
    "--dry-run", is_flag=True, default=False,
    help="Print the deploy plan and exit 0 WITHOUT changing anything: no "
         "bundle calls, no databricks.yml writes (--env is reported, not "
         "merged), no MLflow logging, no uv.lock rewrite, no network. Works "
         "with both targets; combine with --json-output for a machine-"
         "readable plan object ({\"plan\": true, ...}).",
)
@click.option(
    "--timeout", "timeout_seconds", default=300, show_default=True, type=int,
    metavar="SECONDS",
    help="Post-deploy readiness budget in seconds. Drives the `databricks "
         "apps get` ACTIVE/RUNNING poll.",
)
@click.option(
    "--readyz-retries", "readyz_retries", default=5, show_default=True,
    type=int, metavar="N",
    help="Attempts for the /readyz gate GET against the deployed app before "
         "it is declared unreachable. Only used by --target apps.",
)
@click.option(
    "--yes", "-y", "assume_yes", is_flag=True,
    help="Accepted for compatibility; deploy does not prompt.",
)
def deploy(
    spec: str | None,
    module: str | None,
    target: str | None,
    profile: str | None,
    bundle_target: str,
    no_run: bool,
    auto_update_yml: bool,
    fix_scopes: bool,
    auto_build_wheel: bool,
    auto_experiment: bool,
    readyz_gate: bool,
    register_uc: bool,
    record_registry: bool,
    registry_no_grants: bool,
    uc_name: str | None,
    vars: tuple[str, ...],
    env_pairs: tuple[str, ...],
    secret_env_pairs: tuple[str, ...],
    json_output: bool,
    dry_run: bool,
    timeout_seconds: int,
    readyz_retries: int,
    assume_yes: bool,
    smoke_input: Path | None = None,
) -> None:
    """Deploy a declared agent to Databricks Apps.

    Pass ``--dry-run`` to print the resolved plan (target, names, experiment,
    step list) and exit without changing anything.

    Native Apps projects compile the declaration and delegate deployment to
    Agent Bricks. Use ``--profile`` to select the workspace. APX checks
    prerequisites, stages the image inputs, hands off rollout, and checks
    runtime readiness. No authored Bundle is required for this flow.

    Agents deploy to Databricks Apps (Model Serving was removed); the runtime
    comes from the agent's ``target``.

    Existing Apps Bundle projects retain their build and configuration.
    Native durable projects without a named space still use Agent Bricks
    for rollout. Other Bundle projects use this flow:

      1. databricks bundle validate    — sanity check the bundle config
      2. databricks bundle deploy      — push the app + sync resources
      3. databricks bundle run <app>   — start the app (skipped with --no-run)
      4. databricks apps get           — poll until ACTIVE/RUNNING + readyz
         gate (both skipped with --no-run: the app was never started)
      5. register_apps_manifest(...)   — register a UC version manifest + tags
         (skipped with --no-register-uc, or when no UC name / model resolves)

    The Apps version manifest (step 5) registers a UC model version tagged
    ``apx.serving=apps`` so the Apps agent gets a version ledger and shows up in
    ``apx agents list`` / topology / governance — but it is NOT promoted to a
    serving endpoint. The App serves traffic; the UC version records what it's
    running. It runs only when a UC name and model are configured (see
    ``docs/engine-scope/apps-uc-registry-shim-design.md``).
    """
    if spec and (spec.endswith(".yaml") or spec.endswith(".yml")):
        if smoke_input is not None:
            raise click.UsageError("--smoke-input requires a native Apps project, not a YAML deploy.")
        if dry_run:
            raise click.UsageError(
                "--dry-run is not supported with a SPEC.yaml deploy — "
                "scaffold the project first, then run "
                "`apx-agent agents deploy --dry-run` from it."
            )
        _deploy_from_yaml(
            yaml_path=Path(spec),
            profile=profile,
            bundle_target=bundle_target,
            no_run=no_run,
            readyz_gate=readyz_gate,
            json_output=json_output,
            assume_yes=assume_yes,
        )
        return

    if target is None:
        detected = _detect_target()
        target = detected.target
        target_reason = f"auto-detected: {detected.reason}"
        click.echo(
            f"target: {detected.target} (auto-detected: {detected.reason}; "
            "override with --target)",
            err=True,
        )
    else:
        target_reason = "explicit --target"

    if target == "apps":
        if dry_run:
            if smoke_input is not None:
                config, agent = _config_from_project_or_agent(Path.cwd(), module or "agent:agent")
                if config is None or config.target != "durable_agent_server":
                    raise click.UsageError("--smoke-input is only supported for native Apps deployments.")
                _prepare_native_smoke_input(agent or _load_finalized_agent(module or "agent:agent"), smoke_input, readyz_gate=readyz_gate)
            _emit_apps_deploy_plan(
                module=module or "agent:agent",
                target_reason=target_reason,
                bundle_target=bundle_target,
                no_run=no_run,
                auto_build_wheel=auto_build_wheel,
                auto_experiment=auto_experiment,
                readyz_gate=readyz_gate,
                register_uc=register_uc,
                uc_name=uc_name,
                vars=vars,
                env_pairs=env_pairs,
                secret_env_pairs=secret_env_pairs,
                json_output=json_output,
                timeout_seconds=timeout_seconds,
                readyz_retries=readyz_retries,
            )
            return
        _deploy_apps(
            module=module or "agent:agent",
            profile=profile,
            bundle_target=bundle_target,
            no_run=no_run,
            auto_update_yml=auto_update_yml,
            fix_scopes=fix_scopes,
            auto_build_wheel=auto_build_wheel,
            auto_experiment=auto_experiment,
            vars=vars,
            env_pairs=env_pairs,
            secret_env_pairs=secret_env_pairs,
            json_output=json_output,
            readyz_gate=readyz_gate,
            register_uc=register_uc,
            record_registry=record_registry,
            registry_no_grants=registry_no_grants,
            uc_name=uc_name,
            poll_timeout_seconds=timeout_seconds,
            readyz_attempts=readyz_retries,
            smoke_input=smoke_input,
        )
        return



def _emit_apps_deploy_plan(
    *,
    module: str,
    target_reason: str,
    bundle_target: str,
    no_run: bool,
    auto_build_wheel: bool,
    auto_experiment: bool,
    readyz_gate: bool,
    register_uc: bool,
    uc_name: str | None,
    vars: tuple[str, ...],
    env_pairs: tuple[str, ...],
    secret_env_pairs: tuple[str, ...],
    json_output: bool,
    timeout_seconds: int,
    readyz_retries: int,
) -> None:
    """Print the ``--target apps`` deploy plan WITHOUT mutating anything (#414).

    Reads only local files (databricks.yml / pyproject.toml / git metadata):
    no ``databricks`` CLI calls, no databricks.yml writes (``--env`` /
    ``--secret-env`` are reported as key names, never merged), no network.
    """
    cwd = Path.cwd()
    try:
        config, _agent = _config_from_project_or_agent(cwd, module)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    apps_api = config is not None and config.deploy is not None and config.deploy.backend == "apps_api"
    native_direct = (
        not apps_api
        and config is not None and config.target == "durable_agent_server"
        and (config.deploy is None or config.deploy.space is None)
        and not (cwd / "databricks.yml").exists()
    )
    if apps_api:
        assert config is not None and config.deploy is not None
        if vars or secret_env_pairs or no_run:
            raise click.ClickException("Apps API deployment does not support Bundle --var, --secret-env, or --no-run.")
        app_name = _apps_api_app_name(cwd, config.name)
        bundle_key = config.name
        doc: dict[str, Any] = {}
        placement = f"App Space {config.deploy.space}" if config.deploy.space else "dedicated"
        experiment = (
            f"auto-resolve /Users/<current-user>/{app_name}-{bundle_target} at deploy time"
            if auto_experiment else "none (--no-auto-experiment)"
        )
        steps = {
            "stage": "copy source, agent.toml, app.yaml",
            "stores": "get-or-create memory; get session only for an effective LlmAgent",
            "app": f"get-or-create {placement} app (no no_compute)",
            "grants": "skip app update; check inherited space policy" if config.deploy.space else "create-update user_api_scopes,resources",
            "runtime": "get-or-create Runtime Store" + (" and confirm LIQUID" if config.deploy.space else ""),
            "rollout": "databricks sync then apps deploy",
            "verify": "poll RUNNING, /readyz durable, execution smoke",
        }
        if json_output:
            click.echo(json.dumps({
                "plan": True, "target": "apps", "target_reason": target_reason, "module": module,
                "deployment_backend": "apps_api", "app_name": app_name, "entrypoint": config.deploy.entrypoint,
                "space": config.deploy.space, "experiment": experiment, "steps": steps,
            }))
            return
        click.echo("# DRY RUN — plan only; nothing validated, written, or deployed")
        click.echo(f"target: apps ({target_reason})")
        click.echo("deployment: Apps API")
        click.echo(f"app_name: {app_name}")
        click.echo(f"entrypoint: {config.deploy.entrypoint}")
        click.echo(f"placement: {placement}")
        click.echo(f"experiment: {experiment}")
        click.echo("steps:")
        for step, disposition in steps.items():
            click.echo(f"  {step}: {disposition}")
        return
    if native_direct:
        from ._agentbricks_deploy import compile_native_app
        assert config is not None
        app_name = compile_native_app(config)["name"]
        bundle_key = config.name
        doc: dict[str, Any] = {}
        if vars or secret_env_pairs or no_run:
            raise click.ClickException("Native deployment does not support Bundle --var, --secret-env, or --no-run.")
        if bundle_target not in {"dev", "prod"}:
            raise click.ClickException("Native projects support dev/prod deployment labels; custom Bundle targets require an existing databricks.yml.")
    else:
        doc = _read_databricks_yml(cwd)
        bundle_key, app_name = _resolve_app_name(doc)
    resolved_uc = _resolve_apps_uc_name(
        _read_apx_agent_config(), app_name, override=uc_name,
    )

    # Key NAMES that would merge into databricks.yml — parsed for validation
    # (a malformed pair should fail the dry run too), values never echoed.
    env_keys = [_parse_env_flag(e).name for e in env_pairs]
    secret_env_keys = [_parse_secret_env_flag(s).name for s in secret_env_pairs]

    # Vars that would pass to bundle deploy + run, mirroring the real flow's
    # gating: an auto-resolved experiment id (placeholder — resolving it for
    # real needs the workspace) and the apx_git_sha correlation var when the
    # bundle declares it (#404).
    plan_vars = list(vars)
    if any(v.startswith("mlflow_experiment_id=") for v in plan_vars):
        experiment = "from --var mlflow_experiment_id="
    elif auto_experiment:
        experiment = (
            f"auto-resolve /Users/<current-user>/{app_name}-{bundle_target} "
            "at deploy time (created if missing)"
        )
        if not native_direct:
            plan_vars.append("mlflow_experiment_id=<auto-resolved>")
    else:
        experiment = "none (--no-auto-experiment, no --var mlflow_experiment_id=)"
    from ._apps_registry import GIT_SHA_TAG
    correlation_sha = _provenance_version_tags(cwd).get(GIT_SHA_TAG)
    declared_bundle_vars = doc.get("variables")
    if (
        correlation_sha
        and isinstance(declared_bundle_vars, dict)
        and "apx_git_sha" in declared_bundle_vars
        and not any(v.startswith("apx_git_sha=") for v in vars)
    ):
        plan_vars.append(f"apx_git_sha={correlation_sha}")

    steps: dict[str, str] = {
        "validate": "run",
        "deploy": "run",
        "run": "skipped (--no-run)" if no_run else "run",
        "poll": (
            "skipped (--no-run)" if no_run
            else f"run (timeout {timeout_seconds}s)"
        ),
        "readyz": (
            "skipped (--no-run)" if no_run
            else f"run ({readyz_retries} attempts)" if readyz_gate
            else "skipped (--no-readyz-gate)"
        ),
        "register_uc": (
            "skipped (--no-register-uc)" if not register_uc
            else "run" if resolved_uc
            else "skipped (no UC name resolves)"
        ),
    }
    if native_direct:
        steps["validate"] = "native prerequisites and compiled manifests"
        steps["deploy"] = "agentbricks deploy (includes rollout)"
        steps["run"] = "included in agentbricks deploy"

    if json_output:
        payload = {
            "plan": True,
            "target": "apps",
            "target_reason": target_reason,
            "module": module,
            "bundle_target": bundle_target,
            "environment": bundle_target,
            "app_name": app_name,
            "bundle_key": bundle_key,
            "uc_name": resolved_uc,
            "auto_build_wheel": auto_build_wheel,
            "experiment": experiment,
            "env_keys": env_keys,
            "secret_env_keys": secret_env_keys,
            "bundle_vars": plan_vars,
            "steps": steps,
        }
        if native_direct:
            payload["runtime"] = "durable_agent_server"
            payload["deployment_backend"] = "agentbricks"
        click.echo(json.dumps(payload))
        return
    click.echo("# DRY RUN — plan only; nothing validated, written, or deployed")
    click.echo(f"destination: apps ({target_reason})")
    click.echo(f"module: {module}")
    if native_direct:
        click.echo("runtime: durable_agent_server")
        click.echo("deployment: Agent Bricks")
        click.echo(f"environment: {bundle_target}")
        click.echo(f"app_name: {app_name}")
    else:
        click.echo(f"bundle_target: {bundle_target}")
        click.echo(f"app_name: {app_name} (bundle key: {bundle_key})")
    click.echo(f"uc_name: {resolved_uc or '<none — UC registration would skip>'}")
    click.echo(f"wheel auto-build: {'on' if auto_build_wheel else 'off'}")
    click.echo(f"experiment: {experiment}")
    if native_direct:
        click.echo("env keys: " + (", ".join(env_keys) or "(none)"))
    else:
        click.echo(
            "env keys to merge (names only): " + (", ".join(env_keys) or "(none)")
        )
    if not native_direct:
        click.echo(
            "secret env keys to merge (names only): "
            + (", ".join(secret_env_keys) or "(none)")
        )
        click.echo("bundle vars: " + (", ".join(plan_vars) or "(none)"))
    click.echo("steps:")
    for step, disposition in steps.items():
        click.echo(f"  {step}: {disposition}")






# ---------------------------------------------------------------------------
# deploy --target apps
# ---------------------------------------------------------------------------


def _run_databricks_cmd(
    args: list[str], profile: str | None = None,
) -> Any:
    """Invoke the ``databricks`` CLI with ``args`` (and optional profile).

    A single seam through which every Databricks CLI call routes so tests can
    mock subprocess execution by patching this helper. Returns the
    ``subprocess.CompletedProcess`` (stdout/stderr captured, text mode).
    """
    import subprocess

    cmd = ["databricks", *args]
    if profile:
        cmd.extend(["--profile", profile])
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _tail_lines(text: str, n: int = 50) -> str:
    """Return the last ``n`` lines of ``text`` (joined)."""
    if not text:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-n:])


def _git_head_sha(cwd: Path) -> str | None:
    """Return the full HEAD commit SHA of the git repo at ``cwd``, or None.

    Best-effort provenance capture (P1): returns None when ``cwd`` is not a git
    repo, git isn't installed, or the call fails — callers treat a missing SHA
    as "provenance unavailable" rather than an error.
    """
    import subprocess
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd, capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def _git_is_dirty(cwd: Path) -> bool:
    """Return True iff the git tree at ``cwd`` has uncommitted changes.

    Conservative: returns True on any error (can't confirm clean → treat as
    dirty), so the promote gate refuses rather than risk shipping unsoaked
    changes.
    """
    import subprocess
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=cwd, capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return True
    if result.returncode != 0:
        return True
    return bool(result.stdout.strip())


def _provenance_version_tags(cwd: Path) -> dict[str, str]:
    """Best-effort deploy-provenance tags for the tree at ``cwd`` (issue #403).

    Returns ``apx.apps.git_sha`` + ``apx.git_dirty`` ("true"/"false") when
    ``cwd`` is a git repo, and ``apx.lock_sha256`` (sha256 of ``uv.lock``)
    when a lock file exists. Never raises: outside a git repo the git tags
    are simply omitted, an unreadable lock omits the lock tag — provenance
    capture must never fail a deploy.
    """
    import hashlib

    from ._apps_registry import GIT_DIRTY_TAG, GIT_SHA_TAG, LOCK_SHA256_TAG

    tags: dict[str, str] = {}
    sha = _git_head_sha(cwd)
    if sha:
        tags[GIT_SHA_TAG] = sha
        tags[GIT_DIRTY_TAG] = "true" if _git_is_dirty(cwd) else "false"
    try:
        lock_bytes = (cwd / "uv.lock").read_bytes()
    except OSError:
        lock_bytes = None  # missing/unreadable lock → tag omitted
    if lock_bytes is not None:
        tags[LOCK_SHA256_TAG] = hashlib.sha256(lock_bytes).hexdigest()
    return tags


def _deploy_history_path() -> Path:
    """Local index mapping a UC agent identity to where it was last deployed from.

    Powers ``apx-agent agents redeploy`` — no existing ``~/.apx-agent/``
    convention exists in this file today (only ``~/.databrickscfg`` is read
    from the home directory); this establishes it.
    """
    return Path.home() / ".apx-agent" / "deploy-history.json"


def _record_deploy_history(
    cwd: Path, uc_name: str, target: str, provenance_tags: dict[str, str],
) -> None:
    """Best-effort: record/overwrite ``uc_name``'s local deploy-history entry.

    Never raises — recording history must never fail a deploy, the same
    contract every other provenance step in this file follows. Reuses
    ``git_sha``/``git_dirty`` from ``provenance_tags`` already computed by the
    caller (no duplicate git subprocess calls).
    """
    from datetime import datetime, timezone

    from ._apps_registry import GIT_DIRTY_TAG, GIT_SHA_TAG

    path = _deploy_history_path()
    try:
        existing: dict[str, Any] = (
            json.loads(path.read_text()) if path.exists() else {}
        )
    except (OSError, json.JSONDecodeError):
        existing = {}
    dirty_tag = provenance_tags.get(GIT_DIRTY_TAG)
    existing[uc_name] = {
        "path": str(cwd),
        "target": target,
        "deployed_at": datetime.now(timezone.utc).isoformat(),
        "git_sha": provenance_tags.get(GIT_SHA_TAG),
        "git_dirty": None if dirty_tag is None else dirty_tag == "true",
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, indent=2, sort_keys=True))
    except OSError:
        pass  # best-effort — recording history must never fail a deploy


def _load_deploy_history_entry(uc_name: str) -> dict[str, Any] | None:
    """Read ``uc_name``'s local deploy-history entry, or None if unavailable.

    Never raises — a missing file, missing key, or corrupt JSON all degrade
    to "no entry found," not a crash.
    """
    path = _deploy_history_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    entry = data.get(uc_name)
    return entry if isinstance(entry, dict) else None


def _read_databricks_yml(cwd: Path) -> dict[str, Any]:
    """Load ``databricks.yml`` from ``cwd`` and return the parsed dict.

    Raises ``click.ClickException`` with a friendly message if the file is
    missing or doesn't parse.
    """
    import yaml

    path = cwd / "databricks.yml"
    if not path.exists():
        raise click.ClickException(
            f"No databricks.yml found at {path}. "
            "--target apps expects a scaffolded Apps project — run "
            "`apx-agent agents scaffold <name> --target apps` first."
        )
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise click.ClickException(f"Failed to parse databricks.yml: {e}") from e
    if not isinstance(data, dict):
        raise click.ClickException(
            f"databricks.yml does not contain a mapping at the top level "
            f"(got {type(data).__name__})."
        )
    return data


def _resolve_app_name(bundle_doc: dict[str, Any]) -> _AppNameResolution:
    """Return ``(bundle_key, app_name)`` from a bundle document.

    The Databricks Asset Bundle schema lets the YAML key under
    ``resources.apps`` differ from the actual workspace app name. For example::

        resources:
          apps:
            entity-resolution-agent-app:      # ← bundle key
              name: "entity-resolution-agent" # ← workspace app name

    ``databricks bundle run <bundle_key>`` operates on the bundle key.
    ``databricks apps get <app_name>`` operates on the workspace app name.
    Callers must thread the right identifier to the right call.

    If the app's block omits ``name:``, the bundle key is used as the app
    name (this matches the DAB default).

    Errors out if 0 or >1 apps are declared — the Apps deploy flow is
    single-app by convention.
    """
    resources = bundle_doc.get("resources") or {}
    apps = resources.get("apps") if isinstance(resources, dict) else None
    if not isinstance(apps, dict) or not apps:
        raise click.ClickException(
            "databricks.yml has no `resources.apps.<name>` entry. "
            "--target apps requires exactly one app declared in the bundle."
        )
    if len(apps) > 1:
        raise click.ClickException(
            f"databricks.yml declares multiple apps ({sorted(apps)}). "
            "--target apps requires exactly one."
        )
    bundle_key = next(iter(apps))
    block = apps[bundle_key] or {}
    app_name = bundle_key
    if isinstance(block, dict) and isinstance(block.get("name"), str):
        app_name = block["name"]
    return _AppNameResolution(bundle_key=bundle_key, app_name=app_name)


def _ensure_apx_wheel(cwd: Path) -> Path | None:
    """Build + stage the apx-agent wheel when pyproject.toml references one.

    Logic:

    1. Read ``pyproject.toml`` in ``cwd``. Look at
       ``[tool.uv.sources].apx-agent``.
    2. If the source is a path (``{ path = "./apx_agent-X.Y.Z.whl" }``):
       - If the wheel exists at that path already, return it (nothing to do).
       - Otherwise, walk up from ``cwd`` to find the apx-agent source root
         (parent dir containing ``src/apx_agent/__init__.py`` AND a
         ``pyproject.toml`` where ``[project].name == "apx-agent"``).
       - Run ``uv build --wheel`` there, then copy the freshly-built wheel
         from ``<source_root>/dist/`` into ``cwd``.
       - If the source root's version doesn't match the wheel filename the
         pyproject points at, raise ``click.ClickException`` (don't silently
         produce a broken deploy — the App container's ``uv sync`` would
         fail trying to install a non-existent file path).
    3. If ``[tool.uv.sources]`` doesn't reference apx-agent at all, return
       ``None`` (registry installs work fine inside the App container, no
       wheel staging needed).

    Failures (build error, no source root found, version mismatch) raise
    ``click.ClickException`` with a clear message + the manual commands
    the user can run to bypass.
    """
    import shutil
    import subprocess

    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]

    pyproject_path = cwd / "pyproject.toml"
    if not pyproject_path.exists():
        return None
    try:
        doc = tomllib.loads(pyproject_path.read_text())
    except Exception as e:
        raise click.ClickException(
            f"Failed to parse pyproject.toml at {pyproject_path}: {e}"
        ) from e

    sources = (
        doc.get("tool", {}).get("uv", {}).get("sources", {})
    )
    apx_source = sources.get("apx-agent") if isinstance(sources, dict) else None
    if not isinstance(apx_source, dict):
        # No path/editable override — registry install handles it.
        return None
    raw_path = apx_source.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        # Some other override (git, url, workspace). We don't manage those.
        return None

    # Two shapes of [tool.uv.sources].apx-agent we recognise:
    #
    # 1. Wheel-pinned: { path = "./apx_agent-X.Y.Z.whl" } — deploy-correct
    #    pyproject. We build the wheel if missing.
    #
    # 2. Editable parent: { path = "../..", editable = true } — local-dev
    #    correct pyproject. We build the wheel + return the path so the
    #    caller can rewrite .build/pyproject.toml to use the wheel for
    #    the deployed container.
    raw_target = (cwd / raw_path).resolve()
    expected_name: str | None = None
    is_editable_dir = bool(apx_source.get("editable")) or raw_target.is_dir()

    if is_editable_dir:
        # raw_target should be the apx-agent source root. Resolve version
        # from its pyproject and synthesize the expected wheel filename.
        sub_pyproject = raw_target / "pyproject.toml"
        if sub_pyproject.exists():
            try:
                sub_doc = tomllib.loads(sub_pyproject.read_text())
                src_ver = str(sub_doc.get("project", {}).get("version") or "")
            except Exception:
                src_ver = ""
        else:
            src_ver = ""
        if src_ver:
            expected_name = f"apx_agent-{src_ver}-py3-none-any.whl"
            wheel_target = cwd / expected_name
        else:
            wheel_target = cwd / "apx_agent-0.0.0-py3-none-any.whl"  # fallback
    else:
        # Wheel-pinned shape.
        wheel_target = raw_target
        expected_name = wheel_target.name

    for stale_wheel in cwd.glob("apx_agent-*.whl"):
        if stale_wheel == wheel_target:
            continue
        if stale_wheel.is_symlink():
            raise click.ClickException(
                f"refusing to remove symlinked stale wheel: {stale_wheel}"
            )
        stale_wheel.unlink()

    if wheel_target.exists() and not is_editable_dir:
        click.echo(
            f"  apx-agent wheel already staged: {wheel_target.name}", err=True,
        )
        return wheel_target

    # Wheel is missing — locate the apx-agent source root.
    source_root: Path | None = None
    if is_editable_dir and raw_target.is_dir():
        # The editable path IS the source root (validated by checking for
        # the marker + apx-agent name).
        marker = raw_target / "src" / "apx_agent" / "__init__.py"
        sub_pyproject = raw_target / "pyproject.toml"
        if marker.exists() and sub_pyproject.exists():
            try:
                sub_doc = tomllib.loads(sub_pyproject.read_text())
                if sub_doc.get("project", {}).get("name") == "apx-agent":
                    source_root = raw_target
            except Exception:
                pass
    if source_root is None:
        # Walk up from cwd as a fallback (covers the wheel-pinned shape).
        for parent in (cwd, *cwd.parents):
            marker = parent / "src" / "apx_agent" / "__init__.py"
            sub_pyproject = parent / "pyproject.toml"
            if not (marker.exists() and sub_pyproject.exists()):
                continue
            try:
                sub_doc = tomllib.loads(sub_pyproject.read_text())
            except Exception:
                continue
            if sub_doc.get("project", {}).get("name") == "apx-agent":
                source_root = parent
                break

    if source_root is None:
        raise click.ClickException(
            "pyproject.toml references a local apx-agent wheel at "
            f"{raw_path!r} but no wheel was found there, and no apx-agent "
            "source root could be located by walking up from the current "
            "directory.\n\n"
            "Manual workaround:\n"
            "  cd <apx-agent source root>\n"
            "  uv build --wheel\n"
            f"  cp dist/{expected_name} {cwd}/\n"
            "Or re-run with --no-auto-build-wheel after staging the wheel "
            "yourself."
        )

    # Sanity-check the source root version against the wheel filename so we
    # don't silently produce a deploy where pyproject.toml points at a wheel
    # that doesn't exist after the build.
    src_version = source_root.joinpath("pyproject.toml")
    try:
        src_doc = tomllib.loads(src_version.read_text())
        src_ver = str(src_doc.get("project", {}).get("version") or "")
    except Exception:
        src_ver = ""
    if src_ver and expected_name and src_ver not in expected_name:
        raise click.ClickException(
            f"apx-agent source root at {source_root} has version "
            f"{src_ver!r}, but pyproject.toml at {pyproject_path} "
            f"references {expected_name!r}.\n\n"
            "Update [tool.uv.sources].apx-agent.path to point at "
            f"./apx_agent-{src_ver}-py3-none-any.whl, then re-run apx-agent "
            "deploy."
        )

    click.echo(f"  uv build --wheel (in {source_root})", err=True)
    proc = subprocess.run(
        ["uv", "build", "--wheel"],
        cwd=str(source_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise click.ClickException(
            f"`uv build --wheel` failed in {source_root} "
            f"(exit {proc.returncode}).\n\n"
            f"stderr tail:\n{_tail_lines(proc.stderr or proc.stdout)}\n\n"
            "Manual workaround:\n"
            f"  cd {source_root}\n"
            "  uv build --wheel\n"
            f"  cp dist/apx_agent-*.whl {cwd}/"
        )

    dist_dir = source_root / "dist"
    if expected_name is None:
        # Dynamic (hatch-vcs) version: the wheel name isn't knowable before the
        # build, so resolve it from what was actually produced (newest wheel).
        produced = sorted(
            dist_dir.glob("apx_agent-*.whl"), key=lambda p: p.stat().st_mtime
        )
        if not produced:
            raise click.ClickException(
                f"`uv build --wheel` succeeded in {source_root} but produced no "
                f"apx_agent-*.whl in {dist_dir}."
            )
        built = produced[-1]
        wheel_target = cwd / built.name
    else:
        built = dist_dir / expected_name
        if not built.exists():
            # Build succeeded but the produced wheel doesn't match the name
            # pyproject expects. List what's in dist/ so the user can spot it.
            found = sorted(p.name for p in dist_dir.glob("apx_agent-*.whl"))
            raise click.ClickException(
                f"`uv build --wheel` produced wheels in {dist_dir} but none "
                f"matched the expected name {expected_name!r}.\n"
                f"Found: {found}\n"
                f"Update [tool.uv.sources].apx-agent.path in {pyproject_path} "
                "to point at one of these filenames, then re-run."
            )

    shutil.copy2(built, wheel_target)
    return wheel_target


def _apx_git_requirement(pyproject_text: str) -> str | None:
    """The ``apx-agent @ git+…`` entry in ``[project].dependencies`` (the outside-repo scaffold default)."""
    import tomllib

    from packaging.requirements import Requirement

    for raw in tomllib.loads(pyproject_text).get("project", {}).get("dependencies", []):
        req = Requirement(raw)
        if req.name == "apx-agent" and req.url is not None and req.url.startswith("git+"):
            return raw
    return None


def _build_git_apx_wheel(cwd: Path) -> Path | None:
    """Build the apx-agent wheel from the git URL pinned in ``cwd/pyproject.toml`` (#1069).

    App Space installs only through the managed package proxies, so a space deploy
    ships this wheel and ``_stage_build_manifest`` re-points ``.build/`` at it.
    Returns ``None`` when the project does not install apx-agent from git.
    """
    from urllib.parse import parse_qs, urlparse

    from packaging.requirements import Requirement

    pyproject = cwd / "pyproject.toml"
    raw = _apx_git_requirement(pyproject.read_text()) if pyproject.is_file() else None
    if raw is None:
        return None
    url = urlparse(cast(str, Requirement(raw).url).removeprefix("git+"))
    repo_path, _, rev = url.path.partition("@")
    repo = url._replace(path=repo_path, fragment="").geturl()
    subdirectory = parse_qs(url.fragment).get("subdirectory", ["."])[0]
    with tempfile.TemporaryDirectory() as tmp:
        clone, out = Path(tmp) / "src", Path(tmp) / "dist"
        commands = [["git", "clone", "--quiet", repo, str(clone)]]
        if rev:
            commands.append(["git", "-C", str(clone), "checkout", "--quiet", rev])
        commands.append(["uv", "build", "--wheel", "--out-dir", str(out), str(clone / subdirectory)])
        click.echo(f"  building apx-agent wheel from {repo}@{rev or 'HEAD'} for App Space", err=True)
        for cmd in commands:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise click.ClickException(
                    f"`{' '.join(cmd)}` failed (exit {proc.returncode}) while building the apx-agent wheel "
                    f"App Space requires instead of {raw!r}.\nstderr tail:\n{_tail_lines(proc.stderr or proc.stdout)}")
        built = sorted(out.glob("apx_agent-*.whl"))
        if len(built) != 1:
            raise click.ClickException(f"`uv build --wheel` produced {len(built)} apx_agent wheels from {repo}@{rev}; expected one.")
        for stale in cwd.glob("apx_agent-*.whl"):
            stale.unlink()
        return Path(shutil.copy2(built[0], cwd / built[0].name))


def _run_bundle_artifacts(cwd: Path) -> None:
    """Execute the bundle's ``artifacts.default.build`` script before validate.

    ``databricks bundle validate`` fails with ``stat .build: no such file
    or directory`` when artifacts haven't been pre-built. The artifacts
    block DOES run on ``bundle deploy``, but we want validation to also
    pass — and the build script also needs to copy the apx-agent wheel
    we just built into ``.build/``.

    Implementation: read ``databricks.yml``, walk to
    ``artifacts.default.build``, extract the POSIX shell script body, execute
    it via the first available ``bash`` or ``sh`` with ``cwd=cwd``. On failure,
    raise
    ``click.ClickException`` with the script output. If the
    ``artifacts.default.build`` block is missing, return silently — the
    project doesn't need pre-build.
    """
    doc = _read_databricks_yml(cwd)
    artifacts = doc.get("artifacts") or {}
    if not isinstance(artifacts, dict):
        return
    default = artifacts.get("default") or {}
    if not isinstance(default, dict):
        return
    script = default.get("build")
    if not isinstance(script, str) or not script.strip():
        return

    shell = shutil.which("bash") or shutil.which("sh")
    if shell is None:
        raise click.ClickException(
            "`artifacts.default.build` requires a POSIX shell (`sh` or `bash`) "
            "available on PATH."
        )

    proc = subprocess.run(
        [shell, "-c", script],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise click.ClickException(
            "`artifacts.default.build` script failed "
            f"(exit {proc.returncode}).\n\n"
            f"stderr tail:\n{_tail_lines(proc.stderr or proc.stdout)}\n\n"
            "Re-run with --no-auto-build-wheel if you'd rather pre-build "
            "the .build directory by hand."
        )




def _local_file_dependencies(doc: dict[str, Any]) -> list[str]:
    """``[project]`` requirements pinned to a local ``file:`` URL, which no App container can resolve (#1175)."""
    project = doc.get("project", {})
    requirements = [*project.get("dependencies", []), *(r for group in project.get("optional-dependencies", {}).values() for r in group)]
    return [r for r in requirements if re.search(r"@\s*file:", r)]


def _stage_build_manifest(
    build_dir: Path, wheel_path: Path | None,
) -> None:
    """Stage the dependency manifest (``pyproject.toml`` + ``uv.lock``) into ``.build/``.

    The bundle ``artifacts.build`` script deliberately does NOT copy
    ``pyproject.toml`` / ``uv.lock`` — ``apx-agent agents deploy`` owns staging the
    deploy-correct versions here. Without them the Databricks Apps container
    has no dependency manifest and falls back to the base image's packages
    (notably an older ``mlflow`` lacking ``mlflow.genai.agent_server``), so the
    app 502s on startup (issue #116).

    Two install shapes:

    - **wheel_path is None** (git+https / PyPI install — the scaffold default
      outside the framework repo): the deps already resolve remotely, so copy
      the source ``pyproject.toml`` + ``uv.lock`` into ``.build/`` verbatim.
      If the source has no ``uv.lock``, stage ``pyproject.toml`` alone and let
      the container re-resolve.

    - **wheel_path set** (editable/local install — inside the framework repo):
      the App container can't resolve ``..``, so rewrite the staged
      ``pyproject.toml`` to point at the bundled wheel and regenerate
      ``uv.lock`` against it. An App Space deploy of a git+https project
      also lands here, with the wheel built from that git URL (#1069).

    Either way the staged ``uv.lock`` is sanitized to public PyPI so the
    container's ``uv sync`` doesn't hit the internal proxy.
    """
    import shutil
    import tomllib

    source = build_dir.parent / "pyproject.toml"
    local = _local_file_dependencies(tomllib.loads(source.read_text())) if source.is_file() else []
    if local:
        # Only a [tool.uv.sources] path gets a wheel built and the manifest rewritten (_ensure_apx_wheel).
        raise click.ClickException(
            "pyproject.toml pins dependencies to local file: URLs the App cannot resolve: "
            + "; ".join(local)
            + ". Declare a local checkout in [tool.uv.sources] instead "
            "(e.g. apx-agent = { path = \"/path/to/apx-agent/python\", editable = true }) and depend on the "
            "plain name; deploy builds a wheel from it."
        )

    if wheel_path is None:
        # git+https / PyPI install: stage source manifest verbatim. The deps
        # resolve from the remote URL pinned in pyproject; no rewrite needed.
        source_pyproject = build_dir.parent / "pyproject.toml"
        if not source_pyproject.exists():
            return
        pyproject = build_dir / "pyproject.toml"
        shutil.copy2(source_pyproject, pyproject)
        click.echo("  staged .build/pyproject.toml (git+https install)", err=True)

        source_lock = build_dir.parent / "uv.lock"
        lockfile = build_dir / "uv.lock"
        if source_lock.exists():
            shutil.copy2(source_lock, lockfile)
            click.echo("  staged .build/uv.lock", err=True)
            if _sanitize_uv_lock(lockfile):
                click.echo("  sanitized .build/uv.lock → public PyPI", err=True)
            _warn_unknown_lock_mirrors(lockfile)
        else:
            click.echo(
                "  no source uv.lock — container will re-resolve from pyproject",
                err=True,
            )
        return

    import subprocess

    try:
        import tomllib  # py>=3.11
    except ImportError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]

    pyproject = build_dir / "pyproject.toml"
    # Always read from the SOURCE pyproject.toml when wheel_path is set.
    # A stale .build/pyproject.toml from a prior deploy already has a .whl
    # path, causing has_editable=False and skipping the rewrite — leaving
    # the old wheel version pinned indefinitely.
    source_pyproject = build_dir.parent / "pyproject.toml"
    if source_pyproject.exists():
        text = source_pyproject.read_text()
    elif pyproject.exists():
        text = pyproject.read_text()
    else:
        return
    try:
        doc = tomllib.loads(text)
    except Exception:
        return

    # Always write .build/pyproject.toml from the source so bundle deploy's
    # re-run of the artifacts script (which no longer copies pyproject.toml)
    # leaves the correct wheel-pinned version in place.
    sources = doc.get("tool", {}).get("uv", {}).get("sources", {})
    apx_source = sources.get("apx-agent") if isinstance(sources, dict) else None
    has_editable = (
        isinstance(apx_source, dict)
        and isinstance(apx_source.get("path"), str)
        and not apx_source["path"].endswith(".whl")
    )

    wheel_rel = f"./{wheel_path.name}"
    if has_editable:
        # Swap the editable line for the wheel path in-place, preserving
        # comments and ordering.
        new_block = f'apx-agent = {{ path = "{wheel_rel}" }}'
        lines = text.splitlines()
        swapped = False
        for i, line in enumerate(lines):
            stripped = line.lstrip()
            if stripped.startswith("apx-agent ") and "=" in stripped and "{" in stripped:
                lines[i] = new_block
                swapped = True
                break
        if swapped:
            text = "\n".join(lines) + "\n"
            click.echo(
                f"  rewrote .build/pyproject.toml: apx-agent -> {wheel_rel}", err=True,
            )
    git_requirement = _apx_git_requirement(text)
    if git_requirement is not None:
        # A space deploy ships the wheel built from this git URL (#1069): drop the
        # URL from the dependency and source apx-agent from the bundled wheel.
        from packaging.requirements import Requirement

        requirement = Requirement(git_requirement)
        requirement.url = None
        text = text.replace(git_requirement, str(requirement), 1)
        new_block = f'apx-agent = {{ path = "{wheel_rel}" }}'
        text, found = re.subn(r"^\[tool\.uv\.sources\][ \t]*$", f"[tool.uv.sources]\n{new_block}", text, count=1, flags=re.M)
        if not found:
            text = text.rstrip("\n") + f"\n\n[tool.uv.sources]\n{new_block}\n"
        click.echo(f"  rewrote .build/pyproject.toml: apx-agent git URL -> {wheel_rel}", err=True)

    pyproject.write_text(text)

    # Make sure the wheel is staged in .build/ alongside the pyproject.
    # Always copy: hatch-vcs dirty versions carry only a date, so a stale wheel
    # from an earlier deploy can share the name while its code differs.
    shutil.copy2(wheel_path, build_dir / wheel_path.name)

    # Regenerate uv.lock inside .build/ against the rewritten pyproject.
    # UV_FROZEN is unset only for this call: a frozen environment would make
    # the regeneration fail or no-op. The rest of the frozen gate stays on.
    lockfile = build_dir / "uv.lock"
    if lockfile.exists():
        lockfile.unlink()
    lock_env = os.environ.copy()
    lock_env.pop("UV_FROZEN", None)
    proc = subprocess.run(
        ["uv", "lock"], cwd=str(build_dir),
        capture_output=True, text=True, check=False, env=lock_env,
    )
    if proc.returncode != 0:
        raise click.ClickException(
            f"`uv lock` failed in {build_dir} after rewriting pyproject "
            f"(exit {proc.returncode}).\nstderr tail:\n"
            f"{_tail_lines(proc.stderr or proc.stdout)}"
        )
    click.echo("  regenerated .build/uv.lock", err=True)
    if _sanitize_uv_lock(lockfile):
        click.echo("  sanitized .build/uv.lock → public PyPI", err=True)
    _warn_unknown_lock_mirrors(lockfile)


def _ensure_experiment_id(
    profile: str | None,
    bundle_name: str,
    bundle_target: str,
    env_value: str | None,
    catalog_name: str | None = None,
    schema_name: str | None = None,
    table_prefix: str | None = None,
) -> str | None:
    """Resolve an MLflow experiment id for `--var mlflow_experiment_id=...`.

    Lookup order:
      1. ``env_value`` (anything the caller already provided via --var)
      2. Local ``.env`` if it has ``MLFLOW_EXPERIMENT_ID``
      3. Look up by canonical path ``/Users/<user>/<bundle_name>-<target>``;
         create it if missing, binding UC trace storage when catalog/schema
         are declared.
      4. Return ``None`` on failure (deploy proceeds without experiment).
    """
    import json as _json
    import subprocess

    if env_value:
        return env_value

    # Step 2: .env in cwd
    env_file = Path.cwd() / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("MLFLOW_EXPERIMENT_ID="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val

    # Step 3: lookup / create via databricks CLI
    cmd_user = ["databricks", "current-user", "me", "--output", "json"]
    if profile:
        cmd_user += ["--profile", profile]
    try:
        proc = subprocess.run(cmd_user, capture_output=True, text=True, check=True)
        me = _json.loads(proc.stdout)
    except Exception as exc:
        click.echo(
            f"# could not resolve current user for experiment auto-create: {exc}",
            err=True,
        )
        return None

    email = None
    for entry in me.get("emails") or []:
        if entry.get("primary") and entry.get("value"):
            email = entry["value"]
            break
    email = email or me.get("userName")
    if not email:
        return None

    exp_path = f"/Users/{email}/{bundle_name}-{bundle_target}"

    if catalog_name and schema_name:
        old_profile = os.environ.get("DATABRICKS_CONFIG_PROFILE")
        try:
            if profile:
                os.environ["DATABRICKS_CONFIG_PROFILE"] = profile
            from .bootstrap import _ensure_experiment
            with contextlib.redirect_stdout(sys.stderr):
                eid = _ensure_experiment(
                    exp_path,
                    "databricks",
                    catalog_name=catalog_name,
                    schema_name=schema_name,
                    table_prefix=table_prefix,
                )
            click.echo(f"  using UC-backed experiment: {exp_path} (id={eid})", err=True)
            return str(eid)
        except (Exception, SystemExit) as exc:
            click.echo(
                "# could not bind MLflow experiment to UC trace storage "
                f"{catalog_name}.{schema_name}: {exc}",
                err=True,
            )
            return None
        finally:
            if profile:
                if old_profile is None:
                    os.environ.pop("DATABRICKS_CONFIG_PROFILE", None)
                else:
                    os.environ["DATABRICKS_CONFIG_PROFILE"] = old_profile

    # get-by-name (use --json to suppress the auto-error on miss)
    get_cmd = [
        "databricks", "experiments", "get-by-name", exp_path, "--output", "json",
    ]
    if profile:
        get_cmd += ["--profile", profile]
    proc = subprocess.run(get_cmd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        try:
            data = _json.loads(proc.stdout)
            eid = data.get("experiment", {}).get("experiment_id") or data.get("experiment_id")
            if eid:
                click.echo(f"  reusing experiment: {exp_path} (id={eid})", err=True)
                return str(eid)
        except Exception:
            pass

    # Create
    create_cmd = ["databricks", "experiments", "create-experiment", exp_path, "--output", "json"]
    if profile:
        create_cmd += ["--profile", profile]
    proc = subprocess.run(create_cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        click.echo(
            f"# experiment create failed for {exp_path}: "
            f"{_tail_lines(proc.stderr or proc.stdout, 3)}",
            err=True,
        )
        return None
    try:
        data = _json.loads(proc.stdout)
        eid = data.get("experiment_id")
        if eid:
            click.echo(f"  created experiment: {exp_path} (id={eid})", err=True)
            return str(eid)
    except Exception:
        pass
    return None


def _bundle_var_value(vars: tuple[str, ...], name: str) -> str | None:
    prefix = f"{name}="
    for value in vars:
        if value.startswith(prefix):
            return value.split("=", 1)[1].strip() or None
    return None


def _bundle_declared_var_value(
    doc: dict[str, Any],
    bundle_target: str,
    vars: tuple[str, ...],
    name: str,
) -> str | None:
    explicit = _bundle_var_value(vars, name)
    if explicit is not None:
        return explicit
    target = doc.get("targets")
    if isinstance(target, dict):
        target_vars = target.get(bundle_target)
        if isinstance(target_vars, dict):
            variables = target_vars.get("variables")
            if isinstance(variables, dict) and name in variables:
                value = variables[name]
                if isinstance(value, dict):
                    value = value.get("default")
                if isinstance(value, str) and value.strip() and "${" not in value:
                    return value.strip()
    variables = doc.get("variables")
    if isinstance(variables, dict):
        value = variables.get(name)
        if isinstance(value, dict):
            value = value.get("default")
        if isinstance(value, str) and value.strip() and "${" not in value:
            return value.strip()
    return None


def _apx_name_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_") or "agent"


def _apx_trace_table_prefix(name: str) -> str:
    return f"apx_{_apx_name_slug(name)}"


def _grant_experiment_to_sp(
    experiment_id: str,
    sp_client_id: str,
    *,
    profile: str | None,
) -> bool:
    """Grant the app's service principal ``CAN_MANAGE`` on the tracing experiment.

    ``apx-agent agents deploy`` creates the experiment under the deploying user, but the
    deployed app runs as its service principal — which can't access that
    experiment, so every span is dropped. Granting the SP ``CAN_MANAGE`` via
    the permissions API lets tracing land. Idempotent.

    Best-effort: any failure (non-zero exit, missing CLI, etc.) is logged to
    stderr and swallowed — never fail the deploy on the grant. Returns ``True``
    only when the grant succeeded.
    """
    import subprocess

    acl = {
        "access_control_list": [
            {
                "service_principal_name": sp_client_id,
                "permission_level": "CAN_MANAGE",
            }
        ]
    }
    cmd = [
        "databricks",
        "api",
        "patch",
        f"/api/2.0/permissions/experiments/{experiment_id}",
        "--json",
        json.dumps(acl),
    ]
    if profile:
        cmd += ["--profile", profile]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            click.echo(
                "# could not grant app SP access to tracing experiment "
                f"{experiment_id}: {_tail_lines(proc.stderr or proc.stdout, 3)}",
                err=True,
            )
            return False
        return True
    except Exception as exc:
        click.echo(
            "# could not grant app SP access to tracing experiment "
            f"{experiment_id}: {exc}",
            err=True,
        )
        return False


def _quote_uc_part(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _grant_trace_uc_tables_to_sp(
    experiment_id: str,
    sp_client_id: str,
    *,
    profile: str | None,
    warehouse_id: str | None = None,
) -> bool:
    wh_id = warehouse_id or os.environ.get("MLFLOW_TRACING_SQL_WAREHOUSE_ID")
    if not wh_id:
        click.echo(
            "# skipping UC trace table grants: set MLFLOW_TRACING_SQL_WAREHOUSE_ID "
            "so the app SP can write UC-backed traces",
            err=True,
        )
        return False

    get_proc = _run_databricks_cmd(
        ["experiments", "get-experiment", experiment_id, "-o", "json"], profile=profile,
    )
    if get_proc.returncode != 0:
        click.echo(
            "# could not inspect tracing experiment for UC grants: "
            f"{_tail_lines(get_proc.stderr or get_proc.stdout, 3)}",
            err=True,
        )
        return False
    try:
        payload = json.loads(get_proc.stdout)
        tags = payload.get("experiment", {}).get("tags") or []
        dest = next(
            (
                t.get("value")
                for t in tags
                if t.get("key") == "mlflow.experiment.databricksTraceDestinationPath"
            ),
            "",
        )
        catalog, schema, prefix = str(dest).split(".", 2)
    except Exception:
        return False

    principal = _quote_uc_part(sp_client_id)
    statements = [
        f"GRANT USE CATALOG ON CATALOG {_quote_uc_part(catalog)} TO {principal}",
        f"GRANT USE SCHEMA ON SCHEMA {_quote_uc_part(catalog)}.{_quote_uc_part(schema)} TO {principal}",
    ]
    for suffix in ("otel_spans", "otel_logs", "otel_metrics", "otel_annotations"):
        table = f"{prefix}_{suffix}"
        statements.append(
            "GRANT SELECT, MODIFY ON TABLE "
            f"{_quote_uc_part(catalog)}.{_quote_uc_part(schema)}.{_quote_uc_part(table)} "
            f"TO {principal}"
        )
    for table in (
        f"{prefix}_trace_metadata",
        f"{prefix}_trace_unified",
        "apx_agent_timeline",
    ):
        statements.append(
            "GRANT SELECT ON TABLE "
            f"{_quote_uc_part(catalog)}.{_quote_uc_part(schema)}.{_quote_uc_part(table)} "
            f"TO {principal}"
        )
    statements.append(
        "GRANT SELECT, MODIFY ON TABLE "
        f"{_quote_uc_part(catalog)}.{_quote_uc_part(schema)}."
        f"{_quote_uc_part('apx_agent_events')} TO {principal}"
    )

    ok = True
    for stmt in statements:
        proc = _run_databricks_cmd(
            ["experimental", "aitools", "tools", "query", "--warehouse", wh_id, stmt],
            profile=profile,
        )
        if proc.returncode != 0:
            ok = False
            click.echo(
                "# could not grant app SP UC trace permission: "
                f"{_tail_lines(proc.stderr or proc.stdout, 2)}",
                err=True,
            )
    return ok


def _check_readyz(
    app_url: str,
    *,
    profile: str | None,
    attempts: int = 5,
    delay_s: float = 6.0,
) -> _ReadyzResult:
    """Call the deployed app's ``/readyz`` capability self-test.

    Mints a short-lived bearer token via ``databricks auth token`` (Databricks
    Apps require auth) and issues an authenticated ``GET <app_url>/readyz``.
    ``/readyz`` returns HTTP 200 ``{"status":"ready",...}`` when the agent
    answers + traces, and HTTP 503 ``{"status":"degraded",...}`` otherwise —
    both are valid JSON bodies to parse.

    Returns ``(status == "ready", checks_dict)``. The app may need a few
    seconds after RUNNING before ``/readyz`` (which runs the agent) responds,
    so we retry up to ``attempts`` times with ``delay_s`` between — but a
    *parseable* response (ready OR degraded) returns immediately; only an
    unreachable / unparseable endpoint triggers a retry. A gateway HTML page
    (the HTTP 202 returned while a stopped App is waking) is unparseable: it
    is retried, then reported with its status and content type rather than a
    generic unreachable error. On total failure, returns
    ``(False, {"error": "<short>"})``.

    Best-effort and self-contained: never raises — the CALLER decides whether
    a not-ready result should fail the deploy. The bearer token is NEVER
    logged or echoed.
    """
    import json as _json
    import time as _time
    import urllib.error
    import urllib.request

    # Mint a bearer token through the established CLI seam. Never log it.
    token: str | None = None
    try:
        tok_proc = _run_databricks_cmd(["auth", "token", "--output", "json"], profile=profile)
        if getattr(tok_proc, "returncode", 1) == 0 and tok_proc.stdout:
            token = (_json.loads(tok_proc.stdout) or {}).get("access_token")
    except Exception as exc:  # pragma: no cover — defensive
        return _ReadyzResult(is_ready=False, checks={"error": f"could not mint token: {str(exc)[:120]}"})
    if not token:
        return _ReadyzResult(is_ready=False, checks={"error": "could not mint databricks auth token"})

    url = app_url.rstrip("/") + "/readyz"
    last_error = "unreachable"
    for attempt in range(max(1, attempts)):
        status_code: int | None = None
        content_type = ""
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                status_code = getattr(resp, "status", None)
                headers = getattr(resp, "headers", None)
                content_type = headers.get("Content-Type", "") if headers is not None else ""
                raw = resp.read()
        except urllib.error.HTTPError as http_err:
            # 503 (degraded) and a waking App's 202 HTML both arrive as
            # HTTPError. The body is readable off the error itself.
            status_code = http_err.code
            content_type = http_err.headers.get("Content-Type", "") if http_err.headers else ""
            try:
                raw = http_err.read()
            except Exception:
                raw = b""
        except Exception as exc:
            last_error = str(exc)[:120]
            raw = b""

        if raw:
            try:
                data = _json.loads(raw)
            except Exception:
                data = None
            if isinstance(data, dict) and "status" in data:
                checks = data.get("checks")
                if not isinstance(checks, dict):
                    checks = {k: v for k, v in data.items() if k != "checks"}
                return _ReadyzResult(is_ready=data.get("status") == "ready", checks=checks)
            if status_code is not None:
                media = content_type.split(";", 1)[0].strip().lower() or "unknown"
                last_error = f"HTTP {status_code} {media}"

        # Unreachable / unparseable — back off and retry. Do not treat gateway
        # HTML as application readiness.
        if attempt < max(1, attempts) - 1 and delay_s > 0:
            _time.sleep(delay_s)

    return _ReadyzResult(is_ready=False, checks={"error": f"readyz unreachable: {last_error}"})


def _native_execution_completed(body: Any) -> str | list[Any] | None:
    """Return the assistant text when a native invocation completed, else None.

    DurableAgentServer wraps the handler result in ``output``. The handler
    reports ``status`` plus serialized LangChain messages. An interrupted or
    empty turn is not an execution proof.
    """
    if not isinstance(body, dict):
        return None
    output = body.get("output")
    if not isinstance(output, dict) or output.get("status") != "completed":
        return None
    messages = output.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    last = messages[-1]
    if not isinstance(last, dict):
        return None
    content = last.get("content")
    role = last.get("type") or last.get("role")
    if role not in ("ai", "assistant") or last.get("tool_calls"):
        return None
    if isinstance(content, list):
        return content if any(isinstance(part, dict) and part.get("type") == "text"
                              and isinstance(part.get("text"), str) and part["text"] for part in content) else None
    if not isinstance(content, str) or not content:
        return None
    return content


def _native_session_has_message(checkpoint: Any, content: str | list[Any]) -> bool:
    """True when a LangGraph checkpoint stores this assistant text."""
    if checkpoint is None:
        return False
    values = getattr(checkpoint, "checkpoint", None)
    if not isinstance(values, dict):
        return False
    messages = (values.get("channel_values") or {}).get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        text = getattr(message, "content", None)
        role = getattr(message, "type", None)
        if role == "ai" and text == content:
            return True
    return False


def _prepare_native_smoke_input(agent: Any, path: Path | None, *, readyz_gate: bool) -> dict[str, Any] | None:
    """Validate local domain input before staging or provisioning any resource."""
    from ._native_input import input_leaf, native_data_part

    schema = getattr(input_leaf(agent), "_input_schema", None)
    if path is None:
        if schema is not None and readyz_gate:
            raise click.ClickException("Typed native execution requires --smoke-input PATH containing a valid JSON domain object.")
        return None
    if not readyz_gate:
        raise click.ClickException("--smoke-input requires the readiness/execution gate to be enabled.")
    if schema is None:
        raise click.ClickException("--smoke-input requires a declared input_schema.")
    try:
        with path.open("rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536:
            raise ValueError("input exceeds 64 KiB")
        part = native_data_part(schema, json.loads(raw))
    except ValueError as exc:
        raise click.ClickException(f"Invalid --smoke-input: {exc}") from None
    except (OSError, RecursionError):
        raise click.ClickException("Invalid --smoke-input: expected a JSON domain object matching input_schema within the native 64 KiB limit.") from None
    return {"messages": [], "apx_data_parts": [part]}


def _check_native_execution(
    app_url: str,
    *,
    profile: str | None,
    session_store: str | None,
    smoke_input: dict[str, Any] | None = None,
    smoke_agent: Any = None,
) -> _NativeExecutionSmoke:
    """POST one ChatAgent invocation after native ``/readyz`` is durable.

    ``/readyz`` stays a store probe. This is the separate execution smoke: the
    deployed app must return a completed assistant message. When the deploy
    knows the managed session store, the session this invocation wrote is read
    back through the SDK saver. The bearer token is never logged. Never raises.
    A composite binds the store for its session_keys state, never a graph
    checkpointer (inspect_target), so only an LlmAgent's turn is read back.
    """
    from ._agents import LlmAgent

    checkpointed = smoke_agent is None or isinstance(smoke_agent, LlmAgent)
    import json as _json
    import urllib.error
    import urllib.request
    import uuid

    token: str | None = None
    try:
        tok_proc = _run_databricks_cmd(["auth", "token", "--output", "json"], profile=profile)
        if getattr(tok_proc, "returncode", 1) == 0 and tok_proc.stdout:
            token = (_json.loads(tok_proc.stdout) or {}).get("access_token")
    except Exception as exc:  # pragma: no cover — defensive
        return _NativeExecutionSmoke(completed=False, detail=f"could not mint token: {str(exc)[:120]}", readback=False)
    if not token:
        return _NativeExecutionSmoke(completed=False, detail="could not mint databricks auth token", readback=False)

    invocation_id = str(uuid.uuid4())
    session_id = f"apx-deploy-smoke-{invocation_id}"
    payload = {
        "id": invocation_id,
        "session_id": session_id,
        "input": smoke_input if smoke_input is not None else {"messages": [{"role": "user", "content": "Reply with the single word pong."}]},
    }
    url = app_url.rstrip("/") + "/api/invocations"
    raw = b""
    status = 0
    try:
        req = urllib.request.Request(
            url,
            data=_json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
            status = getattr(resp, "status", 200)
            raw = resp.read()
    except urllib.error.HTTPError as http_err:
        status = http_err.code
        try:
            raw = http_err.read()
        except Exception:
            raw = b""
    except Exception as exc:
        return _NativeExecutionSmoke(completed=False, detail=f"invocation unreachable: {str(exc)[:160]}", readback=False)

    try:
        body = _json.loads(raw) if raw else None
    except Exception:
        body = None
    content = _native_execution_completed(body)
    if content is None or not isinstance(body, dict):
        snippet = "typed response omitted" if smoke_input is not None else (raw.decode("utf-8", errors="replace")[:160] if raw else "empty body")
        return _NativeExecutionSmoke(
            completed=False,
            detail=f"invocation HTTP {status} did not return a completed assistant message: {snippet}",
            readback=False,
        )
    if smoke_agent is not None:
        from ._agents import SequentialAgent
        from ._a2a_models import data_parts

        while isinstance(smoke_agent, SequentialAgent):
            smoke_agent = smoke_agent._agents[-1]
        schema = getattr(smoke_agent, "_output_schema", None)
        if schema is not None:
            try:
                if schema.model_json_schema().get("type") == "object":
                    parts = data_parts(body["output"]["messages"][-1].get("additional_kwargs"))
                    if len(parts) != 1:
                        raise ValueError("Expected one typed output artifact")
                    encoded = _json.dumps(parts[0]["data"], allow_nan=False)
                else:
                    encoded = content if isinstance(content, str) else "".join(part["text"] for part in content if isinstance(part, dict) and part.get("type") == "text")
                schema.model_validate_json(encoded, strict=True)
            except Exception:
                return _NativeExecutionSmoke(completed=False, detail="invocation did not return a valid declared typed output", readback=False)
    if session_store is None or not checkpointed:
        return _NativeExecutionSmoke(completed=True, detail="assistant message returned", readback=False)

    checkpoint = body["output"].get("checkpoint")
    if (not isinstance(checkpoint, dict) or set(checkpoint) != {"thread_id"}
            or not isinstance(checkpoint["thread_id"], str) or re.fullmatch(r"[0-9a-f]{64}", checkpoint["thread_id"]) is None):
        return _NativeExecutionSmoke(completed=False, detail="invocation did not return its checkpoint coordinate", readback=False)
    try:
        from databricks.sdk import WorkspaceClient
        from databricks_agentkit.langgraph.session_store import DatabricksSessionStoreSaver

        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
        saver = DatabricksSessionStoreSaver(session_store, workspace_client=ws)
        key = checkpoint["thread_id"]
        saved = saver.get_tuple({"configurable": {"thread_id": key, "actor_id": key}})
    except Exception as exc:
        return _NativeExecutionSmoke(
            completed=False,
            detail=f"invocation answered but session store {session_store!r} was not readable: {str(exc)[:160]}",
            readback=False,
        )
    if not _native_session_has_message(saved, content):
        return _NativeExecutionSmoke(
            completed=False,
            detail=f"invocation answered but session store {session_store!r} did not contain the assistant message",
            readback=False,
        )
    return _NativeExecutionSmoke(completed=True, detail="assistant message returned and session read back", readback=True)


class _HostingReport(NamedTuple):
    """Platform placement reported by ``apps get``, plus idle behavior we did not watch.

    ``space`` and ``compute_size`` are copied from the app payload and stay
    ``None`` when Databricks omits them. Idle scale-down and wake stay
    unobserved: a ready app is not evidence that it later scaled to zero and
    came back.
    """
    space: str | None
    compute_size: str | None
    idle_scale_down_observed: None
    wake_observed: None


def _hosting_report(payload: dict[str, Any]) -> _HostingReport:
    """Copy reported placement. Never treat readiness as an idle/wake observation."""
    space = payload.get("space")
    compute_size = payload.get("compute_size")
    return _HostingReport(
        space=space if isinstance(space, str) else None,
        compute_size=compute_size if isinstance(compute_size, str) else None,
        idle_scale_down_observed=None,
        wake_observed=None,
    )


def _fetch_app_log_tail(app_name: str, *, profile: str | None, lines: int = 40) -> str:
    """Return the last *lines* of app stdout/stderr, or a fallback message on error.

    Never raises — called from an error path where we want best-effort context.
    """
    try:
        cmd = ["databricks", "apps", "logs", app_name]
        if profile:
            cmd.extend(["--profile", profile])
        import subprocess as _sp
        proc = _sp.run(cmd, check=False, capture_output=True, text=True, timeout=15)
        raw = (proc.stdout or "") + (proc.stderr or "")
        tail = [ln for ln in raw.splitlines() if ln.strip()][-lines:]
        if tail:
            return "\n".join(f"  {ln}" for ln in tail)
        return "  (no log output returned)"
    except Exception as exc:
        return f"  (could not fetch logs: {exc})"


def _preflight_databricks_cli() -> None:
    """Block deploy early if the Databricks CLI isn't installed."""
    from . import _doctor as _d

    result = _d.check_databricks_cli()
    if result.status is not _d.Status.OK:
        raise click.ClickException(
            _fix_msg(
                "`apx-agent agents deploy` needs the Databricks CLI.",
                result.detail,
                result.fix,
            )
        )


def _preflight_apps(cwd: Path, *, native: bool = False, durable: bool = False) -> None:
    """Verify the cwd looks like a scaffolded Apps project.

    Native projects need ``pyproject.toml`` and ``agent.py``. Bundle projects
    need ``databricks.yml``, plus ``agent.py`` when durable (the native runtime
    imports ``agent:agent``) or the legacy ``agent_server/`` otherwise.
    Raises ``click.ClickException`` with a friendly message on the first
    missing piece.
    """
    missing: list[str] = []
    if not native and not (cwd / "databricks.yml").exists():
        missing.append("databricks.yml")
    if not (cwd / "pyproject.toml").exists():
        missing.append("pyproject.toml")
    if native or durable:
        if not (cwd / "agent.py").is_file():
            missing.append("agent.py")
    elif not (cwd / "agent_server").is_dir():
        missing.append("agent_server/")
    if missing:
        msg = (
            "Pre-flight failed for --target apps. Missing in current "
            f"directory: {', '.join(missing)}."
        )
        if native or durable:
            msg += " Restore the native project's agent.py and pyproject.toml."
        elif (cwd / "app.py").exists() or (cwd / "agent.py").exists():
            # The flat agent.py/app.py layout was the Model Serving shape, which was removed.
            msg += (
                " This is the flat agent.py/app.py layout of the removed Model Serving "
                "target. Re-scaffold with `apx-agent agents scaffold <name> --target apps`, "
                "or declare target='durable_agent_server' on the agent for a native deploy."
            )
        else:
            msg += (
                " Run `apx-agent agents scaffold <name> --target apps` to generate "
                "the expected layout."
            )
        raise click.ClickException(msg)


def _validate_responses_agent_compiler() -> None:
    """Confirm mlflow.genai.agent_server is installed.

    The Apps deploy flow relies on ``compile_to_responses_agent`` at the
    deployed image level; the module-level import of ``_responses_agent``
    always succeeds (mlflow is lazy-imported). Check the real runtime dep
    (mlflow.genai) directly so a missing ``eval`` extra is caught at
    ``apx-agent agents deploy`` time rather than at first request.
    """
    try:
        import mlflow.genai.agent_server  # noqa: F401
    except ImportError as e:
        raise click.ClickException(
            "mlflow.genai.agent_server is not available — please install "
            "the eval extra: uv add 'apx-agent[eval]'. "
            f"(underlying error: {e})"
        ) from e


_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _parse_env_flag(raw: str) -> _EnvPair:
    """Parse one ``--env KEY=VALUE`` pair."""
    key, sep, value = raw.partition("=")
    if not sep or not _ENV_NAME_RE.fullmatch(key):
        raise click.ClickException(
            f"--env expects KEY=VALUE with an env-var-shaped KEY "
            f"([A-Za-z_][A-Za-z0-9_]*), got: {raw!r}"
        )
    return _EnvPair(name=key, value=value)


def _parse_secret_env_flag(raw: str) -> _SecretEnvRef:
    """Parse one ``--secret-env KEY=scope/key`` pair.

    The value side is a Databricks secret REFERENCE (scope/key), never the
    secret value itself.
    """
    key, sep, ref = raw.partition("=")
    scope, slash, secret_key = ref.partition("/")
    if (
        not sep or not slash or not scope or not secret_key
        or not _ENV_NAME_RE.fullmatch(key)
    ):
        raise click.ClickException(
            f"--secret-env expects KEY=scope/key (a Databricks secret "
            f"reference — never the secret value), got: {raw!r}"
        )
    return _SecretEnvRef(name=key, scope=scope, key=secret_key)


def _yaml_quoted(value: str) -> Any:
    """Force explicit double-quoting for a user-supplied string value.

    ruamel.yaml's round-trip dumper — unlike ``yaml.safe_dump`` — does not
    auto-quote plain scalars that YAML's implicit resolver would otherwise
    misread as a different type (``on``/``off``/``yes``/``no``/``true``/
    ``false``/``null``/numeric-looking strings). Left unquoted, an
    ``--env FLAG=on`` would round-trip back as the boolean ``True`` instead
    of the string ``"on"`` on the next read. Used for every free-text value
    (env names/values, secret scope/key) merged into databricks.yml.
    """
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

    return DoubleQuotedScalarString(value)


def _load_databricks_yml_roundtrip(cwd: Path) -> "tuple[Any, Any]":
    """Round-trip load ``databricks.yml`` for an in-place write-back.

    Returns ``(yml, doc)`` where ``doc`` can be mutated and written back with
    ``yml.dump(doc, path)`` without losing comments, quoting, or blank-line
    structure elsewhere in the file — unlike ``_read_databricks_yml``'s
    ``yaml.safe_load``/``yaml.safe_dump``, which silently reformats the
    entire file on every write (#527). Only used by the two merge writers
    below; every other ``databricks.yml`` reader in this file is read-only
    and keeps using ``_read_databricks_yml``.
    """
    from ruamel.yaml import YAML

    path = cwd / "databricks.yml"
    if not path.exists():
        raise click.ClickException(
            f"No databricks.yml found at {path}. "
            "--target apps expects a scaffolded Apps project — run "
            "`apx-agent agents scaffold <name> --target apps` first."
        )
    yml = YAML()
    yml.preserve_quotes = True
    try:
        doc = yml.load(path.read_text())
    except Exception as e:
        raise click.ClickException(f"Failed to parse databricks.yml: {e}") from e
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise click.ClickException(
            f"databricks.yml does not contain a mapping at the top level "
            f"(got {type(doc).__name__})."
        )
    return yml, doc


def _merge_env_into_databricks_yml(
    cwd: Path,
    *,
    bundle_key: str,
    env_pairs: list[_EnvPair],
    secret_env_pairs: list[_SecretEnvRef],
    log: Any,
) -> _EnvMergeResult:
    """Merge --env / --secret-env entries into ``resources.apps.<key>.config.env``.

    Plaintext ``--env`` is merged for the bundle upload then scrubbed by
    ``_scrub_plaintext_env_from_databricks_yml`` after deploy (peer URLs /
    tokens must not linger in source). ``--secret-env`` value_from refs
    persist. An entry whose ``name`` already exists in ``config.env`` is
    NEVER clobbered — it is skipped with a warning.

    ``--secret-env`` additionally declares a Databricks secret app resource
    (permission READ) and points the env entry at it via ``valueFrom``; only
    the scope/key reference is written, never a secret value. If a resource
    with the derived name already exists it is reused, not clobbered.
    """
    path = cwd / "databricks.yml"
    yml, doc = _load_databricks_yml_roundtrip(cwd)
    # resources.apps.<bundle_key> presence was already validated by
    # _resolve_app_name on this same document.
    app_block = doc["resources"]["apps"][bundle_key]
    config = app_block.setdefault("config", {})
    env_list = config.setdefault("env", [])
    existing_env = {
        e["name"] for e in env_list
        if isinstance(e, dict) and isinstance(e.get("name"), str)
    }

    env_added: list[str] = []
    secret_added: list[str] = []
    skipped: list[str] = []

    for name, value in env_pairs:
        if name in existing_env:
            skipped.append(name)
            continue
        env_list.append({"name": _yaml_quoted(name), "value": _yaml_quoted(value)})
        existing_env.add(name)
        env_added.append(name)

    resources: list[dict[str, Any]] = app_block.setdefault("resources", [])
    resource_names: set[str] = set()
    for entry in resources:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("name"), str):
            resource_names.add(entry["name"])
        for v in entry.values():
            if isinstance(v, dict) and isinstance(v.get("name"), str):
                resource_names.add(v["name"])

    for name, scope, secret_key in secret_env_pairs:
        if name in existing_env:
            skipped.append(name)
            continue
        res_name = "secret-" + name.lower().replace("_", "-")
        if res_name not in resource_names:
            resources.append({
                "name": res_name,
                "description": (
                    f"Secret backing the {name} env var "
                    "(added by apx-agent agents deploy --secret-env)."
                ),
                "secret": {
                    "scope": _yaml_quoted(scope),
                    "key": _yaml_quoted(secret_key),
                    "permission": "READ",
                },
            })
            resource_names.add(res_name)
        env_list.append({"name": _yaml_quoted(name), "valueFrom": res_name})
        existing_env.add(name)
        secret_added.append(name)

    if env_added or secret_added:
        with path.open("w") as f:
            yml.dump(doc, f)

    if env_added:
        log(f"  env → config.env: {', '.join(env_added)} (values not echoed)")
    if secret_added:
        log("  secret-env → config.env (valueFrom secret reference): "
            f"{', '.join(secret_added)}")
    if skipped:
        log("  WARNING: skipped --env/--secret-env entries already declared "
            "in config.env (never clobbered — edit databricks.yml to "
            f"change them): {', '.join(skipped)}")
    return _EnvMergeResult(
        env_added=env_added, secret_added=secret_added, skipped=skipped,
    )


def _scrub_plaintext_env_from_databricks_yml(
    cwd: Path,
    *,
    bundle_key: str,
    names: list[str],
    log: Any,
) -> None:
    """Remove plaintext ``--env`` entries previously merged for a deploy.

    Peer URLs / tokens must not linger in ``databricks.yml`` after the bundle
    has been uploaded. Only removes entries whose ``name`` is in ``names`` and
    that carry a literal ``value`` (never ``value_from`` / ``valueFrom`` secret
    refs from ``--secret-env``). No-op when nothing matches.
    """
    if not names:
        return
    want = set(names)
    path = cwd / "databricks.yml"
    if not path.is_file():
        return
    yml, doc = _load_databricks_yml_roundtrip(cwd)
    try:
        env_list = doc["resources"]["apps"][bundle_key]["config"]["env"]
    except (KeyError, TypeError):
        return
    if not isinstance(env_list, list):
        return
    kept: list[Any] = []
    removed: list[str] = []
    for entry in env_list:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        name = entry.get("name")
        if (
            isinstance(name, str)
            and name in want
            and ("value" in entry)
            and ("valueFrom" not in entry)
            and ("value_from" not in entry)
        ):
            removed.append(name)
            continue
        kept.append(entry)
    if not removed:
        return
    doc["resources"]["apps"][bundle_key]["config"]["env"] = kept
    with path.open("w") as f:
        yml.dump(doc, f)
    log(
        "  env scrub: removed plaintext --env from databricks.yml "
        f"(uploaded with deploy; not left in source): {', '.join(removed)}"
    )


def _resolve_app_dependencies(
    dependencies: tuple["AppDependency", ...],
    *,
    profile: str | None,
) -> list["ResolvedAppDependency"]:
    """Resolve declared App URLs to exact workspace App identities."""
    if not dependencies:
        return []
    if not profile:
        raise click.ClickException(
            "App-to-App authorization requires an explicit --profile; "
            "ambient profile selection is not allowed."
        )

    from databricks.sdk import WorkspaceClient

    try:
        workspace_apps = tuple(WorkspaceClient(profile=profile).apps.list())
    except Exception:
        raise click.ClickException(
            "Could not list workspace Apps for App-to-App authorization. "
            "Verify the explicit --profile and its Apps read access."
        ) from None

    from ._apps_authorization import ResolvedAppDependency

    resolved: list[ResolvedAppDependency] = []
    for index, dependency in enumerate(dependencies, 1):
        expected_url = dependency.url.rstrip("/")
        matches = []
        for app in workspace_apps:
            candidate_url = app.url
            if (
                isinstance(candidate_url, str)
                and candidate_url.rstrip("/") == expected_url
            ):
                matches.append(app)
        if not matches:
            raise click.ClickException(
                f"App dependency {index} has no exact workspace App URL match. "
                "Deploy the peer App or correct its declared URL."
            )
        if len(matches) > 1:
            raise click.ClickException(
                f"App dependency {index} matches multiple exact workspace Apps. "
                "Remove the duplicate workspace App identities before deploying."
            )
        match = matches[0]
        app_id = match.id
        app_name = match.name
        app_url = match.url
        if (
            not isinstance(app_id, str)
            or not app_id
            or not isinstance(app_name, str)
            or not app_name
            or not isinstance(app_url, str)
            or not app_url
        ):
            raise click.ClickException(
                f"Exact workspace App match for dependency {index} is missing "
                "an immutable id, name, or URL."
            )
        declared = vars(match).get("user_api_scopes") or ()  # absent on older SDK App objects
        scopes = tuple(scope for scope in declared if isinstance(scope, str))
        resolved.append(ResolvedAppDependency(app_id, app_name, app_url, user_api_scopes=scopes))
    return resolved


def _validate_apps_authorization_plan(
    plan: "AuthorizationPlan",
    family_permissions: "AppFamilyPermissions",
) -> None:
    """Fail closed on contradictions that require no workspace or file I/O."""
    from apx_agent._resources import (
        _KNOWN_USER_API_SCOPES,
        resources_to_databricks_yml,
        user_api_scopes_for,
    )

    unknown_scopes = sorted(
        set(plan.user_api_scopes) - set(_KNOWN_USER_API_SCOPES)
    )
    if unknown_scopes:
        raise click.ClickException(
            "Authorization plan contains unknown generated user API scope(s): "
            f"{', '.join(unknown_scopes)}. Correct the tool declaration before deploying."
        )
    if len(plan.user_api_scopes) != len(set(plan.user_api_scopes)):
        raise click.ClickException(
            "Authorization plan contains duplicate generated user API scopes."
        )
    operation_names = [operation.name for operation in plan.operations]
    if len(operation_names) != len(set(operation_names)):
        raise click.ClickException(
            "Authorization plan contains duplicate reachable operation names."
        )
    operation_user_resources = {
        resource
        for operation in plan.operations
        if operation.execution_identity == "user"
        for resource in operation.resources
    }
    if set(plan.user_resources) != operation_user_resources:
        raise click.ClickException(
            "Authorization plan user resources contradict the reachable user "
            "operations."
        )
    operation_service_resources = {
        resource
        for operation in plan.operations
        if operation.execution_identity == "service"
        for resource in operation.resources
    }
    if not operation_service_resources.issubset(set(plan.service_resources)):
        raise click.ClickException(
            "Authorization plan service resources omit a reachable service operation "
            "resource."
        )
    if any(
        operation.user_api_scopes
        for operation in plan.operations
        if operation.execution_identity == "service"
    ):
        raise click.ClickException(
            "Authorization plan assigns a user API scope to a service operation."
        )
    required_user_scopes = {
        *user_api_scopes_for(
            plan.user_resources,
            model=plan.model,
        ),
        *(
            scope
            for operation in plan.operations
            if operation.execution_identity == "user"
            for scope in operation.user_api_scopes
        ),
    }
    if set(plan.user_api_scopes) != required_user_scopes:
        raise click.ClickException(
            "Authorization plan user API scopes contradict the reachable user "
            "operations and resources."
        )
    if len(plan.user_resources) != len(set(plan.user_resources)):
        raise click.ClickException(
            "Authorization plan contains duplicate user resources."
        )
    if len(plan.service_resources) != len(set(plan.service_resources)):
        raise click.ClickException(
            "Authorization plan contains duplicate service resources."
        )
    if len(resources_to_databricks_yml(plan.service_resources)) != len(
        plan.service_resources
    ):
        raise click.ClickException(
            "Authorization plan contains a service resource that cannot be projected "
            "into the Apps bundle schema."
        )

    normalized_urls = [
        dependency.url.rstrip("/") for dependency in plan.app_dependencies
    ]
    if len(normalized_urls) != len(set(normalized_urls)):
        raise click.ClickException(
            "Authorization plan contains duplicate normalized App dependency URLs."
        )

    overlap = sorted(
        set(family_permissions.can_use_groups)
        & set(family_permissions.can_manage_groups)
    )
    if overlap:
        raise click.ClickException(
            "App family group policy grants both CAN_USE and CAN_MANAGE to: "
            f"{', '.join(overlap)}. Keep each group in one policy list."
        )


def _explicit_apps_resource_summary_lines(
    cwd: Path,
    bundle_key: str,
) -> list[str]:
    """Validate and summarize explicit App resources without exposing values."""
    required_fields = {
        "app": ("name",),
        "database": ("name", "instance_name", "database_name"),
        "genie_space": ("name", "space_id"),
        "job": ("name", "id"),
        "secret": ("name", "scope", "key"),
        # serving_endpoint accepts two on-the-wire shapes: apx-generated bundles
        # carry both a slug ``name`` and the real ``endpoint_name``, while
        # hand-written bundles (all examples) put the endpoint id in ``name``.
        # The Apps API accepts either; requiring both would reject every
        # hand-written bundle, so the endpoint identifier is validated below
        # as endpoint_name-or-name.
        "serving_endpoint": ("name",),
        "sql_warehouse": ("name", "id"),
        "uc_securable": ("name", "securable_full_name", "securable_type"),
    }
    _yml, doc = _load_databricks_yml_roundtrip(cwd)
    try:
        entries = doc["resources"]["apps"][bundle_key].get("resources", [])
    except (KeyError, TypeError, AttributeError) as exc:
        raise click.ClickException(
            f"databricks.yml has no valid resources.apps.{bundle_key} block."
        ) from exc
    if not isinstance(entries, list):
        raise click.ClickException(
            f"resources.apps.{bundle_key}.resources must be a list."
        )

    lines: list[str] = []
    names: set[str] = set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise click.ClickException(
                f"App resource entry {index} must be a mapping."
            )
        bodies = [
            (kind, body)
            for kind, body in entry.items()
            if kind not in {"name", "description"} and isinstance(body, dict)
        ]
        if len(bodies) != 1:
            raise click.ClickException(
                f"App resource entry {index} must contain exactly one typed resource."
            )
        kind, body = bodies[0]
        if kind not in required_fields:
            raise click.ClickException(
                f"App resource entry {index} has unsupported type {kind!r}."
            )
        missing_fields = [
            field
            for field in required_fields[kind]
            if not isinstance(
                (entry.get("name") or body.get("name"))
                if field == "name"
                else body.get(field),
                (str, int),
            )
            or not (
                (entry.get("name") or body.get("name"))
                if field == "name"
                else body.get(field)
            )
        ]
        if kind == "serving_endpoint" and not (
            body.get("endpoint_name") or body.get("name") or entry.get("name")
        ):
            missing_fields.append("endpoint_name")
        if missing_fields:
            raise click.ClickException(
                f"App resource entry {index} ({kind}) is missing required fields: "
                f"{', '.join(missing_fields)}."
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            name = body.get("name")
        if not isinstance(name, str) or not name:
            raise click.ClickException(
                f"App resource entry {index} is missing a non-empty name."
            )
        if name in names:
            raise click.ClickException(
                f"App resource name {name!r} is declared more than once."
            )
        names.add(name)
        permission = body.get("permission")
        if permission is not None and (
            not isinstance(permission, str) or not permission
        ):
            raise click.ClickException(
                f"App resource {name!r} has an invalid permission."
            )
        lines.append(f"{kind} {name}: {permission or 'plugin-managed'}")
    return sorted(lines)


def _validate_resolved_app_dependencies(
    plan: "AuthorizationPlan",
    resolved_dependencies: list["ResolvedAppDependency"],
) -> None:
    """Require a one-to-one mapping from declared URLs to workspace Apps."""
    planned_urls = [dependency.url.rstrip("/") for dependency in plan.app_dependencies]
    resolved_urls = [
        dependency.url.rstrip("/") for dependency in resolved_dependencies
    ]
    if (
        len(resolved_urls) != len(set(resolved_urls))
        or set(planned_urls) != set(resolved_urls)
    ):
        raise click.ClickException(
            "The resolved App dependencies do not match the compiled authorization "
            "plan. Resolve every declared App URL exactly before deploying."
        )
    if any(
        not dependency.id or not dependency.name or not dependency.url
        for dependency in resolved_dependencies
    ):
        raise click.ClickException(
            "A resolved App dependency is missing its immutable id, name, or URL."
        )
    resolved_ids = [dependency.id for dependency in resolved_dependencies]
    if len(resolved_ids) != len(set(resolved_ids)):
        raise click.ClickException(
            "Resolved App dependencies contain a duplicate immutable App id."
        )
    resolved_names = [dependency.name for dependency in resolved_dependencies]
    if len(resolved_names) != len(set(resolved_names)):
        raise click.ClickException(
            "Resolved App dependencies contain a duplicate workspace App name."
        )


def _write_databricks_yml_atomic(path: Path, yml: Any, doc: Any) -> None:
    """Replace ``databricks.yml`` atomically without exposing partial output."""
    temporary_path: Path | None = None
    try:
        mode = path.stat().st_mode & 0o777
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            yml.dump(doc, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
    except Exception as exc:
        raise click.ClickException(
            "Could not atomically write databricks.yml; the original file was preserved."
        ) from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _reconcile_apps_authorization(
    cwd: Path,
    *,
    plan: "AuthorizationPlan",
    resolved_dependencies: list["ResolvedAppDependency"],
    family_permissions: "AppFamilyPermissions",
    bundle_key: str,
    log: Any,
) -> bool:
    """Add the compiled authorization plan to ``databricks.yml`` and validate it."""
    from apx_agent._resources import (
        ResourceSpec,
        resources_to_databricks_yml,
    )

    _validate_apps_authorization_plan(plan, family_permissions)
    _validate_resolved_app_dependencies(plan, resolved_dependencies)

    path = cwd / "databricks.yml"
    if path.is_symlink():
        raise click.ClickException(
            "Refusing to reconcile a symlinked databricks.yml; use a regular bundle "
            "file so authorization updates cannot follow an unexpected target."
        )
    yml, doc = _load_databricks_yml_roundtrip(cwd)
    resources_block = doc.get("resources")
    if resources_block is None:
        resources_block = {}
        doc["resources"] = resources_block
    if not isinstance(resources_block, dict):
        raise click.ClickException("databricks.yml resources must be a mapping.")
    apps_block = resources_block.get("apps")
    if apps_block is None:
        apps_block = {}
        resources_block["apps"] = apps_block
    if not isinstance(apps_block, dict):
        raise click.ClickException("databricks.yml resources.apps must be a mapping.")
    if bundle_key not in apps_block or not isinstance(apps_block[bundle_key], dict):
        raise click.ClickException(
            f"databricks.yml has no resources.apps.{bundle_key} block — "
            "cannot reconcile authorization."
        )
    app_block = apps_block[bundle_key]
    existing_raw = app_block.get("resources")
    if existing_raw is None:
        existing: list[dict[str, Any]] = []
    elif isinstance(existing_raw, list):
        existing = existing_raw
    else:
        raise click.ClickException(
            f"resources.apps.{bundle_key}.resources must be a list."
        )

    def _entry_name(entry: dict[str, Any]) -> str | None:
        """Extract the ``name`` from a DAB resource entry.

        The DAB shape is ``{"<resource_type>": {"name": "...", ...}}``;
        each entry has exactly one top-level key, with ``name`` nested
        inside. We also accept the older flattened form
        ``{"name": ..., "<resource_type>": {...}}`` for forward-compat.
        """
        if not isinstance(entry, dict):
            return None
        if isinstance(entry.get("name"), str):
            return entry["name"]
        for v in entry.values():
            if isinstance(v, dict) and isinstance(v.get("name"), str):
                return v["name"]
        return None

    def _entry_identity(entry: dict[str, Any]) -> str | None:
        """Return the DAB resource type plus its natural identifier."""
        for resource_type, body in entry.items():
            if resource_type in {"name", "description"} or not isinstance(body, dict):
                continue
            identifier: Any = None
            if resource_type == "serving_endpoint":
                # Canonical inner ``name`` is the endpoint id; legacy apx bundles
                # (pre-#55-fix) stored it in ``endpoint_name`` with a slug in
                # ``name``. Prefer ``endpoint_name`` so those legacy entries still
                # dedupe by endpoint id against newly generated ``name``-only ones.
                identifier = body.get("endpoint_name") or body.get("name")
            elif resource_type == "uc_securable":
                securable_type = body.get("securable_type")
                full_name = body.get("securable_full_name")
                if securable_type is not None and full_name is not None:
                    identifier = [securable_type, full_name]
            elif resource_type == "genie_space":
                identifier = body.get("space_id")
            elif resource_type in {"sql_warehouse", "job"}:
                identifier = body.get("id")
            elif resource_type == "database":
                identifier = body.get("instance_name")
            elif resource_type == "app":
                identifier = body.get("name")
            if identifier is not None:
                return json.dumps([resource_type, identifier], separators=(",", ":"))
        return None

    def _entry_permission(entry: dict[str, Any]) -> str | None:
        for resource_type, body in entry.items():
            if resource_type in {"name", "description"} or not isinstance(body, dict):
                continue
            permission = body.get("permission")
            return permission if isinstance(permission, str) else None
        return None

    existing_names = {
        name for name in (_entry_name(entry) for entry in existing) if name is not None
    }
    existing_by_identity: dict[str, list[dict[str, Any]]] = {}
    for entry in existing:
        if not isinstance(entry, dict):
            continue
        identity = _entry_identity(entry)
        if identity is not None:
            existing_by_identity.setdefault(identity, []).append(entry)

    app_bindings = resources_to_databricks_yml(
        ResourceSpec("app", dependency.name)
        for dependency in resolved_dependencies
    )
    if len(app_bindings) != len(resolved_dependencies):
        raise click.ClickException(
            "The projected App binding count does not match the resolved App "
            "dependency count."
        )
    app_binding_identities = [_entry_identity(entry) for entry in app_bindings]
    if (
        any(identity is None for identity in app_binding_identities)
        or len(set(app_binding_identities)) != len(resolved_dependencies)
    ):
        raise click.ClickException(
            "Resolved App dependencies did not project to distinct App bindings."
        )
    generated = [
        *resources_to_databricks_yml(plan.service_resources),
        *app_bindings,
    ]
    required_by_identity: dict[str, dict[str, Any]] = {}
    for entry in generated:
        identity = _entry_identity(entry)
        name = _entry_name(entry)
        permission = _entry_permission(entry)
        if identity is None or name is None or permission is None:
            raise click.ClickException(
                "Could not project a service resource into the supported Apps bundle shape."
            )
        prior = required_by_identity.get(identity)
        if prior is not None and _entry_permission(prior) != permission:
            raise click.ClickException(
                "The authorization plan generated conflicting permissions for one resource."
            )
        required_by_identity[identity] = entry

    changed = False
    added: list[str] = []
    skipped: list[str] = []
    for identity, entry in required_by_identity.items():
        name = _entry_name(entry)
        permission = _entry_permission(entry)
        if name is None or permission is None:  # pragma: no cover - checked above
            raise click.ClickException(
                "Could not validate a generated Apps service resource."
            )
        matches = existing_by_identity.get(identity, [])
        if matches:
            if any(_entry_permission(match) != permission for match in matches):
                raise click.ClickException(
                    "The effective authorization mismatch for resource "
                    f"{name!r}: an explicit entry has a different permission than "
                    f"required {permission}. Preserve it and correct the conflict manually."
                )
            skipped.append(_entry_name(matches[0]) or name or identity)
            continue
        if name in existing_names:
            raise click.ClickException(
                f"Generated resource handle {name!r} already identifies a different "
                "resource. Rename the explicit handle before deploying."
            )
        existing.append(entry)
        existing_names.add(name)
        existing_by_identity[identity] = [entry]
        added.append(name)
        changed = True
    if added:
        app_block["resources"] = existing

    existing_scopes_raw = app_block.get("user_api_scopes")
    if existing_scopes_raw is None:
        existing_scopes: list[str] = []
    elif isinstance(existing_scopes_raw, list) and all(
        isinstance(scope, str) for scope in existing_scopes_raw
    ):
        existing_scopes = existing_scopes_raw
    else:
        raise click.ClickException(
            f"resources.apps.{bundle_key}.user_api_scopes must be a list of strings."
        )
    merged_scopes = sorted(set(existing_scopes) | set(plan.user_api_scopes))
    new_scopes = sorted(set(plan.user_api_scopes) - set(existing_scopes))
    if merged_scopes != list(existing_scopes):
        app_block["user_api_scopes"] = merged_scopes
        changed = True

    desired_group_permissions = [
        *((group, "CAN_USE") for group in family_permissions.can_use_groups),
        *((group, "CAN_MANAGE") for group in family_permissions.can_manage_groups),
    ]
    permissions_raw = app_block.get("permissions")
    if permissions_raw is None:
        permissions: list[dict[str, Any]] = []
    elif isinstance(permissions_raw, list):
        permissions = permissions_raw
    else:
        raise click.ClickException(
            f"resources.apps.{bundle_key}.permissions must be a list."
        )
    added_groups: list[str] = []
    for group, level in desired_group_permissions:
        matches = [
            entry for entry in permissions
            if isinstance(entry, dict) and entry.get("group_name") == group
        ]
        if matches:
            explicit_levels = {entry.get("level") for entry in matches}
            if explicit_levels != {level}:
                raise click.ClickException(
                    f"Generated group {group!r} at {level} conflicts with existing "
                    f"level(s): {', '.join(sorted(map(str, explicit_levels)))}."
                )
            continue
        permissions.append({"group_name": group, "level": level})
        added_groups.append(group)
        changed = True
    if added_groups:
        app_block["permissions"] = permissions

    for identity, required in required_by_identity.items():
        required_permission = _entry_permission(required)
        effective = existing_by_identity.get(identity, [])
        if not effective or any(
            _entry_permission(entry) != required_permission for entry in effective
        ):
            raise click.ClickException(
                "The effective authorization mismatch remains after resource reconciliation."
            )
    if not set(plan.user_api_scopes).issubset(set(merged_scopes)):
        raise click.ClickException(
            "The effective authorization mismatch remains after scope reconciliation."
        )
    for group, level in desired_group_permissions:
        if not any(
            isinstance(entry, dict)
            and entry.get("group_name") == group
            and entry.get("level") == level
            for entry in permissions
        ):
            raise click.ClickException(
                "The effective authorization mismatch remains after group reconciliation."
            )

    if not changed:
        log("  Apps authorization already matches the compiled plan")
        return False
    _write_databricks_yml_atomic(path, yml, doc)
    log(
        "  reconciled Apps authorization: "
        f"{len(added)} resource(s), {len(new_scopes)} scope(s), "
        f"{len(added_groups)} group permission(s) added"
    )
    if skipped:
        log(
            f"  preserved {len(skipped)} matching explicit resource(s): "
            f"{', '.join(skipped)}"
        )
    return True


def _poll_app_ready(
    app_name: str,
    profile: str | None,
    *,
    timeout_seconds: int = 300,
    log: Any,
) -> dict[str, Any]:
    """Poll ``databricks apps get`` until the app is ACTIVE + RUNNING.

    Exponential backoff between attempts, capped at 15s. Fails fast on
    terminal failure states (``ERROR`` / ``CRASHED``). Raises
    ``click.ClickException`` on timeout or terminal failure. Returns the
    final parsed JSON payload on success.
    """
    import json as _json

    deadline = time.time() + timeout_seconds
    delay = 1.0
    last_state: tuple[str, str] = ("", "")
    while True:
        proc = _run_databricks_cmd(
            ["apps", "get", app_name, "-o", "json"], profile=profile,
        )
        if proc.returncode != 0:
            # Don't bail immediately — the app may not be visible yet
            # right after deploy. Treat first few non-zero exits as transient.
            log(f"  (apps get returned {proc.returncode}; retrying)")
        else:
            try:
                payload = _json.loads(proc.stdout)
            except _json.JSONDecodeError:
                payload = {}
            compute_state = (
                (payload.get("compute_status") or {}).get("state") or ""
            ).upper()
            app_state = (
                (payload.get("app_status") or {}).get("state") or ""
            ).upper()
            if (compute_state, app_state) != last_state:
                log(f"  status: compute={compute_state or '?'} "
                    f"app={app_state or '?'}")
                last_state = (compute_state, app_state)
            if compute_state == "ACTIVE" and app_state == "RUNNING":
                return payload
            if compute_state == "ERROR" or app_state == "CRASHED":
                raise click.ClickException(
                    f"App {app_name!r} entered a terminal failure state "
                    f"(compute={compute_state}, app={app_state}). "
                    "Inspect logs via `databricks apps logs`."
                )

        if time.time() >= deadline:
            raise click.ClickException(
                f"Timed out after {timeout_seconds}s waiting for app "
                f"{app_name!r} to reach ACTIVE/RUNNING. "
                "Last observed state: "
                f"compute={last_state[0] or '?'} app={last_state[1] or '?'}."
            )
        time.sleep(min(delay, max(0.0, deadline - time.time())))
        delay = min(delay * 1.5, 15.0)


def _resolve_apps_uc_name(
    config: dict[str, Any], app_name: str, *, override: str | None = None,
) -> str | None:
    """Resolve the UC three-part name to register an Apps version manifest under.

    Resolution order, first hit wins:

      1. ``override`` — the ``--uc-name`` flag.
      2. ``registered_model`` in ``[tool.apx.deploy]`` in pyproject.
      3. ``<catalog>.<schema>.<app_name>`` composed from the config's catalog +
         schema (top-level or under ``template``), with the App name sanitized
         into a UC-legal identifier (hyphens → underscores).

    Returns ``None`` when none resolve — the caller treats that as "skip
    registration with a loud, actionable notice", not an error: a bare
    ``apx agents deploy --target apps`` must still succeed. Placeholder
    catalog/schema values (``$CATALOG`` / ``$SCHEMA`` from a fresh scaffold)
    are treated as absent so an unconfigured project skips rather than
    registering under a literal ``$CATALOG.$SCHEMA.x``.
    """
    if override:
        return override
    registered = config.get("registered_model")
    if isinstance(registered, str) and registered.strip():
        return registered.strip()

    catalog = config.get("catalog")
    schema = config.get("schema")
    if (
        isinstance(catalog, str) and catalog and not catalog.startswith("$")
        and isinstance(schema, str) and schema and not schema.startswith("$")
    ):
        model_id = app_name.replace("-", "_")
        return f"{catalog}.{schema}.{model_id}"
    return None


def _resolve_project_uc_name(cwd: Path) -> str | None:
    """Resolve the UC name the current project's deploys register under, or None.

    Shared by ``agents status`` and doctor's deploy-provenance check so both
    answer "which registered model is THIS project's deploy?" identically:
    an Apps bundle name (``databricks.yml``) composed via
    ``_resolve_apps_uc_name``, else ``registered_model`` in ``[tool.apx.deploy]``.
    """
    config = _read_apx_agent_config(cwd / "pyproject.toml")
    try:
        app_name = _resolve_project_app_name(cwd)
    except Exception:
        app_name = None  # not an Apps bundle — registered_model may still resolve
    if app_name:
        return _resolve_apps_uc_name(config, app_name)
    registered = config.get("registered_model")
    if isinstance(registered, str) and registered.strip():
        return registered.strip()
    return None


def _apps_api_app_name(cwd: Path, agent_name: str) -> str:
    """The Apps API App name: ``[tool.apx.deploy] app_name`` when declared, else the
    agent name. The agent name is also a peer's tool name, so it can stay snake_case
    while the App keeps an ``mcp-`` name for External MCP discovery."""
    import tomllib

    deploy = tomllib.loads((cwd / "pyproject.toml").read_text()).get("tool", {}).get("apx", {}).get("deploy", {})
    return deploy["app_name"] if "app_name" in deploy else agent_name


def _resolve_project_app_name(
    cwd: Path, *, bundle_target: str | None = None, profile: str | None = None,
) -> str:
    """Use an existing Bundle's identity, otherwise the native declaration."""
    if not (cwd / "databricks.yml").exists() and not (cwd / "databricks.yml").is_symlink():
        from ._inspection import _load_agent_config
        from ._agentbricks_deploy import compile_native_app
        config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
        # Apps API keeps the declared name. Only the Agent Bricks path adds its prefix.
        if config is not None and config.deploy is not None and config.deploy.backend == "apps_api":
            return _apps_api_app_name(cwd, config.name)
        if config is not None and config.target == "durable_agent_server" and (config.deploy is None or config.deploy.space is None):
            return compile_native_app(config)["name"]
    if bundle_target is not None:
        resolved = _run_databricks_cmd(
            ["bundle", "validate", "--target", bundle_target, "--output", "json"], profile=profile,
        )
        if resolved.returncode != 0:
            raise click.ClickException("Cannot resolve the deployed Bundle App; nothing deleted.")
        try:
            return _resolve_app_name(json.loads(resolved.stdout)).app_name
        except (ValueError, TypeError) as exc:
            raise click.ClickException("Bundle validation did not return resolved App configuration; nothing deleted.") from exc
    return _resolve_app_name(_read_databricks_yml(cwd))[1]


def _register_apps_manifest_step(
    *,
    module: str,
    config: dict[str, Any],
    app_name: str,
    bundle_target: str,
    uc_name_override: str | None,
    extra_version_tags: dict[str, str] | None = None,
    experiment_id: str | None = None,
    profile: str | None = None,  # only names the repair command on failure
    load_cwd: Path | None = None,
    required: bool = False,
    log: Any,
) -> str | None:
    """Register a UC version manifest for a freshly-deployed App.

    Runs AFTER the App is live. Skips with a loud, actionable stderr notice when
    a UC name or LLM model can't be resolved (so a bare apps deploy still
    succeeds). When ``required`` is true, logging/registration failures make the
    deploy command fail because the App is live but the requested deploy
    contract is incomplete.

    Returns the registered manifest version, or None when registration was
    skipped.
    """
    uc_name = _resolve_apps_uc_name(config, app_name, override=uc_name_override)
    if uc_name is None:
        log(
            "# UC registration skipped: no UC model name resolved. Set "
            "registered_model in [tool.apx.deploy] (or a non-placeholder "
            "catalog + schema), or pass --uc-name, to enable the Apps version "
            "ledger (discovery in `apx agents list` / topology / governance). "
            "Pass --no-register-uc to silence this."
        )
        return None

    if "model" not in config or "name" not in config:
        # Declared Python settings (3b-2), imported the way the step imports the agent below.
        with _registration_import_context(load_cwd):
            config = _with_agent_settings(config, load_cwd or Path.cwd(), module=module)
    model = config.get("model")
    if not model:
        msg = (
            "UC registration incomplete: no LLM model in "
            f"model= on the agent to log {uc_name} with. Set a model, or "
            "pass --no-register-uc to intentionally skip the Apps ledger."
        )
        if required:
            raise click.ClickException(msg)
        log(f"# {msg}")
        return None

    agent_name = config.get("name") or app_name
    old_profile = os.environ.get("DATABRICKS_CONFIG_PROFILE")
    repair = f"apx-agent agents register --uc-name {uc_name}"
    if profile:
        repair += f" --profile {profile}"
    try:
        _ensure_uc_registered_model_parent(uc_name, profile=profile, log=log)
        if profile:
            os.environ["DATABRICKS_CONFIG_PROFILE"] = profile
        with _registration_import_context(load_cwd):
            agent = _load_finalized_agent(module)
            from ._apps_registry import register_apps_manifest
            res = register_apps_manifest(
                agent,
                uc_name=uc_name,
                model=model,
                app_name=app_name,
                bundle_target=bundle_target,
                agent_name=agent_name,
                extra_version_tags=extra_version_tags,
                experiment_id=experiment_id,
                profile=profile,
            )
        if profile:
            if old_profile is None:
                os.environ.pop("DATABRICKS_CONFIG_PROFILE", None)
            else:
                os.environ["DATABRICKS_CONFIG_PROFILE"] = old_profile
        log(
            f"# registered {res.uc_name} version {res.version} "
            f"(manifest for App {res.app_name}; not promoted to serving)"
        )
        return res.version
    except Exception as e:  # non-fatal: the App is live regardless
        if profile:
            if old_profile is None:
                os.environ.pop("DATABRICKS_CONFIG_PROFILE", None)
            else:
                os.environ["DATABRICKS_CONFIG_PROFILE"] = old_profile
        msg = (
            "UC registration failed after the App reached RUNNING. "
            "The App is live, but deploy is incomplete because the requested "
            f"version-ledger entry is missing: {e}\n"
            f"Repair with:\n  {repair}"
        )
        if required:
            raise click.ClickException(msg) from e
        log(f"# {msg}")
        return None


def _ensure_uc_registered_model_parent(
    uc_name: str, *, profile: str | None, log: Any,
) -> None:
    """Create the UC catalog/schema parent for an Apps manifest if missing."""
    parts = uc_name.split(".")
    if len(parts) != 3 or not all(parts):
        raise click.ClickException(
            f"UC name must be catalog.schema.model, got {uc_name!r}"
        )
    catalog, schema, _model = parts
    ws, _cfg = _connect_workspace(profile)

    try:
        ws.catalogs.get(catalog)
    except Exception:
        ws.catalogs.create(name=catalog)
        log(f"# created UC catalog: {catalog}")

    full_schema = f"{catalog}.{schema}"
    try:
        ws.schemas.get(full_schema)
    except Exception:
        ws.schemas.create(name=schema, catalog_name=catalog)
        log(f"# created UC schema: {full_schema}")


def _apps_readyz_recovery_hint(
    app_name: str,
    *,
    profile: str | None,
    uc_name_override: str | None,
    log: Any,
) -> str:
    """Best-effort recovery hint for a failed readyz gate (issue #401).

    If a prior ``@prod`` UC version with recorded ``apx.apps.git_sha``
    provenance exists, name the exact ``canary rollback`` command that restores
    it; otherwise say plainly that re-deploying a known-good commit is the
    path. Never raises — a hint-lookup failure must not mask the readyz
    failure itself.
    """
    try:
        config = _read_apx_agent_config()
        uc_name = _resolve_apps_uc_name(config, app_name, override=uc_name_override)
        if uc_name is not None:
            from ._apps_registry import get_prod_alias_version, get_version_git_sha
            prod_version = get_prod_alias_version(uc_name)
            if prod_version and get_version_git_sha(uc_name, prod_version):
                cmd = (
                    "apx-agent canary rollback --target apps "
                    f"--to-version {prod_version}"
                )
                if profile:
                    cmd += f" --profile {profile}"
                return (
                    f"Recovery: prior @prod version {prod_version} of {uc_name} "
                    f"has recorded provenance — restore it with:\n  {cmd}"
                )
    except Exception as e:  # never mask the readyz failure with a hint failure
        log(f"# recovery-hint lookup failed (non-fatal): {e}")
    return (
        "Recovery: no prior @prod version with recorded provenance found — "
        "re-deploy a known-good commit to replace the broken app."
    )


@contextlib.contextmanager
def _json_cli_errors(
    as_json: bool, *, extra: dict[str, Any] | None = None,
) -> Iterator[None]:
    """Mirror the deploy ``--json-output`` failure contract for other
    mutation commands (issue #417): under ``--json``, a ``ClickException``
    (incl. ``UsageError``) becomes a single ``{"ok": false, "error": ...}``
    object on stdout + exit 1, instead of click's stderr rendering. Without
    the flag, the exception propagates unchanged.

    ``extra`` merges additional context fields (e.g. ``{"app_name": ...}``)
    into the JSON payload alongside ``ok``/``error``.
    """
    try:
        yield
    except click.ClickException as e:
        if not as_json:
            raise
        click.echo(json.dumps({"ok": False, "error": str(e), **(extra or {})}))
        raise click.exceptions.Exit(1) from e


def _deploy_apps(
    *,
    module: str,
    profile: str | None,
    bundle_target: str,
    no_run: bool,
    auto_update_yml: bool,
    fix_scopes: bool = False,
    auto_build_wheel: bool,
    auto_experiment: bool = True,
    vars: tuple[str, ...] = (),
    env_pairs: tuple[str, ...] = (),
    secret_env_pairs: tuple[str, ...] = (),
    json_output: bool,
    readyz_gate: bool = True,
    register_uc: bool = True,
    record_registry: bool = True,
    registry_no_grants: bool = False,
    uc_name: str | None = None,
    app_name_override: str | None = None,
    description_override: str | None = None,
    poll_timeout_seconds: int = 300,
    readyz_attempts: int = 5,
    smoke_input: Path | None = None,
) -> str:
    """Implement ``apx-agent agents deploy --target apps``.

    Routes all progress logs to stderr (so ``--json-output`` can keep stdout
    clean), runs the bundle validate → deploy → run → poll-ready sequence,
    registers a UC version manifest (unless ``--no-register-uc``), and prints
    either the app URL (default) or a single JSON summary (``--json-output``) at
    the end. Returns the app URL (empty when ``--no-run`` or poll found none).

    Every deploy through here stamps provenance tags (git SHA, dirty flag,
    uv.lock hash) on the registered manifest version (issue #403). The canary /
    prod-at-commit paths call ``_deploy_apps_impl`` directly and pass their own
    ``apx.apps.git_sha``, so there is no double-set.
    """
    cwd = Path.cwd()

    def log(msg: str) -> None:
        click.echo(msg, err=True)

    with _json_cli_errors(json_output):
        return _deploy_apps_impl(
            cwd=cwd, module=module, profile=profile,
            bundle_target=bundle_target, no_run=no_run,
            auto_update_yml=auto_update_yml,
            fix_scopes=fix_scopes,
            auto_build_wheel=auto_build_wheel,
            auto_experiment=auto_experiment,
            vars=vars,
            env_pairs=env_pairs,
            secret_env_pairs=secret_env_pairs,
            json_output=json_output, readyz_gate=readyz_gate,
            register_uc=register_uc, uc_name=uc_name,
            app_name_override=app_name_override,
            description_override=description_override,
            extra_version_tags=_provenance_version_tags(cwd),
            poll_timeout_seconds=poll_timeout_seconds,
            readyz_attempts=readyz_attempts,
            smoke_input=smoke_input,
            log=log,
            record_registry=record_registry,
            registry_no_grants=registry_no_grants,
        )


def _require_native_peer_contracts(
    cwd: Path, agent: Any, plan: "AuthorizationPlan", peers: list["ResolvedAppDependency"],
) -> None:
    """Refuse native hops that can only fail at runtime (#1182, #1183).

    A string binding uses the generic A2A transport, which can't deliver a typed
    artifact to a native peer (422). A forwarded user token without a peer's
    configured user scopes is refused by that peer (401 MCP_USER_AUTH_REQUIRED).
    """
    from ._agent_toml import load_agent_toml
    from ._agents import LlmAgent
    from ._wiring import _collect_guardrail_targets

    bindings = vars(agent).get("_apx_remote_leaf_bindings") or {}
    typed = sorted(
        name for leaf in _collect_guardrail_targets(agent)
        if isinstance(leaf, LlmAgent) and (name := leaf._name) is not None and name in bindings
        and bindings[name].transport != "native" and leaf._input_schema is not None
    )
    if typed:
        raise click.ClickException(
            f"Bound leaf {', '.join(typed)} declares input_schema but uses a string binding, "
            "which can't deliver a typed artifact to a native peer. "
            'Bind it with NativeBinding(transport="native", url=...).')
    project = load_agent_toml(cwd)
    requested = set(plan.user_api_scopes) | set(project.user_auth.additional_api_scopes if project is not None else ())
    missing = sorted({scope for peer in peers for scope in peer.user_api_scopes} - requested)
    if missing:
        raise click.ClickException(
            f"Bound apps need user API scopes this root doesn't request: {', '.join(missing)}. "
            "Add them to [auth.user] additional_api_scopes in agent.toml so the caller's token reaches each peer.")


def _request_user_required(cwd: Path) -> bool:
    """Whether agent.toml makes every request carry a request user (``[auth.user] required``)."""
    from ._agent_toml import load_agent_toml

    project = load_agent_toml(cwd)
    return project is not None and bool(project.user_auth.required)


@contextlib.contextmanager
def _env_flags_for_local_load(env_pairs: tuple[str, ...]) -> Iterator[None]:
    """Expose ``--env`` values to this process while the deploy runs.

    The deploy imports and finalizes the agent locally, which resolves ``$VAR``
    bindings. Without this, a binding resolves against the shell instead of the
    value the App receives. Previous values are restored afterwards.
    """
    previous: dict[str, str | None] = {}
    for value in env_pairs:
        name, content = _parse_env_flag(value)
        previous.setdefault(name, os.environ.get(name))
        os.environ[name] = content
    try:
        yield
    finally:
        for name, old in previous.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old


def _deploy_apps_impl(*, env_pairs: tuple[str, ...] = (), **kwargs: Any) -> str:
    """Run ``_deploy_apps_body`` with ``--env`` values visible to the local agent load."""
    with _env_flags_for_local_load(env_pairs):
        return _deploy_apps_body(env_pairs=env_pairs, **kwargs)


def _deploy_apps_body(
    *,
    cwd: Path,
    module: str,
    profile: str | None,
    bundle_target: str,
    no_run: bool,
    auto_update_yml: bool,
    fix_scopes: bool = False,
    auto_build_wheel: bool,
    auto_experiment: bool = True,
    vars: tuple[str, ...] = (),
    env_pairs: tuple[str, ...] = (),
    secret_env_pairs: tuple[str, ...] = (),
    json_output: bool,
    readyz_gate: bool = True,
    register_uc: bool = True,
    record_registry: bool = True,
    registry_no_grants: bool = False,
    uc_name: str | None = None,
    app_name_override: str | None = None,
    description_override: str | None = None,
    extra_version_tags: dict[str, str] | None = None,
    poll_timeout_seconds: int = 300,
    readyz_attempts: int = 5,
    smoke_input: Path | None = None,
    log: Any,
) -> str:
    """Inner body of ``_deploy_apps`` — see docstring there."""
    log(f"# apx-agent agents deploy --target apps (bundle-target={bundle_target}, "
        f"profile={profile or '<default>'})")

    pin = compare_pinned_sha(cwd)
    if not pin.matches and not pin.skipped:
        raise click.ClickException(pin.message)
    if not pin.skipped:
        log(f"# framework pin: {pin.message}")

    try:
        effective_config, preloaded_agent = _config_from_project_or_agent(cwd, module)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if effective_config is not None:
        from ._runtime_targets import warn_if_deprecated_target

        warn_if_deprecated_target(effective_config.target)
    native_smoke_input = None
    if smoke_input is not None and (effective_config is None or effective_config.target != "durable_agent_server"):
        raise click.ClickException("--smoke-input is only supported for native Apps deployments.")
    apps_api = (
        effective_config is not None and effective_config.deploy is not None
        and effective_config.deploy.backend == "apps_api"
    )
    registry_cfg = _read_apx_agent_config()
    registry_grants = _registry_grants_enabled(registry_cfg, skip=registry_no_grants)
    registry_tables = _resolve_deploy_registry(profile, registry_cfg) if record_registry else None
    # Only an explicit location rides into the App env: the default resolves to
    # the same table at runtime (current_catalog()), and the --env merge is not
    # representable on every deploy path.
    if registry_tables is not None and (
        registry_cfg.get("registry_table") or registry_cfg.get("tools_table")
    ):
        from ._registry import REGISTRY_TABLE_ENV, TOOLS_TABLE_ENV

        env_pairs = (
            *env_pairs,
            f"{REGISTRY_TABLE_ENV}={registry_tables.agents}",
            f"{TOOLS_TABLE_ENV}={registry_tables.tools}",
        )
    if apps_api:
        from ._apps_api_deploy import deploy_apps_api

        assert effective_config is not None and effective_config.deploy is not None
        _preflight_databricks_cli()
        _preflight_apps(cwd, native=True, durable=True)
        app_name = app_name_override or _apps_api_app_name(cwd, effective_config.name)
        from ._apps_authorization import compile_authorization_plan, read_app_family_permissions, require_workspace_scope_allowlist
        try:
            workspace = _make_scaffold_workspace_client(profile)
        except Exception as exc:
            raise click.ClickException(
                "Apps API deploy could not connect to the selected workspace. Verify the profile and retry."
            ) from exc
        _require_prerequisites(_doctor_mod.check_agent_prerequisites(effective_config, online=False, project_root=cwd))
        _require_prerequisites(_doctor_mod.check_agent_prerequisites(
            effective_config, online=True, ws=workspace, provision_stores=False, project_root=cwd), log)
        agent = preloaded_agent if preloaded_agent is not None else _load_finalized_agent(module)
        merged = _merged_config(agent, effective_config)
        if merged != effective_config:
            _recheck_prerequisites(merged, workspace)
            effective_config = merged
        _prepare_native_smoke_input(agent, smoke_input, readyz_gate=readyz_gate)
        _probe_session_store(cwd, agent, effective_config, workspace, provision_stores=True, log=log)
        try:
            authorization_plan = compile_authorization_plan(
                agent,
                model=effective_config.model,
                agent_identity=effective_config.identity,
            )
            family_permissions = read_app_family_permissions(cwd / "pyproject.toml")
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        from ._agent_toml import require_agent_toml_ok

        require_agent_toml_ok(cwd, agent, authorization_plan, effective_config, fix_scopes=fix_scopes)
        require_workspace_scope_allowlist(workspace, authorization_plan)
        return deploy_apps_api(
            cwd=cwd, agent=agent, config=effective_config, plan=authorization_plan,
            family_permissions=family_permissions, workspace=workspace, profile=profile,
            bundle_target=bundle_target, app_name=app_name, auto_experiment=auto_experiment,
            auto_build_wheel=auto_build_wheel, readyz_gate=readyz_gate, register_uc=register_uc,
            uc_name=uc_name, module=module, no_run=no_run, vars=vars, env_pairs=env_pairs,
            secret_env_pairs=secret_env_pairs, app_name_override=app_name_override,
            description_override=description_override,
            json_output=json_output, extra_version_tags=extra_version_tags,
            poll_timeout_seconds=poll_timeout_seconds, readyz_attempts=readyz_attempts, pin=pin, log=log,
            smoke_input=smoke_input, registry_tables=registry_tables,
            registry_grants=registry_grants,
        )
    native_direct = (
        effective_config is not None and effective_config.target == "durable_agent_server"
        and (effective_config.deploy is None or effective_config.deploy.space is None)
        and not (cwd / "databricks.yml").exists()
        and not (cwd / "databricks.yml").is_symlink()
    )
    # Existing Bundle projects retain their explicit build/variable contract.
    _preflight_databricks_cli()
    _preflight_apps(cwd, native=native_direct, durable=effective_config is not None
                    and effective_config.target == "durable_agent_server")
    if native_direct:
        from ._agentbricks_deploy import compile_native_app
        assert effective_config is not None
        if (cwd / "app.yml").exists() or (cwd / "app.yml").is_symlink():
            raise click.ClickException("Native APX deployment reads app.yaml; refusing to ignore an existing app.yml.")
        app_yaml = cwd / "app.yaml"
        if app_yaml.is_symlink() or not app_yaml.is_file():
            raise click.ClickException(
                "Native deployment needs the project's app.yaml and server.py (ADR 0001). "
                "Regenerate the project, or copy both from a fresh `apx-agent agents scaffold`.")
        import yaml

        app = compile_native_app(effective_config)
        app["config"] = {"env": [], **(yaml.safe_load(app_yaml.read_text()) or {})}  # deploy resolves env into the staged copy
        doc: dict[str, Any] = {}
        bundle_key, resolved_app_name = effective_config.name, app["name"]
        if vars or secret_env_pairs:
            raise click.ClickException("Native projects do not use Bundle --var or --secret-env references; declare agent settings or use --env.")
        if bundle_target not in {"dev", "prod"}:
            raise click.ClickException("Native projects support dev/prod deployment labels; custom Bundle targets require an existing databricks.yml.")
    else:
        _validate_responses_agent_compiler()
        doc = _read_databricks_yml(cwd)
        bundle_key, resolved_app_name = _resolve_app_name(doc)
        app = doc["resources"]["apps"][bundle_key]
        launcher = cwd / "agent_server" / "start_server.py"
        if not launcher.is_file() or "DurableAgentServer" not in launcher.read_text():
            raise click.ClickException(
                "Apps deploy serves DurableAgentServer. Regenerate agent_server/start_server.py."
            )
    app_name = app_name_override or resolved_app_name
    if app_name_override and app_name_override != resolved_app_name:
        log(f"# app-name override: polling {app_name} (target {bundle_target})")
    if bundle_key != resolved_app_name:
        log(f"# resolved bundle_key={bundle_key} app_name={resolved_app_name}")
    else:
        log(f"# resolved app_name: {resolved_app_name}")

    # 2. Compile and reconcile the complete Apps authorization contract on every
    #    deploy before signature baking can read the workspace or mutate schema.
    #    The compatibility flag is accepted but no longer gates this.
    from ._apps_authorization import (
        authorization_summary_lines,
        compile_authorization_plan,
        read_app_family_permissions,
        require_workspace_scope_allowlist,
    )
    native_cli = (
        effective_config is not None and effective_config.target == "durable_agent_server"
        and app.get("space") is None
    )
    if native_cli:
        from ._agentbricks_deploy import validate_cli_deployment, validate_native_app

        if native_direct:
            validate_native_app(app, app_name=app_name, profile=profile, no_run=no_run)
        else:
            validate_cli_deployment(doc, bundle_key=bundle_key, app_name=app_name,
                                    profile=profile, no_run=no_run)
        if doc.get("workspace") or any(target.get("workspace") for target in doc.get("targets", {}).values()):
            raise click.ClickException("Agent Bricks selects the workspace through --profile; bundle workspace overrides are unsupported.")
        if secret_env_pairs:
            raise click.ClickException("Agent Bricks cannot carry bundle resource-backed --secret-env references.")
        if any(value.startswith("mlflow_experiment_id=") for value in vars):
            raise click.ClickException("Agent Bricks owns tracing; an explicit experiment ID override is unsupported.")
    injected_env_keys: list[str] = []
    injected_secret_env_keys: list[str] = []
    if native_direct:
        from ._agentbricks_deploy import validate_native_app
        env = app["config"]["env"]
        for value in env_pairs:
            name, content = _parse_env_flag(value)
            if name == "APX_APPS_HOST":
                raise click.ClickException("The declared runtime selects the native host; omit APX_APPS_HOST.")
            if any(entry["name"] == name for entry in env):
                raise click.ClickException(f"--env conflicts with declared or repeated {name}; existing settings are preserved.")
            env.append({"name": name, "value": content})
            injected_env_keys.append(name)
        from ._apps_registry import GIT_SHA_TAG
        native_sha = (extra_version_tags or {}).get(GIT_SHA_TAG)
        if native_sha and "APX_GIT_SHA" not in injected_env_keys:
            env.append({"name": "APX_GIT_SHA", "value": native_sha})
        validate_native_app(app, app_name=app_name, profile=profile, no_run=no_run)
    # Check required beta APIs before image building, provisioning, or upload.
    # The same read-only checks are visible in doctor.
    workspace = None
    needs_agentkit = effective_config is not None and (
        effective_config.target == "durable_agent_server"
        or (effective_config.memory is not None and effective_config.memory.type == "managed")
    )
    # The auto-attached managed session binds only to LlmAgent (#900). The agent
    # is not imported until the other prerequisites pass, so check the session
    # after it loads, and only for an agent that actually binds it (#905).
    session_config = effective_config
    if (effective_config is not None and effective_config.target == "durable_agent_server"
            and effective_config.session is not None):
        effective_config = effective_config.model_copy(update={"session": None})
    if needs_agentkit:
        local_checks = _doctor_mod.check_agent_prerequisites(effective_config, online=False, project_root=cwd)
        image_check = _doctor_mod.check_agent_image(cwd, effective_config)
        if image_check is not None:
            local_checks.append(image_check)
        _require_prerequisites(local_checks)
        try:
            workspace = _make_scaffold_workspace_client(profile)
        except Exception as exc:
            raise click.ClickException(
                "Agent prerequisite checks could not connect/authenticate to the selected workspace. "
                "Verify the profile and connectivity, then rerun doctor."
            ) from exc
        _require_prerequisites(_doctor_mod.check_agent_prerequisites(
            effective_config, online=True, ws=workspace, provision_stores=native_cli, project_root=cwd), log)
    agent = preloaded_agent if preloaded_agent is not None else _load_finalized_agent(module)
    from ._agents import LlmAgent

    if effective_config is not None and effective_config.target == "durable_agent_server":
        native_smoke_input = _prepare_native_smoke_input(agent, smoke_input, readyz_gate=readyz_gate)
    if session_config is not effective_config and isinstance(agent, LlmAgent):
        effective_config = session_config
    if session_config is not None and workspace is not None:
        _probe_session_store(cwd, agent, session_config, workspace,
                             provision_stores=native_cli or app.get("space") is not None, log=log)
    if effective_config is not None:
        merged = _merged_config(agent, effective_config)
        if merged != effective_config:
            _recheck_prerequisites(merged, workspace, provision_stores=native_cli)
            if native_direct:
                _sync_native_app(app, merged)
        effective_config = merged
    effective_model = (
        effective_config.model if effective_config is not None else _APPS_DEFAULT_MODEL
    )
    try:
        authorization_plan = compile_authorization_plan(
            agent,
            model=effective_model,
            agent_identity=(
                effective_config.identity if effective_config is not None else None
            ),
        )
        family_permissions = read_app_family_permissions(cwd / "pyproject.toml")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    from ._agent_toml import require_agent_toml_ok

    require_agent_toml_ok(cwd, agent, authorization_plan, effective_config, fix_scopes=fix_scopes)
    _validate_apps_authorization_plan(
        authorization_plan,
        family_permissions,
    )
    if workspace is not None:
        require_workspace_scope_allowlist(workspace, authorization_plan)

    if native_cli:
        # Model services are bound in agent.toml, which Agent Bricks grants (#1267).
        if any(r.kind != "model_service" for r in authorization_plan.service_resources):
            raise click.ClickException("Agent Bricks deployment cannot yet represent this agent's service-resource grants.")
        if authorization_plan.app_dependencies:
            # Bound peers are trusted per hop through the request user's OBO token
            # (AppDependency). Agent Bricks can't grant this App CAN_USE on a peer, so
            # the native path needs every request to carry a user.
            if not _request_user_required(cwd):
                raise click.ClickException(
                    "Agent Bricks deployment can't grant this App access to the apps it binds. "
                    "Set [auth.user] required = true in agent.toml so every hop runs as the request user.")
            log(f"  app dependencies: {len(authorization_plan.app_dependencies)} bound app(s), "
                "each hop as the request user (no App CAN_USE grant)")
        if family_permissions.can_use_groups or family_permissions.can_manage_groups:
            raise click.ClickException("Agent Bricks deployment cannot yet reconcile APX app-family group grants.")
        extra_scopes = set(app.get("user_api_scopes", [])) - set(authorization_plan.user_api_scopes)
        if extra_scopes:
            raise click.ClickException("Declare user API scopes on agent tools before native deployment: " + ", ".join(sorted(extra_scopes)))

    space_client = None
    space_name = app.get("space")
    # None until a durable target is inspected. Smoke uses this so a composite
    # does not read back the auto-attached session it never bound.
    bound_session: str | None = None
    if space_name is not None or (effective_config is not None and effective_config.target == "durable_agent_server"):
        from ._runtime_targets import inspect_target

        report = inspect_target(agent, target="durable_agent_server", config=effective_config)
        bound_session = report.session_store
        if effective_config is not None and effective_config.target == "durable_agent_server":
            # #1047: the store doctor and preflight probed (agent.toml wins for a keyed composite).
            from ._agent_toml import project_session_store

            bound_session = project_session_store(cwd, agent, effective_config)
        # Deploy-time imports have no memory-store credentials. The generated
        # server binds declared memory and fails closed at startup if unreachable.
        declared_memory = effective_config is not None and effective_config.memory is not None
        if not declared_memory or any(name != "long_term_memory" for name in report.unsatisfied):
            report.require_compatible()
    if effective_config is not None and effective_config.target == "durable_agent_server":
        launcher = cwd / "agent_server" / "start_server.py"
        if not native_direct and (not launcher.is_file() or "DurableAgentServer" not in launcher.read_text()):
            raise click.ClickException("Apps deploy serves DurableAgentServer. Regenerate agent_server/start_server.py.")
        declared_space = effective_config.deploy.space if effective_config.deploy is not None else None
        if declared_space != space_name:
            raise click.ClickException("Bundle space disagrees with deploy.space; regenerate the project.")
    for target_config in doc.get("targets", {}).values():
        override = target_config.get("resources", {}).get("apps", {}).get(bundle_key, {})
        if "space" in override:
            raise click.ClickException("Declare App Space in the root app configuration, not a target override.")
    if space_name is not None:
        from dataclasses import replace

        from ._app_space import validate_space_deployment, RUNTIME_STORE_VARIABLES
        if any(_bundle_var_value(vars, variable) is not None for variable in RUNTIME_STORE_VARIABLES.values()):
            raise click.ClickException("Runtime Store variables are SDK-owned; omit explicit overrides.")
        target_app = doc.get("targets", {}).get(bundle_target, {}).get("resources", {}).get("apps", {}).get(bundle_key, {})
        if target_app.get("name", resolved_app_name) != app_name or "${" in app_name:
            raise click.ClickException("App Space requires an explicit app name matching the selected bundle target.")
        preflight = validate_space_deployment(
            doc, bundle_key=bundle_key, app_name=app_name, profile=profile,
            plan=authorization_plan, family_permissions=family_permissions,
        )
        space_client = preflight.client
        authorization_plan = replace(authorization_plan, space_role=preflight.role)
        auto_experiment = False
        log("# App Space: using inherited authorization and preconfigured tracing")

    resolved_dependencies = _resolve_app_dependencies(
        authorization_plan.app_dependencies,
        profile=profile,
    )
    _validate_resolved_app_dependencies(
        authorization_plan,
        resolved_dependencies,
    )
    if native_cli:
        _require_native_peer_contracts(cwd, agent, authorization_plan, resolved_dependencies)
    explicit_resource_lines = [] if native_direct else _explicit_apps_resource_summary_lines(cwd, bundle_key)

    log("# Apps authorization summary")
    for line in authorization_summary_lines(
        authorization_plan,
        resolved_dependencies,
        family_permissions,
        explicit_resources=tuple(explicit_resource_lines),
    ):
        log(line)
    if auto_update_yml:
        log("# --auto-update-yml: reconciliation is already automatic")
    log("# Apps authorization reconciliation")
    if space_client is None and not native_cli:
        _reconcile_apps_authorization(
            cwd,
            plan=authorization_plan,
            resolved_dependencies=resolved_dependencies,
            family_permissions=family_permissions,
            bundle_key=bundle_key,
            log=log,
        )
    _bake_deploy_function_signatures(
        cwd, agent=agent, profile=profile, log=log,
    )

    # 2a. --env / --secret-env (issue #415): merge caller-supplied runtime
    # env into resources.apps.<key>.config.env before the bundle deploy.
    # Plaintext --env is ephemeral (scrubbed after deploy); --secret-env
    # value_from refs persist. Existing entries are never clobbered. Only
    # key NAMES are logged — never values.
    if not native_direct and (env_pairs or secret_env_pairs):
        parsed_env = [_parse_env_flag(e) for e in env_pairs]
        parsed_secret = [_parse_secret_env_flag(s) for s in secret_env_pairs]
        log("# env config: merging --env/--secret-env into databricks.yml "
            "(plaintext --env is ephemeral — scrubbed after deploy; "
            "--secret-env value_from refs persist)")
        merge = _merge_env_into_databricks_yml(
            cwd, bundle_key=bundle_key,
            env_pairs=parsed_env, secret_env_pairs=parsed_secret, log=log,
        )
        injected_env_keys = merge.env_added
        injected_secret_env_keys = merge.secret_added

    try:
        # 2b. Auto-build apx-agent wheel + populate .build/
        wheel_path: Path | None = None
        if auto_build_wheel:
            wheel_path = _ensure_apx_wheel(cwd)
            if wheel_path is None and space_name is not None:
                wheel_path = _build_git_apx_wheel(cwd)
            if wheel_path:
                log(f"  built apx-agent wheel: {wheel_path}")
            if native_direct:
                from ._agentbricks_deploy import stage_native_source
                declared = effective_config.deploy if effective_config is not None else None
                stage_native_source(cwd, include=tuple(declared.include) if declared is not None else ())
            else:
                _run_bundle_artifacts(cwd)
            log("  populated .build/")
            # Stage the dependency manifest into .build/. The artifacts script
            # omits pyproject.toml/uv.lock by design — without them the Apps
            # container has no manifest and falls back to base-image packages
            # (older mlflow, no mlflow.genai) → 502 (issue #116). Runs for BOTH the
            # wheel (editable/local) and git+https install shapes; passing the
            # wheel_path (possibly None) selects which.
            build_dir = cwd / ".build"
            if build_dir.is_dir():
                _stage_build_manifest(build_dir, wheel_path)
                # Fail loud at deploy time rather than as a runtime 502 if the
                # manifest somehow didn't land.
                if not (build_dir / "pyproject.toml").exists():
                    raise click.ClickException(
                        "deploy aborted: .build/pyproject.toml is missing after "
                        "staging — the Apps container would have no dependency "
                        "manifest and 502 on startup. Check that the project root "
                        "has a pyproject.toml."
                    )
                build_venv = build_dir / ".venv"
                if build_venv.exists():
                    if build_venv.is_symlink():
                        raise click.ClickException(
                            "deploy aborted: refusing to remove symlinked "
                            ".build/.venv. Remove it manually and retry."
                        )
                    shutil.rmtree(build_venv)
                    log("  removed .build/.venv from deploy source")
        else:
            log("# --no-auto-build-wheel: skipping wheel build + artifacts step")

        if needs_agentkit:
            staged_source = cwd / app["source_code_path"]
            image_check = _doctor_mod.check_agent_image(staged_source, effective_config)
            if image_check is not None:
                log(f"# Staged {image_check.name}: {image_check.detail}")
                if image_check.status is _doctor_mod.Status.FAIL:
                    raise click.ClickException(f"{image_check.name}: {image_check.detail}. {image_check.fix}")

        if effective_config is not None and effective_config.target == "durable_agent_server":
            from ._agent_toml import stage_agent_toml

            source = cwd / app["source_code_path"]
            if source.is_symlink():
                raise click.ClickException("Refusing to write a symlinked native agent manifest.")
            if not source.is_dir() or not source.resolve().is_relative_to(cwd.resolve()) or source.resolve() == cwd.resolve():
                raise click.ClickException("The durable target requires a staged source directory inside the project.")
            try:
                staged = stage_agent_toml(cwd, source, log)
            except ValueError as exc:
                raise click.ClickException(str(exc)) from exc

        if space_client is not None:
            from ._app_space import validate_space_source

            validate_space_source(cwd, _read_databricks_yml(cwd)["resources"]["apps"][bundle_key])

        # 2c. Auto-resolve mlflow_experiment_id if the bundle wants it and the
        # caller didn't pass one. Looks up / creates an experiment at
        # /Users/<current-user>/<bundle_name>-<target>.
        extra_vars: list[str] = []
        # Track the experiment id we end up deploying with, from either the
        # caller's --var or our auto-create. Used post-poll to grant the app SP
        # access so tracing can land.
        resolved_exp_id = _bundle_var_value(vars, "mlflow_experiment_id")
        declared_bundle_vars = doc.get("variables")
        tracing_warehouse_id = _bundle_var_value(
            vars, "mlflow_tracing_sql_warehouse_id",
        ) or os.environ.get(
            "MLFLOW_TRACING_SQL_WAREHOUSE_ID",
        ) or _bundle_declared_var_value(
            doc, bundle_target, vars, "mlflow_tracing_sql_warehouse_id",
        )
        if auto_experiment and resolved_exp_id is None and not native_cli:
            bundle_name = ((doc.get("bundle") or {}).get("name") or bundle_key)
            catalog_name = _bundle_declared_var_value(
                doc, bundle_target, vars, "catalog",
            )
            schema_name = _bundle_declared_var_value(
                doc, bundle_target, vars, "schema",
            )
            eid = _ensure_experiment_id(
                profile=profile,
                bundle_name=bundle_name,
                bundle_target=bundle_target,
                env_value=None,
                catalog_name=catalog_name,
                schema_name=schema_name,
                table_prefix=_apx_trace_table_prefix(bundle_name),
            )
            if eid:
                resolved_exp_id = eid
                extra_vars.append(f"mlflow_experiment_id={eid}")
        if (
            tracing_warehouse_id
            and isinstance(declared_bundle_vars, dict)
            and "mlflow_tracing_sql_warehouse_id" in declared_bundle_vars
            and _bundle_var_value(vars, "mlflow_tracing_sql_warehouse_id") is None
        ):
            extra_vars.append(
                f"mlflow_tracing_sql_warehouse_id={tracing_warehouse_id}",
            )

        # 2d. Version correlation (issue #404): pass the deploy commit into the
        # app container as APX_GIT_SHA so every trace carries an apx.git_sha tag
        # and `canary analyze --target apps` can attribute traffic per version.
        # The sha is read from the provenance tags already computed for this
        # deploy (single source — never recomputed). Only injected when the
        # bundle declares the `apx_git_sha` variable (new scaffolds do), so
        # pre-#404 bundles keep deploying untouched; an explicit caller
        # `--var apx_git_sha=` always wins.
        from ._apps_registry import GIT_SHA_TAG
        correlation_sha = (extra_version_tags or {}).get(GIT_SHA_TAG)
        if (
            correlation_sha
            and isinstance(declared_bundle_vars, dict)
            and "apx_git_sha" in declared_bundle_vars
            and not any(v.startswith("apx_git_sha=") for v in vars or ())
        ):
            extra_vars.append(f"apx_git_sha={correlation_sha}")
            log(f"  version correlation: APX_GIT_SHA={correlation_sha[:12]} → app env")

        deploy_var_args: list[str] = []
        for v in list(vars or ()) + extra_vars:
            deploy_var_args.extend(["--var", v])

        if not native_direct:
            log("# databricks bundle validate")
            validate_proc = _run_databricks_cmd(
                ["bundle", "validate", "--target", bundle_target] + deploy_var_args + (["--output", "json"] if native_cli else []),
                profile=profile,
            )
            if validate_proc.returncode != 0:
                msg = (
                    f"`databricks bundle validate` failed (exit {validate_proc.returncode}). "
                    f"Last lines:\n{_tail_lines(validate_proc.stderr or validate_proc.stdout)}"
                )
                with _json_cli_errors(json_output, extra={"app_name": app_name}):
                    raise click.ClickException(msg)

        if native_cli:
            from ._agentbricks_deploy import deploy_native_project, validate_cli_deployment

            assert profile is not None  # Required by native preflight before building.
            if native_direct:
                resolved_app = app
            else:
                try:
                    resolved_doc = json.loads(validate_proc.stdout)
                    resolved_app = resolved_doc["resources"]["apps"][bundle_key]
                except (ValueError, KeyError, TypeError) as exc:
                    raise click.ClickException("Bundle validation did not return resolved native app configuration.") from exc
                validate_cli_deployment(resolved_doc, bundle_key=bundle_key, app_name=app_name,
                                        profile=profile, no_run=no_run)
            if not app_name_override and resolved_app.get("name") != app_name:
                raise click.ClickException("Resolved native app name differs from the declaration; choose an explicit --app-name.")
            if (cwd / resolved_app["source_code_path"]).resolve() != source.resolve():
                raise click.ClickException("Resolved native source differs from the staged source that passed image checks.")
            experiment_name = None
            if auto_experiment:
                ws_client = workspace
                if ws_client is None:
                    ws_client = _make_scaffold_workspace_client(profile)
                user_name = ws_client.current_user.me().user_name
                if not isinstance(user_name, str) or not user_name:
                    raise click.ClickException("Could not resolve the tracing experiment owner in the selected workspace.")
                experiment_name = f"/Users/{user_name}/{app_name}-{bundle_target}"
            log("# agentbricks deploy " + app_name)
            deploy_t0 = time.monotonic()
            from ._agentbricks_deploy import native_model_services
            from ._llm import model_service_name

            native_result = deploy_native_project(
                source, app=resolved_app, app_name=app_name, profile=profile,
                experiment_name=experiment_name, transient_env_keys=injected_env_keys,
                model_services=native_model_services(
                    [r.identifier for r in authorization_plan.service_resources if r.kind == "model_service"],
                    model_service_name(authorization_plan.model or ""),
                ),
            )
            deploy_seconds = round(time.monotonic() - deploy_t0, 2)
            run_seconds = None
            resolved_exp_id = native_result.get("trace_experiment_id")
            if resolved_exp_id:
                extra_vars.append(f"mlflow_experiment_id={resolved_exp_id}")
            log(f"  Agent Bricks rollout finished in {deploy_seconds:.1f}s")
        else:
            # 4. databricks bundle deploy
            log("# databricks bundle deploy")
            deploy_t0 = time.monotonic()
            deploy_proc = _run_databricks_cmd(
                ["bundle", "deploy", "--target", bundle_target] + deploy_var_args,
                profile=profile,
            )
            deploy_seconds = round(time.monotonic() - deploy_t0, 2)
            if deploy_proc.returncode != 0:
                msg = (
                    f"`databricks bundle deploy` failed (exit {deploy_proc.returncode}). "
                    f"Last lines:\n{_tail_lines(deploy_proc.stderr or deploy_proc.stdout)}"
                )
                with _json_cli_errors(json_output, extra={"app_name": app_name}):
                    raise click.ClickException(msg)
            log(f"  bundle deploy finished in {deploy_seconds:.1f}s")

            if space_client is not None:
                from ._app_space import runtime_store_env, RUNTIME_STORE_VARIABLES

                assert isinstance(space_name, str)  # Validated before provisioning.
                binding = runtime_store_env(space_client, app_name=app_name, space=space_name, session_store=bound_session)
                bundle_path = cwd / "databricks.yml"
                if bundle_path.is_symlink():
                    raise click.ClickException("Refusing to bind a Runtime Store through symlinked databricks.yml")
                yml, bound_doc = _load_databricks_yml_roundtrip(cwd)
                config = bound_doc["resources"]["apps"][bundle_key].setdefault("config", {})
                env = config.setdefault("env", [])
                generated_binding = all(
                    [entry for entry in env if entry.get("name") == key] ==
                    [{"name": key, "value": "${var." + variable + "}"}]
                    for key, variable in RUNTIME_STORE_VARIABLES.items()
                )
                if generated_binding:
                    for key, value in binding.items():
                        variable = RUNTIME_STORE_VARIABLES[key]
                        deploy_var_args.extend(["--var", f"{variable}={value}"])
                else:
                    # Preserve hand-authored bundles from before declaration-based generation.
                    for key, value in binding.items():
                        matches = [entry for entry in env if entry.get("name") == key]
                        if matches and (len(matches) != 1 or matches[0] != {"name": key, "value": value}):
                            raise click.ClickException(f"Runtime Store binding conflicts with existing {key}; existing configuration preserved.")
                    for key, value in binding.items():
                        if not any(entry.get("name") == key for entry in env):
                            env.append({"name": key, "value": value})
                    _write_databricks_yml_atomic(bundle_path, yml, bound_doc)
                bound = _run_databricks_cmd(
                    ["bundle", "deploy", "--target", bundle_target] + deploy_var_args,
                    profile=profile,
                )
                if bound.returncode != 0:
                    raise click.ClickException("Runtime Store binding deployment failed; app was not started.")
                log("# managed Runtime Store ownership verified and binding deployed")

            # 5. databricks bundle run <bundle_key>
            # bundle run takes the YAML KEY under resources.apps, which may differ
            # from the workspace app name (which is what `apps get` consumes).
            run_seconds: float | None = None
            if not no_run:
                log(f"# databricks bundle run {bundle_key}")
                run_t0 = time.monotonic()
                run_proc = _run_databricks_cmd(
                    ["bundle", "run", bundle_key, "--target", bundle_target] + deploy_var_args,
                    profile=profile,
                )
                run_seconds = round(time.monotonic() - run_t0, 2)
                if run_proc.returncode != 0:
                    if space_client is not None:
                        raise click.ClickException("App Space bundle run failed; the new deployment was not verified.")
                    # Non-fatal — the app may already be running. Surface the tail
                    # and proceed to polling so we still verify readiness.
                    log(f"  bundle run returned {run_proc.returncode} (continuing)")
                    log(f"  last lines:\n{_tail_lines(run_proc.stderr or run_proc.stdout)}")
                else:
                    log(f"  bundle run finished in {run_seconds:.1f}s")
            else:
                log("# --no-run: skipping `databricks bundle run`")

        # 6. Poll for ACTIVE/RUNNING via `databricks apps get`. Skipped with
        # --no-run (issue #413): the app was never started, so polling would just
        # burn the timeout, and the readyz gate below self-skips on the empty
        # app_url. The UC manifest registration (6d) still runs — it records
        # intent/version and doesn't need the app up.
        app_url = ""
        hosting: dict[str, Any] | None = None
        if no_run:
            log("# --no-run: app not started — skipping readiness poll + readyz gate")
        else:
            log(f"# polling `databricks apps get {app_name}` for ACTIVE/RUNNING")
            payload = _poll_app_ready(
                app_name, profile, timeout_seconds=poll_timeout_seconds, log=log,
            )
            app_url = payload.get("url") or ""
            # Report platform placement without inferring it from CLI flags or
            # the server class. Missing fields stay unknown. Readiness does not
            # observe idle scale-down or a later wake.
            hosting = _hosting_report(payload)._asdict()

            # 6b. Grant the app's service principal access to the tracing
            # experiment. The experiment is created under the deploying user, but
            # the app runs as its SP — without this grant every span is dropped.
            # Best-effort.
            sp = payload.get("service_principal_client_id")
            if space_client is None and not native_cli and sp and resolved_exp_id:
                if _grant_experiment_to_sp(resolved_exp_id, sp, profile=profile):
                    log("  granted app SP CAN_MANAGE on tracing experiment")
                if _grant_trace_uc_tables_to_sp(
                    resolved_exp_id,
                    sp,
                    profile=profile,
                    warehouse_id=tracing_warehouse_id,
                ):
                    log("  granted app SP UC permissions on trace tables")

        # 6c. readyz gate: prove the app actually answers + traces, not just that
        # the container booted. A green deploy should mean "the agent works".
        # The check dict is kept for the JSON summary (issue #417); it stays None
        # when the gate is off or --no-run left the app without a URL.
        readyz_checks: dict[str, Any] | None = None
        if readyz_gate and app_url:
            log(f"# readyz gate: GET {app_url}/readyz")
            ok, checks = _check_readyz(app_url, profile=profile, attempts=readyz_attempts)
            if space_client is not None or native_cli:
                ok = ok and isinstance(checks, dict) and checks.get("durable") is True
            if ok and native_cli:
                # /readyz reports agent_execution: not_probed. Prove one model
                # turn separately, and read the managed session back when this
                # deploy knows the store name.
                log(f"# execution smoke: POST {app_url}/api/invocations")
                # bound_session is the store the App binds (project_session_store); the smoke
                # reads a checkpoint back only for an LlmAgent, never a keyed composite.
                smoke = _check_native_execution(
                    app_url,
                    profile=profile,
                    session_store=bound_session,
                    smoke_input=native_smoke_input,
                    smoke_agent=agent,
                )
                if smoke.completed:
                    log(f"  execution: {smoke.detail}")
                else:
                    ok = False
                    if isinstance(checks, dict):
                        checks = {**checks, "agent_execution": smoke.detail}
                    else:
                        checks = {"agent_execution": smoke.detail}
            readyz_checks = checks
            if ok:
                log(f"  readyz: ready ({checks})")
            else:
                # Parse checks dict into human-readable lines so the error
                # names the failing capability rather than dumping raw JSON.
                if isinstance(checks, dict):
                    failing = [
                        f"  • {k}: {v}"
                        for k, v in checks.items()
                        if v not in ("ok", None, True)
                    ]
                    detail = "\n".join(failing) if failing else str(checks)
                else:
                    detail = str(checks)
                log("# fetching app logs for crash context...")
                log_tail = _fetch_app_log_tail(app_name, profile=profile)
                logs_cmd = f"databricks apps logs {app_name}"
                if profile:
                    logs_cmd += f" --profile {profile}"
                # Ledger the failed deploy (issue #401): the broken app IS live,
                # so the UC version trail must record it — tagged failed so no
                # one mistakes it for a healthy version. Best-effort, like the
                # success-path registration.
                if register_uc:
                    _register_apps_manifest_step(
                        module=module,
                        config=_read_apx_agent_config(),
                        app_name=app_name,
                        bundle_target=bundle_target,
                        uc_name_override=uc_name,
                        extra_version_tags={
                            **(extra_version_tags or {}),
                            "apx.apps.readyz": "failed",
                        },
                        experiment_id=resolved_exp_id,
                        profile=profile,
                        load_cwd=(
                            cwd / ".build"
                            if (cwd / ".build" / "pyproject.toml").exists()
                            else cwd
                        ),
                        required=False,
                        log=log,
                    )
                recovery = _apps_readyz_recovery_hint(
                    app_name, profile=profile, uc_name_override=uc_name, log=log,
                )
                msg = (
                    f"readyz gate failed — the app is STILL LIVE, serving in a "
                    f"failed state:\n"
                    f"  app: {app_name}\n"
                    f"  url: {app_url}\n"
                    f"{detail}\n\n"
                    f"App logs (last 40 lines):\n"
                    f"{'─' * 60}\n"
                    f"{log_tail}\n"
                    f"{'─' * 60}\n\n"
                    f"Full logs:  {logs_cmd}\n"
                    f"{recovery}\n"
                    f"(Or re-run with --no-readyz-gate to accept this state.)"
                )
                if json_output:
                    click.echo(json.dumps({
                        "ok": False,
                        "error": msg,
                        "app_name": app_name,
                        "app_url": app_url,
                        "readyz": checks,
                    }, default=str))
                    raise click.exceptions.Exit(1)
                raise click.ClickException(msg)

        # 6d. Register a UC version manifest for the deployed App. Once a UC
        # name resolves, this is part of the deploy contract: failure means the
        # App is live but the governed version ledger is incomplete.
        registered_version: str | None = None
        if register_uc:
            registered_version = _register_apps_manifest_step(
                module=module,
                config=_read_apx_agent_config(),
                app_name=app_name,
                bundle_target=bundle_target,
                uc_name_override=uc_name,
                extra_version_tags=extra_version_tags,
                experiment_id=resolved_exp_id,
                profile=profile,
                load_cwd=(
                    cwd / ".build"
                    if (cwd / ".build" / "pyproject.toml").exists()
                    else cwd
                ),
                required=True,
                log=log,
            )
        else:
            log("# --no-register-uc: skipping the UC version-manifest registration")

        # 6f. Record the App in the workspace agent registry. A missing row
        # fails the deploy (the App stays live). A GRANT failure does not:
        # the row is kept and the deploy warns. --no-run skips it: the step
        # follows readyz, which --no-run skips.
        registry_recorded = registry_tables is not None and not no_run
        if registry_recorded:
            assert registry_tables is not None
            _deploy_registry_step(
                profile=profile, app_name=app_name, app_url=app_url or None,
                tables=registry_tables, module=module, log=log, grants=registry_grants,
            )

        # 6e. Record local deploy history (redeploy convenience) — best-effort,
        # like every other provenance step above. Recorded whenever a UC identity
        # resolves, independent of --no-register-uc: "where does this source
        # live" is meaningful even when the UC write itself was skipped.
        _resolved_history_uc_name = _resolve_apps_uc_name(
            _read_apx_agent_config(), app_name, override=uc_name,
        )
        if _resolved_history_uc_name is not None:
            _record_deploy_history(
                cwd, _resolved_history_uc_name, "apps", extra_version_tags or {},
            )

        # 6b. Best-effort workspace deploy state (does not fail the deploy).
        experiment_id: str | None = None
        for v in list(vars or ()) + extra_vars:
            if v.startswith("mlflow_experiment_id="):
                experiment_id = v.split("=", 1)[1] or None
                break
        deploy_state_recorded = _maybe_write_deploy_state(
            profile=profile,
            app_name=app_name,
            bundle_target=bundle_target,
            app_url=app_url or None,
            experiment_id=experiment_id,
            pin=pin,
            wheel_path=wheel_path,
            log=log,
        )

        # 7. Final report
        if json_output:
            # Enriched summary (issue #417): a CI job records what it shipped —
            # UC name + registered version, git/lock provenance (threaded from the
            # tags stamped on the manifest, never recomputed), and readyz checks.
            from ._apps_registry import GIT_DIRTY_TAG, GIT_SHA_TAG, LOCK_SHA256_TAG
            prov = extra_version_tags or {}
            dirty_tag = prov.get(GIT_DIRTY_TAG)
            click.echo(json.dumps({
                "ok": True,
                "app_name": app_name,
                "app_url": app_url,
                "bundle_target": bundle_target,
                "deploy_seconds": deploy_seconds,
                "run_seconds": run_seconds,
                "uc_name": _resolve_apps_uc_name(
                    _read_apx_agent_config(), app_name, override=uc_name,
                ),
                "version": registered_version,
                "git_sha": prov.get(GIT_SHA_TAG),
                "git_dirty": None if dirty_tag is None else dirty_tag == "true",
                "lock_sha256": prov.get(LOCK_SHA256_TAG),
                # --env / --secret-env (issue #415): key NAMES only, never values.
                "env_keys": injected_env_keys,
                "secret_env_keys": injected_secret_env_keys,
                "readyz": readyz_checks,
                # #823: a swallowed state-write must be visible to CI, not just
                # a human-readable warning line.
                "deploy_state_recorded": deploy_state_recorded,
                "deployment_backend": "agentbricks" if native_cli else "databricks_bundle",
                "hosting": hosting,
                "registry_recorded": registry_recorded,
                "registry_table": registry_tables.agents if registry_tables is not None else None,
            }, default=str))
        elif no_run:
            log(f"# app not started (--no-run); run `databricks bundle run "
                f"{bundle_key} --target {bundle_target}` or rerun without --no-run")
        else:
            log(f"# app ready: {app_name}")
            click.echo(app_url)
        return app_url
    finally:
        if injected_env_keys and not native_direct:
            _scrub_plaintext_env_from_databricks_yml(
                cwd, bundle_key=bundle_key, names=injected_env_keys, log=log,
            )


def _maybe_write_deploy_state(
    *,
    profile: str | None,
    app_name: str,
    bundle_target: str,
    app_url: str | None,
    experiment_id: str | None,
    pin: Any,
    wheel_path: Path | None,
    log: Any,
) -> bool:
    """Persist Apps deploy metadata to ``/Shared/apx-agent/.../_state/``.

    Best-effort: never fails the deploy (the app is already up). Returns
    ``True`` when the state was written, ``False`` when it could not be — the
    caller surfaces that in the final report so a swallowed failure can't leave
    the operator believing the "what's live + who deployed it" audit/drift
    record exists when it does not (#823).
    """
    try:
        ws = _make_scaffold_workspace_client(profile)
        state = ApxAppDeployState(
            app_name=app_name,
            bundle_target=bundle_target,
            app_url=app_url,
            experiment_id=experiment_id,
            framework_ref=getattr(pin, "pinned_ref", None),
            running_sha=getattr(pin, "running_sha", None),
            wheel_name=wheel_path.name if wheel_path else None,
            deployed_at=utc_now_iso(),
        )
        save_deploy_state(
            ws,
            state,
            deployer=resolve_deployer(ws),
            action="update",
        )
        log(f"# wrote deploy state: /Shared/apx-agent/{app_name}/_state/{bundle_target}.json")
        return True
    except Exception as exc:
        # Loud, not buried: name the consequence so it isn't lost in the
        # deploy stream as a passing "# warning:" line (#823).
        log(
            f"# ⚠ deploy state NOT recorded ({exc}) — the audit/drift record "
            f"for {app_name!r} ({bundle_target}) is missing; `agents status` "
            f"and drift detection will be incomplete until the next successful "
            f"deploy."
        )
        return False


# ---------------------------------------------------------------------------
# destroy / status (Apps workspace state)
# ---------------------------------------------------------------------------


@main.command()
@click.option(
    "--bundle-target", "--environment", default="dev",
    help="Environment to destroy: dev or prod for native Agent Bricks apps; "
         "the databricks.yml target name for existing Bundle projects.",
)
@click.option(
    "--profile", default=None,
    help="Databricks CLI profile for bundle destroy + workspace state.",
)
@click.option(
    "--yes", "assume_yes", is_flag=True,
    help="Skip interactive confirmation.",
)
@click.option("--json-output", is_flag=True, help="Emit a JSON summary.")
def destroy(
    bundle_target: str,
    profile: str | None,
    assume_yes: bool,
    json_output: bool,
) -> None:
    """Tear down the App and its owned Runtime Store, preserving session and memory stores."""
    from ._inspection import _load_agent_config
    from ._agentbricks_deploy import cleanup_app_runtime
    from ._models import is_native_durable_project

    cwd = Path.cwd()
    config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    native = config is not None and config.target == "durable_agent_server"
    # Apps API apps deploy without a Bundle, so a declared App Space does not
    # route teardown to `bundle destroy` (#1356); only Bundle-managed space
    # deploys (the Agent Bricks backend) take the Bundle path.
    native_cli = config is not None and is_native_durable_project(config)
    _preflight_apps(cwd, native=native_cli)
    with _json_cli_errors(json_output):
        if native and not profile:
            raise click.ClickException("Native teardown requires an explicit --profile.")
        app_name = _resolve_project_app_name(cwd, bundle_target=bundle_target, profile=profile)

    state_summary = ""
    try:
        from databricks.sdk import WorkspaceClient

        ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
        prior = load_deploy_state(ws, app_name, bundle_target)
        if prior is not None:
            state_summary = (
                f" (url={prior.app_url or '?'}, deployed_at={prior.deployed_at})"
            )
    except Exception:
        ws = None  # type: ignore[assignment]
        prior = None

    click.echo(
        f"Destroy app={app_name} bundle-target={bundle_target}{state_summary}",
        err=True,
    )
    if not assume_yes:
        click.confirm("Delete the App and its owned Runtime Store data? Session and memory stores are preserved.", abort=True)

    with _json_cli_errors(json_output, extra={"app_name": app_name}):
        if ws is None:
            raise click.ClickException("Cannot connect to the workspace for ownership checks; nothing deleted.")
        app_exists = cleanup_app_runtime(ws, app_name, native=native)
        if native_cli:
            if app_exists:
                try:
                    ws.apps.delete(app_name)
                except Exception as exc:
                    raise click.ClickException("App deletion failed after Runtime Store cleanup; retry teardown. Deploy state retained.") from exc
        else:
            proc = _run_databricks_cmd(
                ["bundle", "destroy", "--target", bundle_target, "--auto-approve"], profile=profile,
            )
            if proc.returncode != 0:
                raise click.ClickException(f"`databricks bundle destroy` failed (exit {proc.returncode}). Retry teardown; deploy state retained.")

    try:
        if ws is None:
            from databricks.sdk import WorkspaceClient

            ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
        delete_deploy_state(ws, app_name, bundle_target)
        click.echo(
            f"# cleared deploy state: /Shared/apx-agent/{app_name}/_state/"
            f"{bundle_target}.json",
            err=True,
        )
    except Exception as exc:
        click.echo(f"# warning: could not clear deploy state ({exc})", err=True)

    # The state file is gone; the per-app state folder it lived in is
    # deploy-created litter when nothing else remains (#1364). Remove `_state`
    # and the app folder only while both list empty — a non-empty folder is
    # kept, a missing one is not an error, and a removal failure is a warning,
    # never a teardown failure. The Bundle path keeps its current behavior.
    if native_cli:
        try:
            removed_state_dir = remove_empty_state_dir(ws, app_name)
            if removed_state_dir is not None:
                click.echo(f"# removed empty state folder: {removed_state_dir}", err=True)
        except Exception as exc:
            click.echo(f"# warning: could not remove the empty state folder ({exc})", err=True)

    # The App is gone at this point (a failed delete raises above and never
    # reaches this). Remove the upload folder the Apps API deploy created
    # (#1360); like the state clear, a failure here is a warning, not a
    # teardown failure.
    if config is not None and config.deploy is not None and config.deploy.backend == "apps_api":
        from ._apps_api_deploy import remove_upload_folder

        try:
            removed = remove_upload_folder(ws, app_name)
            if removed is not None:
                click.echo(f"# removed upload folder: {removed}", err=True)
        except Exception as exc:
            click.echo(f"# warning: could not remove the app upload folder ({exc})", err=True)

    if json_output:
        click.echo(json.dumps({
            "ok": True,
            "app_name": app_name,
            "bundle_target": bundle_target,
            "destroyed": True,
        }))
    else:
        click.echo(f"destroyed {app_name} ({bundle_target})")


# ---------------------------------------------------------------------------
# preview — per-branch preview environments (#1317, stage 1)
# ---------------------------------------------------------------------------


@main.group(name="preview", cls=_ApxGroup)
def preview() -> None:
    """Per-branch preview apps: deploy a throwaway copy, tear it down."""


def _preview_workspace_client(profile: str | None) -> Any:
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient(profile=profile) if profile else WorkspaceClient()


def _preview_branch_or_none(branch: str | None, pr_number: int | None, cwd: Path) -> str | None:
    from . import _preview as pv

    if branch is not None:
        return pv.resolve_preview_branch(branch, cwd=cwd)
    try:
        return pv.resolve_preview_branch(None, cwd=cwd)
    except click.ClickException:
        if pr_number is None:
            raise
        return None


def _preview_bundle_yml_swap(cwd: Path, bundle_key: str, target: str, names: Any) -> bytes:
    """Write the throwaway preview target into databricks.yml; return the original bytes."""
    import yaml

    from . import _preview as pv

    doc = _read_databricks_yml(cwd)
    targets = doc.setdefault("targets", {})
    if target in targets:
        raise click.ClickException(
            f"databricks.yml already declares a {target!r} target; refusing to clobber it."
        )
    targets[target] = {"resources": {"apps": {bundle_key: {
        "name": names.app_name,
        "description": pv.preview_marker(names.slug),
    }}}}
    yml_path = cwd / "databricks.yml"
    original = yml_path.read_bytes()
    yml_path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return original


def _preview_bundle_deploy(
    *, cwd: Path, route: Any, names: Any, profile: str | None,
    env_pairs: tuple[str, ...], json_output: bool, log: Any,
) -> str:
    from . import _preview as pv

    target = pv.preview_target_name(names.slug)
    original = _preview_bundle_yml_swap(cwd, route.bundle_key, target, names)
    log(f"# wrote throwaway bundle target {target} (app {names.app_name}); databricks.yml is restored after the deploy")
    try:
        return _deploy_apps(
            module="agent:agent", profile=profile, bundle_target=target,
            no_run=False, auto_update_yml=False, auto_build_wheel=True,
            env_pairs=env_pairs, json_output=json_output,
            app_name_override=names.app_name,
        )
    finally:
        (cwd / "databricks.yml").write_bytes(original)
        log("# restored databricks.yml (throwaway preview target removed)")


def _preview_bundle_destroy(*, cwd: Path, route: Any, names: Any, profile: str | None, log: Any) -> None:
    from . import _preview as pv

    target = pv.preview_target_name(names.slug)
    original = _preview_bundle_yml_swap(cwd, route.bundle_key, target, names)
    try:
        proc = _run_databricks_cmd(
            ["bundle", "destroy", "--target", target, "--auto-approve"], profile=profile,
        )
        if proc.returncode != 0:
            raise click.ClickException(
                f"`databricks bundle destroy` failed (exit {proc.returncode}). Retry teardown; deploy state retained."
            )
    finally:
        (cwd / "databricks.yml").write_bytes(original)
        log("# restored databricks.yml (throwaway preview target removed)")


_PREVIEW_BRANCH_OPT = click.option(
    "--branch", default=None,
    help="Branch to preview. Default: $GITHUB_HEAD_REF, else the current git branch.",
)
_PREVIEW_PR_OPT = click.option(
    "--pr", "pr_number", type=int, default=None,
    help="Pull-request number; the preview app is named pr-<n>.",
)
_PREVIEW_PROFILE_OPT = click.option(
    "--profile", default=None,
    help="Databricks CLI profile for the preview workspace.",
)
_PREVIEW_TARGET_OPT = click.option(
    "--bundle-target", "--environment", default="dev",
    help="Deployment environment label for deploy state and tracing (Apps API path).",
)
_PREVIEW_JSON_OPT = click.option("--json-output", is_flag=True, help="Emit a JSON summary.")
_PREVIEW_BRANCH_TTL_OPT = click.option(
    "--branch-ttl", default=None, metavar="DURATION",
    help="Lakebase data-branch TTL (e.g. 36h, 2d; max 30d). Default: "
         "[tool.apx.preview] branch_ttl, else 24h.",
)
_PREVIEW_DRY_RUN_OPT = click.option("--dry-run", is_flag=True, help="Print the plan; change nothing.")
_PREVIEW_YES_OPT = click.option("--yes", "-y", "assume_yes", is_flag=True, help="Skip interactive confirmation.")
_PREVIEW_CLONE_TABLES_OPT = click.option(
    "--clone-tables", is_flag=True, default=False,
    help="Clone the declared UC tables into a per-preview schema (<schema>__<slug>) and bind "
         "the preview app to the clones. Default: [tool.apx.preview] clone_tables, else off.",
)
_PREVIEW_CLONE_MODE_OPT = click.option(
    "--clone-mode", type=click.Choice(["shallow", "deep"]), default="shallow", show_default=True,
    help="CREATE TABLE ... CLONE variant. Deep copies the data; over the "
         "[tool.apx.preview] deep_clone_confirm_bytes threshold it needs --yes.",
)
_PREVIEW_STRICT_OPT = click.option(
    "--strict", is_flag=True, default=False,
    help="Fail the preview when a declared table cannot be cloned "
         "(default: report it and keep main's table).",
)
_PREVIEW_APPLY_GRANTS_OPT = click.option(
    "--apply-grants", is_flag=True, default=False,
    help="Run the printed clone GRANTs as the invoking user (default: print only, never automatic).",
)


@preview.command("up")
@_PREVIEW_BRANCH_OPT
@_PREVIEW_PR_OPT
@_PREVIEW_PROFILE_OPT
@_PREVIEW_TARGET_OPT
@click.option(
    "--env", "env_pairs", multiple=True, metavar="KEY=VALUE",
    help="Extra runtime env var for the preview app. Repeatable. APX_PREVIEW and "
         "APX_PREVIEW_BRANCH are reserved and set from the branch.",
)
@_PREVIEW_BRANCH_TTL_OPT
@_PREVIEW_CLONE_TABLES_OPT
@_PREVIEW_CLONE_MODE_OPT
@_PREVIEW_STRICT_OPT
@_PREVIEW_APPLY_GRANTS_OPT
@_PREVIEW_JSON_OPT
@_PREVIEW_DRY_RUN_OPT
@_PREVIEW_YES_OPT
def preview_up(
    branch: str | None,
    pr_number: int | None,
    profile: str | None,
    bundle_target: str,
    env_pairs: tuple[str, ...],
    branch_ttl: str | None,
    clone_tables: bool,
    clone_mode: str,
    strict: bool,
    apply_grants: bool,
    json_output: bool,
    dry_run: bool,
    assume_yes: bool,
) -> None:
    """Deploy a throwaway preview copy of this project's app for a branch or PR.

    The preview deploys under a derived name (pr-<n>, or <app>-<branch-slug>)
    through the same code path as `agents deploy`, marked so `preview down`
    can tell it apart from an app it did not create. Managed memory and
    session stores are shared with the base deployment — no per-preview store
    is created. A project that declares Lakebase data gets one copy-on-write
    data branch per preview (--branch-ttl, default 24h, max 30d), created
    before the rollout so the app starts already bound to it. With
    --clone-tables the declared UC tables are cloned into a per-preview
    <schema>__<slug> schema and the app is bound to the clones; the GRANTs
    the preview principal needs are printed and applied only with
    --apply-grants. The Agent Bricks (native) deploy path cannot rename apps
    and is rejected before any workspace change.
    """
    from . import _preview as pv
    from . import _preview_genie as pgenie
    from . import _preview_lakebase as lb
    from . import _preview_uc as puc

    cwd = Path.cwd()

    def log(msg: str) -> None:
        click.echo(msg, err=True)

    with _json_cli_errors(json_output):
        route = pv.detect_preview_route(cwd)
        resolved_branch = _preview_branch_or_none(branch, pr_number, cwd)
        names = pv.derive_preview_names(route.base_app_name, branch=resolved_branch, pr=pr_number)
        ctx = pv.PreviewContext(
            base_app_name=route.base_app_name, app_name=names.app_name, slug=names.slug,
            branch=resolved_branch, pr=pr_number, bundle_target=bundle_target, profile=profile,
            cwd=cwd, branch_ttl_seconds=lb.resolve_branch_ttl(branch_ttl, cwd),
            clone_tables=puc.resolve_clone_enabled(clone_tables, cwd), clone_mode=clone_mode,
            strict=strict, apply_grants=apply_grants, assume_yes=assume_yes,
        )
        provider_env: list[str] = []
        provider_steps: dict[str, str] = {}
        for provider in pv.PREVIEW_RESOURCE_PROVIDERS:
            for key, value in provider.env(ctx).items():
                provider_env.append(f"{key}={value}")
            provider_steps[f"provider:{provider.name}"] = provider.plan(ctx)
        static_env = pv.preview_env_pairs(names.slug, (*provider_env, *env_pairs))
        effective_target = pv.preview_target_name(names.slug) if route.path == "bundle" else bundle_target

        if dry_run:
            _emit_preview_up_plan(
                route=route, names=names, branch=resolved_branch, pr_number=pr_number,
                bundle_target=effective_target, full_env=static_env,
                provider_steps=provider_steps, json_output=json_output,
            )
            return

        from databricks.sdk.errors import NotFound

        if route.path == "apps_api" and not profile:
            raise click.ClickException(
                "Apps API preview requires an explicit --profile (same contract as agents deploy)."
            )
        _preview_deploy_preflight(cwd)
        ws = _preview_workspace_client(profile)
        try:
            existing = ws.apps.get(names.app_name)
        except NotFound:
            existing = None
        except Exception as exc:
            raise click.ClickException(
                f"Could not read app {names.app_name!r}: {exc}. Check workspace access and retry."
            ) from exc
        if existing is not None and not pv.is_preview_app(existing.description):
            raise click.ClickException(
                f"App {names.app_name!r} exists and was not created by `apx-agent preview up` "
                "(no [apx-preview …] description marker); refusing to overwrite it. "
                "Pick another branch/--pr, or remove the app by hand if it is stale."
            )
        if names.truncated:
            log(f"# warning: branch slug was truncated to fit the 30-char Apps name limit; "
                f"a stable hash suffix keeps {names.app_name!r} unique")
        capacity = pv.store_capacity_warning(ws)
        if capacity is not None:
            log(f"# warning: {capacity}")
        log(f"# preview up: {route.base_app_name} -> {names.app_name} (path {route.path})")

        # Providers create what the app must start bound to (e.g. the Lakebase
        # data branch) before the rollout; their dependent env joins the deploy.
        prepared_env: list[str] = []
        for provider in pv.PREVIEW_RESOURCE_PROVIDERS:
            for key, value in provider.prepare(ctx, ws).items():
                prepared_env.append(f"{key}={value}")
        full_env = pv.preview_env_pairs(names.slug, (*provider_env, *prepared_env, *env_pairs))

        # Genie copies: agent.toml genie_agent bindings are repointed at the
        # copies for the deploy only; the file is restored byte-for-byte after.
        with pgenie.staged_space_bindings(cwd, pgenie.overrides_from_env_pairs(full_env)):
            if route.path == "apps_api":
                description = pv.preview_marker(names.slug)
                base_description = route.config.description if route.config is not None else None
                if isinstance(base_description, str) and base_description.strip():
                    description = f"{description} {base_description.strip()}"
                _deploy_apps(
                    module="agent:agent", profile=profile, bundle_target=bundle_target,
                    no_run=False, auto_update_yml=False, auto_build_wheel=True,
                    env_pairs=tuple(full_env), json_output=json_output,
                    app_name_override=names.app_name, description_override=description,
                )
            else:
                _preview_bundle_deploy(
                    cwd=cwd, route=route, names=names, profile=profile,
                    env_pairs=tuple(full_env), json_output=json_output, log=log,
                )
        for provider in pv.PREVIEW_RESOURCE_PROVIDERS:
            provider.up(ctx, ws)


def _preview_deploy_preflight(cwd: Path) -> None:
    """The deploy's agent.toml preflight, before preview providers create anything (#1343).

    ``preview up`` used to hit ``require_agent_toml_ok`` only inside the deploy,
    after provider ``prepare`` had already created Lakebase branches, UC clones,
    or Genie copies — a bad ``[auth.user]`` then failed late, leaving those
    objects behind. Run the same check on the same inputs first. Projects with
    no agent.toml skip it: the deploy check only warns there, so there is no
    FAIL to surface early.
    """
    if not (cwd / "agent.toml").is_file():
        return
    from ._agent_toml import require_agent_toml_ok
    from ._apps_authorization import compile_authorization_plan

    try:
        config, agent = _config_from_project_or_agent(cwd, "agent:agent")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if agent is None:
        agent = _load_finalized_agent("agent:agent")
    if config is not None:
        config = _merged_config(agent, config)
    try:
        plan = compile_authorization_plan(
            agent,
            model=config.model if config is not None else _APPS_DEFAULT_MODEL,
            agent_identity=config.identity if config is not None else None,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    require_agent_toml_ok(cwd, agent, plan, config)


def _emit_preview_up_plan(
    *, route: Any, names: Any, branch: str | None, pr_number: int | None,
    bundle_target: str, full_env: list[str], provider_steps: dict[str, str],
    json_output: bool,
) -> None:
    """Print the ``preview up --dry-run`` plan; local files only, no workspace calls."""
    env_keys = [pair.partition("=")[0] for pair in full_env]
    steps: dict[str, str] = dict(provider_steps)
    if route.path == "apps_api":
        steps.update({
            "collision": "refuse unless an existing app of this name carries the [apx-preview] marker",
            "stage": "copy source, agent.toml, app.yaml",
            "stores": "get-or-create the BASE memory/session stores (no per-preview store)",
            "app": "get-or-create the app under the preview name with the [apx-preview] marker",
            "grants": "create-update user_api_scopes,resources (dedicated) or check inherited space policy",
            "runtime": "get-or-create Runtime Store keyed by the preview app name",
            "rollout": "databricks sync then apps deploy",
            "verify": "poll RUNNING, /readyz durable, execution smoke",
        })
    else:
        steps.update({
            "collision": "refuse unless an existing app of this name carries the [apx-preview] marker",
            "target": f"write throwaway bundle target {bundle_target} (restored after deploy)",
            "validate": "databricks bundle validate",
            "deploy": "databricks bundle deploy",
            "run": "databricks bundle run",
            "verify": "poll RUNNING + readyz gate",
            "restore": "restore databricks.yml byte-for-byte",
        })
    state_path = f"/Shared/apx-agent/{names.app_name}/_state/{bundle_target}.json"
    upload_path = f"/Workspace/Users/<current-user>/apx_deployments/{names.app_name}"
    payload = {
        "plan": True, "preview": True, "deployment_path": route.path,
        "base_app_name": route.base_app_name, "app_name": names.app_name,
        "slug": names.slug, "branch": branch, "pr": pr_number,
        "bundle_target": bundle_target, "name_truncated": names.truncated,
        "state_path": state_path,
        "env_keys": env_keys, "steps": steps,
    }
    if route.path == "apps_api":
        payload["upload_path"] = upload_path
    if json_output:
        click.echo(json.dumps(payload))
        return
    click.echo("# DRY RUN — preview plan only; nothing validated, written, or deployed")
    click.echo(f"path: {route.path}")
    click.echo(f"base app: {route.base_app_name}")
    click.echo(f"preview app: {names.app_name}"
               + ("  (branch slug truncated; hash suffix keeps it unique)" if names.truncated else ""))
    click.echo(f"branch: {branch or '<unresolved>'}  pr: {pr_number if pr_number is not None else '<none>'}")
    click.echo(f"state: {state_path}")
    if route.path == "apps_api":
        click.echo(f"upload: {upload_path}")
    else:
        click.echo(f"bundle target: {bundle_target} (temporary; databricks.yml restored after deploy)")
    click.echo("env keys: " + ", ".join(env_keys))
    click.echo("steps:")
    for step, disposition in steps.items():
        click.echo(f"  {step}: {disposition}")


def _preview_unregister_from_registry(ws: "WorkspaceClient", app_name: str, log: Callable[[str], None]) -> None:
    """Remove the preview app's rows from the shared agent registry (#1340).

    Preview deploys record the app under the same agent_id derivation as
    `agents deploy` (``_slug(f"{name}_{host_short}")``); teardown deletes those
    rows through the same helper `agents delete` uses. The shared
    ``<catalog>.apx`` schema and its tables are NEVER dropped — other agents
    may be recorded there. Missing tables (nothing was ever recorded) are a
    quiet skip, and a removal failure warns without failing the teardown, so a
    second `preview down` still exits 0.
    """
    from apx_agent._publish import _slug, remove_from_registry

    cfg = _read_apx_agent_config()
    try:
        tables = _cli_registry_tables(ws, cfg, None, None)
        exists = (
            ws.tables.exists(tables.agents).table_exists is True
            and ws.tables.exists(tables.tools).table_exists is True
        )
    except Exception as exc:
        log(f"# registry: cleanup skipped (could not resolve or reach the registry tables: {exc})")
        return
    if not exists:
        return  # nothing was ever recorded here
    host = getattr(getattr(ws, "config", None), "host", None)
    host_short = host.replace("https://", "").split(".")[0] if isinstance(host, str) else ""
    agent_id = _slug(f"{app_name}_{host_short}")
    try:
        remove_from_registry(
            agent_id=agent_id, registry_table=tables.agents, tools_table=tables.tools, ws=ws,
        )
        log(f"# registry: removed {app_name} from {tables.agents} / {tables.tools}")
    except Exception as exc:
        log(f"# warning: could not remove {app_name} from the agent registry: {exc}")


def _app_is_deleting(app: Any) -> bool:
    """True when a just-deleted app is still returned mid-teardown (#1341).

    ``apps.get`` often keeps returning a deleted app while its compute tears
    down; ``compute_status.state`` then reads DELETING. Compared as a string so
    both the SDK enum and plain test doubles match.
    """
    state = getattr(getattr(app, "compute_status", None), "state", None)
    return state is not None and str(state).upper().endswith("DELETING")


@preview.command("down")
@_PREVIEW_BRANCH_OPT
@_PREVIEW_PR_OPT
@_PREVIEW_PROFILE_OPT
@_PREVIEW_TARGET_OPT
@_PREVIEW_JSON_OPT
@_PREVIEW_DRY_RUN_OPT
@_PREVIEW_YES_OPT
def preview_down(
    branch: str | None,
    pr_number: int | None,
    profile: str | None,
    bundle_target: str,
    json_output: bool,
    dry_run: bool,
    assume_yes: bool,
) -> None:
    """Tear down the preview app for a branch or PR.

    Idempotent: a missing (or already-deleted) app reports "nothing to do"
    with exit code 0 — provider resources such as the Lakebase data branch
    are still torn down, and the preview app's rows are removed from the
    shared agent registry (the registry schema and tables are never dropped).
    Only an app carrying the [apx-preview …] description marker is deleted —
    an app `preview up` did not create is refused. Session and memory stores
    are preserved.
    """
    from . import _preview as pv
    from . import _preview_lakebase as lb
    from ._agentbricks_deploy import cleanup_app_runtime

    cwd = Path.cwd()

    def log(msg: str) -> None:
        click.echo(msg, err=True)

    with _json_cli_errors(json_output):
        route = pv.detect_preview_route(cwd)
        resolved_branch = _preview_branch_or_none(branch, pr_number, cwd)
        names = pv.derive_preview_names(route.base_app_name, branch=resolved_branch, pr=pr_number)
        ctx = pv.PreviewContext(
            base_app_name=route.base_app_name, app_name=names.app_name, slug=names.slug,
            branch=resolved_branch, pr=pr_number, bundle_target=bundle_target, profile=profile,
            cwd=cwd, branch_ttl_seconds=lb.resolve_branch_ttl(None, cwd), assume_yes=assume_yes,
        )
        effective_target = pv.preview_target_name(names.slug) if route.path == "bundle" else bundle_target

        if dry_run:
            state_path = f"/Shared/apx-agent/{names.app_name}/_state/{effective_target}.json"
            steps = {
                "check": "read the app; missing or already deleting -> nothing to do (idempotent)",
                "marker": "refuse to delete an app without the [apx-preview] marker",
                "runtime": "clean the owned Runtime Store (session/memory stores preserved)",
                "delete": "delete the app" if route.path == "apps_api"
                          else f"databricks bundle destroy --target {effective_target} (throwaway target, restored after)",
                "registry": "remove the preview app's rows from the shared agent registry "
                            "(the registry schema and tables are never dropped; missing tables tolerated)",
                "state": "clear deploy state (best-effort)",
            }
            for provider in pv.PREVIEW_RESOURCE_PROVIDERS:
                steps[f"provider:{provider.name}"] = provider.down_plan(ctx)
            payload = {
                "plan": True, "preview": True, "action": "down",
                "deployment_path": route.path, "app_name": names.app_name,
                "bundle_target": effective_target,
                "state_path": state_path,
                "steps": steps,
            }
            if json_output:
                click.echo(json.dumps(payload))
            else:
                click.echo("# DRY RUN — preview teardown plan only; nothing changed")
                click.echo(f"preview app: {names.app_name}")
                click.echo(f"state: {state_path}")
                click.echo("steps:")
                for step, disposition in steps.items():
                    click.echo(f"  {step}: {disposition}")
            return

        from databricks.sdk.errors import NotFound

        ws = _preview_workspace_client(profile)
        try:
            app = ws.apps.get(names.app_name)
        except NotFound:
            app = None
        except Exception as exc:
            raise click.ClickException(
                f"Could not read app {names.app_name!r}: {exc}. Check workspace access and retry."
            ) from exc
        if app is None:
            try:
                delete_deploy_state(ws, names.app_name, effective_target)
            except Exception as exc:
                log(f"# warning: could not clear deploy state ({exc})")
            # The app may be gone while provider-owned resources (e.g. the
            # Lakebase data branch) remain — tear those down too, in reverse
            # provider order so the Genie copies go before the UC clone
            # schema they read.
            for provider in reversed(pv.PREVIEW_RESOURCE_PROVIDERS):
                provider.down(ctx, ws)
            _preview_unregister_from_registry(ws, names.app_name, log)
            log(f"# nothing to do: no preview app {names.app_name}")
            if json_output:
                click.echo(json.dumps({
                    "ok": True, "app_name": names.app_name, "bundle_target": effective_target,
                    "destroyed": False, "nothing_to_do": True,
                }))
            else:
                click.echo(f"nothing to do: no preview app {names.app_name} ({effective_target})")
            return
        if not pv.is_preview_app(app.description):
            raise click.ClickException(
                f"App {names.app_name!r} does not carry the [apx-preview …] marker; "
                "refusing to delete an app `preview up` did not create."
            )
        # A just-deleted app is often still returned mid-teardown; treat it as
        # already gone (#1341) — no confirmation prompt, no second delete.
        already_deleting = _app_is_deleting(app)
        if not already_deleting and not assume_yes:
            click.confirm(
                f"Delete preview app {names.app_name} and its owned Runtime Store data? "
                "Session and memory stores are preserved.",
                abort=True,
            )
        native = route.config is not None and route.config.target == "durable_agent_server"
        # cleanup_app_runtime also reports False when the app and its Runtime
        # Store are already gone — a second `down` then has nothing to destroy.
        app_exists = False if already_deleting else cleanup_app_runtime(ws, names.app_name, native=native)
        if route.path == "bundle":
            if app_exists:
                _preview_bundle_destroy(cwd=cwd, route=route, names=names, profile=profile, log=log)
        elif app_exists:
            try:
                ws.apps.delete(names.app_name)
            except Exception as exc:
                raise click.ClickException(
                    "App deletion failed after Runtime Store cleanup; retry teardown. Deploy state retained."
                ) from exc
        # Reverse provider order: the Genie copies are deleted before the UC
        # clone schema they read is dropped (see PreviewResourceProvider).
        for provider in reversed(pv.PREVIEW_RESOURCE_PROVIDERS):
            provider.down(ctx, ws)
        _preview_unregister_from_registry(ws, names.app_name, log)
        try:
            delete_deploy_state(ws, names.app_name, effective_target)
            if app_exists:
                log(f"# cleared deploy state: /Shared/apx-agent/{names.app_name}/_state/{effective_target}.json")
        except Exception as exc:
            log(f"# warning: could not clear deploy state ({exc})")
        if json_output:
            click.echo(json.dumps({
                "ok": True, "app_name": names.app_name, "bundle_target": effective_target,
                "destroyed": app_exists, "nothing_to_do": not app_exists,
            }))
        elif app_exists:
            click.echo(f"destroyed preview {names.app_name} ({effective_target})")
        else:
            click.echo(f"nothing to do: no preview app {names.app_name} ({effective_target})")


@preview.command("promote")
@_PREVIEW_PR_OPT
@_PREVIEW_PROFILE_OPT
@_PREVIEW_DRY_RUN_OPT
def preview_promote(pr_number: int | None, profile: str | None, dry_run: bool) -> None:
    """Promote the branch's Genie space definitions and pinned instructions to main.

    Runs on merge — the preview-env.yml workflow calls it for merged PRs,
    before `preview down`. Each declared space-as-code file ([tool.apx.preview]
    genie_spaces) is pushed to main's recorded space in place: never created,
    never deleted, and a missing recorded id fails clearly. Changed pinned
    instructions are registered as a new numbered version of the bound prompt
    and a pin-bump pull request is opened (never merged) through the
    prompt-pin flow. A PR closed without merging is a no-op. Preview data —
    rows, conversations, memories, Lakebase branches, UC clones — is never
    promoted.
    """
    from . import _preview_genie as pgenie

    cwd = Path.cwd()
    if dry_run:
        pgenie.echo_promote_plan(cwd, pr_number)
        return
    if pr_number is not None and not pgenie.pr_is_merged(pr_number, cwd):
        click.echo(f"PR #{pr_number} was closed without merging; nothing to promote.")
        return
    ws = _preview_workspace_client(profile)
    promoted = pgenie.promote_spaces(cwd, ws)
    url = pgenie.promote_instruction(cwd)
    if url is not None:
        click.echo(f"pin-bump PR: {url}")
    if not promoted and url is None:
        click.echo(
            "nothing to promote: no declared Genie space files and the pinned instructions are current"
        )


def _show_deploy_state_status(
    bundle_target: str,
    profile: str | None,
    json_output: bool,
) -> None:
    """Show workspace-backed Apps deploy state for this project."""
    from ._inspection import _load_agent_config

    cwd = Path.cwd()
    config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    native = config is not None and config.target == "durable_agent_server"
    with _json_cli_errors(json_output):
        app_name = _resolve_project_app_name(cwd, bundle_target=bundle_target if native else None, profile=profile)

    from databricks.sdk import WorkspaceClient

    ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    state = load_deploy_state(ws, app_name, bundle_target)
    if native:
        with _json_cli_errors(json_output):
            try:
                deployment = ws.apps.get(app_name).as_dict()
            except Exception as exc:
                raise click.ClickException("Cannot read native deployment status; check App name and workspace access.") from exc
            if deployment.get("name") != app_name:
                raise click.ClickException("Workspace returned an unexpected App identity.")
        payload = {"ok": True, "app_name": app_name,
                   "state": state.model_dump_workspace() if state is not None else None,
                   "deployment": deployment}
        click.echo(json.dumps(payload, indent=None if json_output else 2))
        return
    if state is None:
        msg = f"no deploy state for {app_name}/{bundle_target}"
        if json_output:
            click.echo(json.dumps({
                "ok": True,
                "app_name": app_name,
                "bundle_target": bundle_target,
                "state": None,
            }))
        else:
            click.echo(msg)
        return

    payload = state.model_dump_workspace()
    if json_output:
        click.echo(json.dumps({"ok": True, "state": payload}))
    else:
        click.echo(json.dumps(payload, indent=2))


# ---------------------------------------------------------------------------
# publish-tools
# ---------------------------------------------------------------------------


@uc.command("publish")
@click.option("--module", default="agent:agent", help='Agent module spec.')
@click.option("--dry-run", is_flag=True, help="Report what would publish without writing.")
@click.option("--tools-table", default=None,
              help="UC Delta tools registry table. Defaults to tools_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_tools.")
@click.option("--no-registry", is_flag=True, help="Skip the tools registry write (UC publish only).")
@click.option("--profile", default=None, help="Databricks CLI profile.")
@click.option("--json-output", "json_output", is_flag=True,
              help="Emit a single JSON summary on stdout instead of text.")
def publish_tools_cmd(
    module: str,
    dry_run: bool,
    tools_table: str | None,
    no_registry: bool,
    profile: str | None,
    json_output: bool,
) -> None:
    """Publish all @tool(uc=...) decorated tools to Unity Catalog.

    Also registers each tool as a standalone entry in the org tools registry
    (``<workspace default catalog>.apx.agent_tools`` by default) so they are discoverable by any
    agent without being tied to a specific agent deployment. That registry
    write is deprecated (#1430) — the Tool Registry source of truth is the
    published Unity Catalog objects themselves — and prints a deprecation
    notice; set APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1 to restore the previous
    silent behavior for one release. A registry-write
    failure is reported but still fails the command's exit code (like
    ``agents deploy``'s step ledger) — it never fails silently while still
    exiting 0.
    """
    from apx_agent import publish_tools_to_uc
    from apx_agent._publish import (
        STANDALONE_TOOLS_REGISTRY_ENV,
        publish_standalone_tools_to_registry,
        standalone_tools_registry_notice,
    )
    from apx_agent._resources import _iter_tool_fns
    from apx_agent._tool import get_tool_metadata

    with _json_cli_errors(json_output):
        cfg = _read_apx_agent_config()
        profile = profile or cfg.get("profile") or os.environ.get("DATABRICKS_CONFIG_PROFILE")
        if profile:
            os.environ["DATABRICKS_CONFIG_PROFILE"] = profile

        agent = _load_finalized_agent(module)
        results = publish_tools_to_uc(agent, dry_run=dry_run)
        if not results:
            if json_output:
                click.echo(json.dumps({"ok": True, "published": [], "registry": None}))
            else:
                click.echo("No @tool(uc=...) decorated tools found in this agent.")
                click.echo("To publish a tool, decorate a function with @tool(uc='catalog.schema.fn_name'):")
                click.echo("  from apx_agent import tool")
                click.echo("  @tool(uc='main.tools.my_fn')")
                click.echo("  def my_fn(x: str) -> str: ...")
            return
        if not json_output:
            for r in results:
                prefix = "DRY-RUN" if r.skipped else "PUBLISHED"
                grants = ", ".join(r.grants_applied) if r.grants_applied else "none"
                click.echo(f"  {prefix}  {r.uc_name}  (grants: {grants})")

        # --- Write standalone rows to the tools registry ---
        registry_summary: dict[str, Any] | None = None
        registry_error: str | None = None
        if not no_registry and not dry_run:
            # Collect only the tool functions that were actually published to UC.
            published_names = {r.function_name for r in results if not r.skipped}
            tool_fns = [
                fn for fn in _iter_tool_fns(agent)
                if getattr(fn, "__name__", None) in published_names
            ]
            if tool_fns:
                try:
                    ws, _ = _connect_workspace(profile)
                    tools_table = _cli_registry_tables(ws, cfg, None, tools_table).tools
                    n = publish_standalone_tools_to_registry(
                        tool_fns=tool_fns,
                        tools_table=tools_table,
                        ws=ws,
                    )
                    registry_summary = {"table": tools_table, "count": n}
                    if not json_output:
                        click.echo(click.style(f"  ✓ Tools registry updated ({n} standalone tools → {tools_table})", fg="green"))
                        if not os.environ.get(STANDALONE_TOOLS_REGISTRY_ENV):
                            click.echo(click.style(f"  ⚠ {standalone_tools_registry_notice()}", fg="yellow"))
                except Exception as exc:
                    registry_error = str(exc)
                    if not json_output:
                        click.echo(click.style(f"  ✗ Tools registry write failed: {exc}", fg="yellow"), err=True)

        if json_output:
            click.echo(json.dumps({
                "ok": registry_error is None,
                "published": [
                    {"uc_name": r.uc_name, "skipped": r.skipped,
                     "grants_applied": r.grants_applied}
                    for r in results
                ],
                "registry": registry_summary,
                "registry_error": registry_error,
            }))
        if registry_error is not None:
            raise click.exceptions.Exit(1)


# ---------------------------------------------------------------------------
# create-supervisor  /  publish
# ---------------------------------------------------------------------------


def _do_create_supervisor(
    *, name: str, description: str, instructions: str | None, profile: str | None, save: bool,
) -> None:
    """Create a Mosaic Supervisor Agent. Shared by `supervisor create` and the
    deprecated `agents create-supervisor` alias."""
    from apx_agent import create_supervisor_agent

    cfg = _read_apx_agent_config()
    profile = profile or cfg.get("profile") or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if profile:
        os.environ["DATABRICKS_CONFIG_PROFILE"] = profile

    default_instructions = (
        f"You are {name}, an AI assistant that routes questions to the best available agent. "
        "Analyse the user's request and delegate to whichever sub-agent is most relevant. "
        "If no sub-agent fits, answer directly using your own knowledge."
    )
    instructions = instructions or default_instructions

    click.echo(f"\nCreating Supervisor Agent '{name}' …")
    try:
        result = create_supervisor_agent(
            display_name=name, description=description, instructions=instructions,
        )
    except ImportError as exc:
        raise click.ClickException(str(exc))
    except Exception as exc:
        raise click.ClickException(
            f"Failed to create supervisor: {exc}\n"
            "Make sure Agent Bricks is enabled in your workspace:\n"
            "  https://docs.databricks.com/aws/en/generative-ai/agent-bricks/multi-agent-supervisor"
        )

    supervisor_id = (
        getattr(result, "supervisor_agent_id", None)
        or getattr(result, "id", None)
        or (result.get("supervisor_agent_id") or result.get("id") if isinstance(result, dict) else None)
    )

    click.echo(click.style("\nSupervisor Agent created!", fg="green"))
    click.echo(f"  Name          : {name}")
    if supervisor_id:
        click.echo(f"  supervisor_id : {supervisor_id}")

    if save and supervisor_id:
        saved = _save_to_pyproject("supervisor_id", supervisor_id)
        if saved:
            click.echo("\nSaved to pyproject.toml. Any agent in this project can now run:")
            click.echo("  apx-agent agents advertise")
        else:
            click.echo("\nAdd this to your shared pyproject.toml so every agent can advertise with zero args:")
            click.echo("\n  [tool.apx.deploy]")
            click.echo(f'  supervisor_id = "{supervisor_id}"')


def _cli_registry_tables(
    ws: "WorkspaceClient", cfg: dict[str, Any], registry_table: str | None, tools_table: str | None,
) -> "RegistryTables":
    """Flag > [tool.apx.deploy] > workspace default catalog."""
    from ._registry import resolve_registry_tables

    try:
        return resolve_registry_tables(
            ws,
            registry_table=registry_table or cfg.get("registry_table"),
            tools_table=tools_table or cfg.get("tools_table"),
        )
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


def _registry_grants_enabled(cfg: dict[str, Any], *, skip: bool) -> bool:
    """``--registry-no-grants`` wins; otherwise ``[tool.apx.deploy] registry_grants`` (default true)."""
    if skip:
        return False
    if "registry_grants" not in cfg:
        return True
    value = cfg["registry_grants"]
    if not isinstance(value, bool):
        raise click.ClickException("registry_grants in [tool.apx.deploy] must be true or false")
    return value


def _record_in_registry(
    *, ws: "WorkspaceClient", tables: "RegistryTables", name: str, display_name: str,
    description: str, endpoint_url: str | None, sp_client_id: str | None, module: str | None,
    supervisor_agent_id: str | None, log: Callable[[str], None], grants: bool = True,
) -> int:
    """Provision the registry, upsert this agent's row, snapshot its tools.

    A GRANT failure is reported after the row and tools are written. It does
    not fail the caller: the app is recorded, access is not granted.
    """
    import apx_agent
    from . import _publish, _registry, _resources

    grant_failure: _registry.RegistryStepError | None = None
    try:
        _registry.provision_registry(ws, tables=tables, sp_client_id=sp_client_id, grants=grants)
    except _registry.RegistryStepError as exc:
        if exc.step != "grant registry access":
            raise
        grant_failure = exc
    try:
        agent_id = apx_agent.publish_to_registry(
            name=name, description=description, display_name=display_name,
            endpoint_url=endpoint_url, endpoint_type="apps",
            supervisor_agent_id=supervisor_agent_id, registry_table=tables.agents, ws=ws,
        )
    except PermissionError as e:  # _assert_registry_owner: row owned by someone else
        raise _registry.RegistryStepError(
            step="write the agent's row", table=tables.agents, cause=e,
            fix=("a row for this agent was published by another principal; redeploy as that "
                 "principal or remove the row with `apx-agent agents delete`"),
        ) from e
    except Exception as e:
        raise _registry.RegistryStepError(
            step="write the agent's row", table=tables.agents, cause=e,
            fix=f"check MODIFY on {tables.agents} for the deployer",
        ) from e
    log(f"  registry: {name} recorded in {tables.agents}")
    written = 0
    if module is not None:
        try:
            tool_fns = list(_resources._iter_tool_fns(_load_finalized_agent(module)))
            written = _publish.publish_tools_to_registry(
                agent_id=agent_id, agent_name=name, tool_fns=tool_fns, tools_table=tables.tools, ws=ws,
            )
        except Exception as e:
            raise _registry.RegistryStepError(
                step="write the agent's tools", table=tables.tools, cause=e,
                fix=f"check MODIFY on {tables.tools} for the deployer",
            ) from e
        log(f"  registry: {written} tool(s) recorded in {tables.tools}")
    if grant_failure is not None:
        log(f"warning: registry row written, access not granted:\n  {grant_failure}")
    elif not grants:
        log("  registry: grants skipped")
    return written


def _resolve_deploy_registry(profile: str | None, cfg: dict[str, Any]) -> "RegistryTables":
    """Resolve before deploy so the location can ride into the App env."""
    ws, _ = _connect_workspace(profile)
    return _cli_registry_tables(ws, cfg, None, None)


def _deploy_registry_step(
    *, profile: str | None, app_name: str, app_url: str | None, tables: "RegistryTables",
    module: str, log: Callable[[str], None], grants: bool = True,
) -> None:
    """Deploy contract: the live App must be recorded in the registry.

    ``grants=False`` writes the rows and does not look up the App service
    principal or run GRANT. A GRANT failure after the rows are written is a
    warning from ``_record_in_registry``, not a deploy error.
    """
    cfg = _read_apx_agent_config()
    try:
        ws, _ = _connect_workspace(profile)
        sp_client_id: str | None = None
        if grants:
            sp_client_id = ws.apps.get(app_name).service_principal_client_id
            if not sp_client_id:
                raise RuntimeError(
                    f"the Apps API reports no service principal for {app_name!r}, so it can't be "
                    "granted access to the agent registry"
                )
        _record_in_registry(
            ws=ws, tables=tables, name=app_name, display_name=cfg.get("name") or app_name,
            description=cfg.get("description") or app_name, endpoint_url=app_url,
            sp_client_id=sp_client_id, module=module,
            supervisor_agent_id=cfg.get("supervisor_id"), log=log, grants=grants,
        )
    except Exception as exc:
        raise click.ClickException(
            f"the app is STILL LIVE but is not recorded in the agent registry:\n  app: {app_name}\n  {exc}\n"
            "Re-run the deploy after the fix, or pass --no-registry to skip."
        ) from exc


def _do_advertise(
    *, endpoint: str | None, display_name: str | None, description: str | None,
    endpoint_url: str | None, endpoint_type: str, registry_table: str | None,
    tools_table: str | None, no_registry: bool, no_tools: bool, module: str | None,
    profile: str | None,
) -> _AdvertiseResult:
    """Write the agent → discovery registry + its tools → tools registry.

    Shared by `agents advertise` and the deprecated `agents publish` alias.
    Returns ``(ws, endpoint, description)`` so a caller (publish) can chain the
    supervisor step without re-resolving.
    """
    from apx_agent import publish_to_registry
    from apx_agent._publish import publish_tools_to_registry

    cfg = _with_agent_settings(_read_apx_agent_config())
    profile = profile or cfg.get("profile") or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if profile:
        os.environ["DATABRICKS_CONFIG_PROFILE"] = profile

    endpoint = endpoint or cfg.get("name")
    display_name = display_name or cfg.get("name")
    description = description or cfg.get("description")
    if not endpoint:
        endpoint = click.prompt("Serving endpoint / app name")
    if not description:
        description = click.prompt("What does this agent do?")
    assert endpoint is not None and description is not None

    ws, ws_cfg = _connect_workspace(profile)
    tables = _cli_registry_tables(ws, cfg, registry_table, tools_table)
    registry_table, tools_table = tables.agents, tables.tools
    ws_host = (ws_cfg.host or "").rstrip("/")
    if not endpoint_url and ws_host:
        endpoint_url = (
            f"{ws_host}/apps/{endpoint}" if endpoint_type == "apps"
            else f"{ws_host}/serving-endpoints/{endpoint}"
        )

    import re as _re
    _host_short = (ws_host.replace("https://", "").split(".")[0]) if ws_host else ""
    _agent_id = _re.sub(r"[^a-zA-Z0-9_]+", "_", f"{endpoint}_{_host_short}").strip("_").lower() or "agent"

    click.echo(f"\nAdvertising '{display_name or endpoint}':")
    click.echo(f"  Endpoint       : {endpoint}")
    click.echo(f"  URL            : {endpoint_url or '(unknown)'}")
    click.echo(f"  Description    : {description}")
    click.echo(f"  Registry table : {registry_table}")
    click.echo(f"  Tools table    : {tools_table}")
    click.echo()

    if not no_registry:
        try:
            from databricks.sdk.errors import NotFound

            from . import _registry

            try:
                sp_client_id = (
                    ws.apps.get(endpoint).service_principal_client_id
                    if endpoint_type == "apps" else None
                )
            except NotFound:
                sp_client_id = None
            try:
                _registry.provision_registry(ws, tables=tables, sp_client_id=sp_client_id)
            except Exception as exc:  # grants are best-effort here; the row still matters
                click.echo(click.style(f"  ✗ Registry provisioning incomplete: {exc}", fg="yellow"), err=True)
            publish_to_registry(
                name=endpoint, description=description,
                display_name=display_name or endpoint, endpoint_url=endpoint_url,
                endpoint_type=endpoint_type, supervisor_agent_id=cfg.get("supervisor_id"),
                registry_table=registry_table, ws=ws,
            )
            click.echo(click.style(f"  ✓ Registry table updated ({registry_table})", fg="green"))
        except Exception as exc:
            click.echo(click.style(f"  ✗ Registry write failed: {exc}", fg="yellow"), err=True)
            click.echo("    To query the registry: SELECT * FROM " + registry_table, err=True)

    if not no_tools:
        _module = module or _detect_module_spec()
        if _module:
            try:
                from apx_agent._resources import _iter_tool_fns
                _agent = _load_finalized_agent(_module)
                _tool_fns = list(_iter_tool_fns(_agent))
                n = publish_tools_to_registry(
                    agent_id=_agent_id, agent_name=display_name or endpoint,
                    tool_fns=_tool_fns, tools_table=tools_table, ws=ws,
                )
                click.echo(click.style(f"  ✓ Tools table updated ({n} tools → {tools_table})", fg="green"))
            except Exception as exc:
                click.echo(click.style(f"  ✗ Tools registry write failed: {exc}", fg="yellow"), err=True)
        else:
            click.echo(click.style(
                "  ~ Tools registry skipped (no --module and no agent:agent default found)",
                fg="yellow",
            ))
    return _AdvertiseResult(ws, endpoint, description)


def _do_supervisor_add(
    *, ws: Any, supervisor_id: str, endpoint: str | None, description: str | None,
    display_name: str | None, tool_id: str | None, app: str | None = None,
) -> None:
    """Register a deployed agent (serving endpoint or app) as a Supervisor sub-agent.

    Shared by `supervisor add` and the deprecated `agents publish` alias.
    Exactly one of ``endpoint`` (Model Serving) or ``app`` (Databricks App)
    must be set — ``publish_to_supervisor`` enforces this.
    """
    from apx_agent import publish_to_supervisor

    target = app or endpoint
    try:
        result = publish_to_supervisor(
            supervisor_agent_id=supervisor_id, serving_endpoint=endpoint,
            app_name=app,
            description=description or "", display_name=display_name or target,
            tool_id=tool_id, ws=ws,
        )
        click.echo(click.style(f"  ✓ Registered with Supervisor Agent ({supervisor_id})", fg="green"))
        returned_tool_id = (
            getattr(result, "tool_id", None)
            or (result.get("tool_id") if isinstance(result, dict) else None)
        )
        if returned_tool_id:
            click.echo(f"    tool_id: {returned_tool_id}  (pin in pyproject.toml for idempotent re-add)")
    except ImportError as exc:
        click.echo(click.style(f"  ✗ Supervisor registration skipped: {exc}", fg="yellow"), err=True)
    except Exception as exc:
        click.echo(click.style(f"  ✗ Supervisor registration failed: {exc}", fg="yellow"), err=True)


@agents.command("advertise")
@click.option("--endpoint", default=None, help="Serving endpoint / app name. Defaults to name in [tool.apx.deploy].")
@click.option("--description", default=None, help="Routing description. Defaults to the agent's description.")
@click.option("--display-name", default=None, help="Human-readable name. Defaults to name in [tool.apx.deploy].")
@click.option("--endpoint-url", default=None, help="Full URL of the deployed agent (stored in registry table).")
@click.option("--endpoint-type", default="apps", type=click.Choice(["apps", "model-serving"]),
              help="Deployment type stored in registry. Default: apps.")
@click.option("--registry-table", default=None,
              help="UC Delta agent registry table. Defaults to registry_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_registry.")
@click.option("--tools-table", default=None,
              help="UC Delta tools table. Defaults to tools_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_tools.")
@click.option("--no-registry", is_flag=True, help="Skip the agent registry write.")
@click.option("--no-tools", is_flag=True, help="Skip the tools registry write.")
@click.option("--module", default=None, help="Agent module spec (e.g. agent:agent). Used to enumerate tools.")
@click.option("--profile", default=None, help="Databricks CLI profile.")
def advertise(
    endpoint: str | None, description: str | None, display_name: str | None,
    endpoint_url: str | None, endpoint_type: str, registry_table: str | None,
    tools_table: str | None, no_registry: bool, no_tools: bool, module: str | None,
    profile: str | None,
) -> None:
    """Advertise this agent to the org's discovery registry (SQL-queryable).

    Writes the agent to the Delta agent registry and catalogs its tools in the
    tools table so other agents/people can find them. This is discovery only —
    to wire the agent into a Mosaic Supervisor for routing, use
    ``apx-agent supervisor add``.

    \b
      apx-agent agents deploy       # deploy to your workspace
      apx-agent agents advertise    # make it discoverable
    """
    _do_advertise(
        endpoint=endpoint, display_name=display_name, description=description,
        endpoint_url=endpoint_url, endpoint_type=endpoint_type,
        registry_table=registry_table, tools_table=tools_table,
        no_registry=no_registry, no_tools=no_tools, module=module, profile=profile,
    )


@main.group(cls=_ApxGroup)
def supervisor() -> None:
    """Mosaic AI Supervisor Agent — create one, and add deployed agents to it."""


@supervisor.command("create")
@click.option("--name", required=True, help="Display name for the supervisor (e.g. 'Acme AI Assistant').")
@click.option("--description", default="", help="Short description shown in the Databricks UI.")
@click.option("--instructions", default=None,
              help="System prompt controlling how the supervisor routes queries. "
                   "Defaults to a sensible 'route to the best sub-agent' prompt.")
@click.option("--profile", default=None, help="Databricks CLI profile.")
@click.option("--save/--no-save", default=True,
              help="Write supervisor_id to pyproject.toml after creation (default: yes).")
def supervisor_create(
    name: str, description: str, instructions: str | None, profile: str | None, save: bool,
) -> None:
    """Create a Mosaic AI Supervisor Agent for your org's A2A registry.

    Run once per workspace. The supervisor routes user queries across all agents
    added with ``apx-agent supervisor add``. Requires Agent Bricks (Beta).

    \b
      apx-agent supervisor create --name "Acme AI Assistant"
    """
    _do_create_supervisor(
        name=name, description=description, instructions=instructions,
        profile=profile, save=save,
    )


@supervisor.command("add")
@click.option("--endpoint", default=None,
              help="Model Serving endpoint name. Defaults to name in [tool.apx.deploy]. "
                   "Mutually exclusive with --app.")
@click.option("--app", default=None,
              help="Databricks App name hosting the agent (apps-deployed apx agents). "
                   "Also accepts a UC model name (catalog.schema.model) — resolved via "
                   "its apx.apps.app_name tag. Mutually exclusive with --endpoint. "
                   "Requires databricks-sdk >= 0.120.")
@click.option("--supervisor", "supervisor_id", default=None,
              help="Supervisor Agent ID. Reads supervisor_id in [tool.apx.deploy] if set.")
@click.option("--description", default=None, help="Routing description. Defaults to the agent's description.")
@click.option("--display-name", default=None, help="Human-readable name. Defaults to name in [tool.apx.deploy].")
@click.option("--tool-id", default=None, help="Stable tool_id for idempotent re-add.")
@click.option("--profile", default=None, help="Databricks CLI profile.")
def supervisor_add(
    endpoint: str | None, app: str | None, supervisor_id: str | None,
    description: str | None, display_name: str | None, tool_id: str | None,
    profile: str | None,
) -> None:
    """Register a deployed agent as a sub-agent on a Mosaic Supervisor.

    The supervisor then routes relevant user queries to this agent. Deploy and
    (optionally) ``advertise`` the agent first. Serving-endpoint agents register
    with --endpoint; apps-deployed agents with --app.

    \b
      apx-agent supervisor add --supervisor <id> --endpoint my-agent
      apx-agent supervisor add --supervisor <id> --app my-agent-app
    """
    if endpoint and app:
        raise click.UsageError("--endpoint and --app are mutually exclusive — pass one.")
    cfg = _with_agent_settings(_read_apx_agent_config())
    profile = profile or cfg.get("profile") or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if profile:
        os.environ["DATABRICKS_CONFIG_PROFILE"] = profile
    if not app:
        endpoint = endpoint or cfg.get("name")
    display_name = display_name or cfg.get("name")
    description = description or cfg.get("description")
    supervisor_id = supervisor_id or cfg.get("supervisor_id")
    if not supervisor_id:
        raise click.UsageError(
            "--supervisor is required (or set supervisor_id in [tool.apx.deploy]). "
            "Create one with `apx-agent supervisor create`."
        )
    if not endpoint and not app:
        endpoint = click.prompt("Serving endpoint name")
    ws, _ = _connect_workspace(profile)
    if app and "." in app:
        # A UC model name — resolve the App it deployed to via the same tag
        # `agents delete`/`status` use (apx.apps.app_name).
        uc_name = app
        try:
            model = ws.registered_models.get(uc_name)
        except Exception as exc:
            raise click.ClickException(
                f"Could not read UC model {uc_name!r} to resolve its app name: {exc}"
            ) from exc
        from ._apps_registry import tag_value
        uc_tags = {t.key: t.value for t in (getattr(model, "tags", None) or [])}
        app = tag_value(uc_tags, "apx.apps.app_name")
        if not app:
            raise click.ClickException(
                f"UC model {uc_name!r} has no apx.apps.app_name tag — pass the "
                "Databricks App name directly with --app."
            )
    click.echo(f"\nAdding '{display_name or app or endpoint}' to Supervisor {supervisor_id}:")
    _do_supervisor_add(
        ws=ws, supervisor_id=supervisor_id, endpoint=endpoint, app=app,
        description=description, display_name=display_name, tool_id=tool_id,
    )


# ---------------------------------------------------------------------------
# handoff — plan / generate / compare a supervisor built from Genie spaces
# ---------------------------------------------------------------------------


@main.group(cls=_ApxGroup)
def handoff() -> None:
    """Hand orchestration to a Databricks supervisor built from Genie spaces."""


def _handoff_plan_from_project(
    ws: Any, *, name: str | None, description: str | None, instructions: str | None,
) -> "tuple[_handoff.HandoffPlan, Any]":
    """(plan, project config): the plan plus the project's loaded config.

    The config carries the project's declared name/description, which
    ``--keep-agent`` needs; it is whatever ``load_project_plan`` resolved.
    """
    from . import _genie_access, _handoff

    cwd = Path.cwd()
    if not (cwd / "pyproject.toml").exists():
        raise click.ClickException("not in an apx project (no pyproject.toml)")
    try:
        loaded = _genie_access.load_project_plan(cwd, ws)
    except Exception as exc:
        raise click.ClickException(f"Could not inspect the agent's Genie resources: {exc}") from exc
    cfg = loaded.cfg
    effective_name = name
    if effective_name is None and cfg is not None and getattr(cfg, "name", None):
        effective_name = f"{cfg.name} supervisor"
    built = _handoff.build_handoff_plan(
        cwd, ws=ws, agent=loaded.agent,
        user_specs=loaded.plan.user_resources, service_specs=loaded.plan.service_resources,
        name=effective_name, description=description, instructions=instructions,
    )
    return built, cfg


def _echo_handoff_plan(plan: "_handoff.HandoffPlan") -> None:
    """Print the supervisor and tools generate would create, plus findings."""
    click.echo("\nSupervisor (dry run — nothing is created)")
    click.echo(f"  name        : {plan.supervisor_name}")
    click.echo(f"  description : {plan.supervisor_description}")
    click.echo("  instructions:")
    for line in plan.supervisor_instructions.splitlines():
        click.echo(f"    {line}")
    if plan.tools:
        click.echo("\ngenie_space tools generate would create:")
        for tool in plan.tools:
            proposed = "  (PROPOSED — the space has no description)" if tool.proposed else ""
            title = tool.title if tool.title is not None else "(title unreadable)"
            click.echo(f"  {tool.tool_id}")
            click.echo(f"    space      : {tool.space_id}  {title}")
            click.echo(f"    description: {tool.description}{proposed}")
            click.echo(f"    origin     : {tool.origin}")
    else:
        click.echo("\nNo Genie spaces resolve to genie_space tools.")
    for summary in plan.spaces:
        if summary.error is not None:
            click.echo(f"  ! {summary.binding.space_id} ({summary.binding.origin}): unreadable — {summary.error}")
    for origin in plan.genie_one:
        click.echo(f"  Genie One ({origin}): workspace-wide — not hand-off-able as a space tool")
    for item in plan.unresolved:
        click.echo(f"  Unresolved: {item}")
    if plan.findings:
        who = plan.principal if plan.principal is not None else "the invoking user (unresolved)"
        click.echo(f"\nAccess findings for {who}:")
        glyphs = {"ok": "✓", "warn": "!", "fail": "✗", "unknown": "?"}
        for finding in plan.findings:
            click.echo(f"  {glyphs.get(finding.status, '?')} {finding.space_id}: {finding.detail}")


@handoff.command("plan")
@click.option("--name", default=None, help="Supervisor display name. Defaults to '<agent> supervisor'.")
@click.option("--description", default=None, help="Supervisor description.")
@click.option("--instructions", default=None,
              help="Routing instructions. Defaults to instructions built from the spaces and their descriptions.")
@click.option("--profile", default=None, help="Databricks config profile.")
def handoff_plan_cmd(name: str | None, description: str | None, instructions: str | None,
                     profile: str | None) -> None:
    """Show the supervisor the declared Genie spaces would make. Creates nothing.

    Lists every statically declared Genie space (agent.toml, factories,
    DataAgent, YAML) with its title and description, flags spaces with an
    empty description (a proposed description is shown, marked as proposed),
    lists unresolved space IDs and Genie One bindings, and prints the
    invoking user's access findings for each space.
    """
    ws = _require_sdk(profile)
    plan, _project_cfg = _handoff_plan_from_project(
        ws, name=name, description=description, instructions=instructions,
    )
    _echo_handoff_plan(plan)


@handoff.command("generate")
@click.option("--create", is_flag=True,
              help="Actually create the supervisor and its tools. Without it, this is a dry run like plan.")
@click.option("--keep-agent", is_flag=True,
              help="Also add the current agent as one more sub-agent (through publish_to_supervisor), "
                   "so non-Genie capabilities stay reachable.")
@click.option("--name", default=None, help="Supervisor display name. Defaults to '<agent> supervisor'.")
@click.option("--description", default=None, help="Supervisor description.")
@click.option("--instructions", default=None,
              help="Routing instructions. Defaults to instructions built from the spaces and their descriptions.")
@click.option("--profile", default=None, help="Databricks config profile.")
def handoff_generate_cmd(create: bool, keep_agent: bool, name: str | None,
                         description: str | None, instructions: str | None, profile: str | None) -> None:
    """Create the supervisor and one genie_space tool per declared space.

    Without --create this prints the same dry run as `handoff plan`. With
    --create it creates the supervisor (or reuses supervisor_id from
    [tool.apx.deploy]) and syncs the tools: missing tools are created,
    changed descriptions are updated, nothing is deleted, so re-runs are
    idempotent. Writes nothing to agent.toml.
    """
    from . import _handoff

    ws = _require_sdk(profile)
    plan, project_cfg = _handoff_plan_from_project(
        ws, name=name, description=description, instructions=instructions,
    )
    if not create:
        _echo_handoff_plan(plan)
        click.echo("\nDry run: pass --create to create the supervisor and its tools.")
        return
    cfg = _read_apx_agent_config()
    existing_id = cfg.get("supervisor_id")
    try:
        result = _handoff.generate_handoff(plan, ws=ws, supervisor_id=existing_id)
    except ImportError as exc:
        raise click.ClickException(str(exc)) from exc
    except _handoff.HandoffError as exc:
        raise click.ClickException(str(exc)) from exc
    if result.supervisor_created:
        click.echo(click.style(f"\nSupervisor created: {result.supervisor_id}", fg="green"))
        saved = _save_to_pyproject("supervisor_id", result.supervisor_id)
        if saved:
            click.echo("Saved to pyproject.toml ([tool.apx.deploy] supervisor_id).")
        else:
            click.echo("Add it to pyproject.toml so re-runs reuse it:")
            click.echo("\n  [tool.apx.deploy]")
            click.echo(f'  supervisor_id = "{result.supervisor_id}"')
    else:
        click.echo(f"\nReusing supervisor {result.supervisor_id} from [tool.apx.deploy].")
    glyphs = {"created": "+", "updated": "~", "unchanged": "=", "conflict": "!"}
    for outcome in result.outcomes:
        click.echo(f"  {glyphs[outcome.action]} {outcome.action}: {outcome.tool.tool_id} "
                   f"(space {outcome.tool.space_id})")
        if outcome.detail is not None:
            click.echo(f"    {outcome.detail}")
    if keep_agent:
        agent_name = getattr(project_cfg, "name", None) if project_cfg is not None else None
        if not agent_name:
            raise click.ClickException(
                "--keep-agent needs the project to declare a deploy name "
                "(name in [tool.apx.deploy] or on the agent)."
            )
        from ._publish import _slug

        click.echo(f"\nKeeping the current agent reachable: adding '{agent_name}' as a sub-agent.")
        _do_supervisor_add(
            ws=ws, supervisor_id=result.supervisor_id, endpoint=None, app=agent_name,
            description=getattr(project_cfg, "description", None),
            display_name=agent_name, tool_id=_slug(agent_name),
        )


def _compare_tally_cell(tally: "_handoff_compare.ScorerTally | None") -> str:
    if tally is None or (tally.assessed == 0 and tally.informational == 0):
        note = f" ({tally.not_assessed} not assessed)" if tally is not None and tally.not_assessed else ""
        return f"not assessed{note}"
    cell = f"{tally.passed}/{tally.assessed} passed"
    extras = []
    if tally.not_assessed:
        extras.append(f"{tally.not_assessed} not assessed")
    if tally.informational:
        extras.append(f"{tally.informational} informational")
    if extras:
        cell += f" ({'; '.join(extras)})"
    return cell


def _compare_outcomes_cell(counts: dict[str, int]) -> str:
    known = "/".join(str(counts.get(key, 0)) for key in ("answered", "clarification", "error"))
    unknown = counts.get("unknown", 0)
    suffix = f" (+{unknown} unknown)" if unknown else ""
    return f"{known}{suffix}"


def _compare_evidence_cell(sql: str | None, columns: tuple[str, ...], row_count: int | None,
                           outcome: str | None) -> str:
    sql_text = sql if sql is not None else "(no SQL recorded)"
    if columns:
        shape = f"[{', '.join(columns)}] × {row_count if row_count is not None else '?'}"
    else:
        shape = "(no result shape)"
    outcome_text = outcome if outcome is not None else "unknown"
    return f"sql={sql_text} shape={shape} outcome={outcome_text}"


def _echo_compare_report(report: "_handoff_compare.CompareReport") -> None:
    """The table report, modelled on `eval sweep`."""
    scorer_names = [summary.name for summary in report.scorers]
    click.echo(f"Dataset: {report.dataset} ({report.case_count} records)\n")
    click.echo(" | ".join(["Target", "Identity", *scorer_names, "p50 ms", "p95 ms", "Outcomes"]))
    for summary in (report.current, report.supervisor):
        cells = [summary.role, summary.identity]
        cells.extend(_compare_tally_cell(summary.scorers.get(name)) for name in scorer_names)
        cells.append(str(summary.latency_p50_ms) if summary.latency_p50_ms is not None else "n/a")
        cells.append(str(summary.latency_p95_ms) if summary.latency_p95_ms is not None else "n/a")
        cells.append(_compare_outcomes_cell(summary.outcome_counts))
        click.echo(" | ".join(cells))
    click.echo("\nSummary")
    for summary in report.scorers:
        click.echo(f"  {summary.name}: {summary.verdict}")
    if report.regressions:
        click.echo(f"\nRegressions (current passed, supervisor failed): {len(report.regressions)}")
        for regression in report.regressions:
            click.echo(f"  - {regression.question}")
            click.echo(f"      scorers   : {', '.join(regression.scorers)}")
            click.echo(f"      current   : {_compare_evidence_cell(regression.current_sql, regression.current_columns, regression.current_row_count, regression.current_outcome)}")
            click.echo(f"      supervisor: {_compare_evidence_cell(regression.supervisor_sql, regression.supervisor_columns, regression.supervisor_row_count, regression.supervisor_outcome)}")
    else:
        click.echo("\nRegressions (current passed, supervisor failed): none")
    if report.small_sample:
        from ._handoff_compare import MIN_CONCLUSIVE_SAMPLE

        click.echo(
            f"\nSmall sample — fewer than {MIN_CONCLUSIVE_SAMPLE} assessed rows for one or more "
            "scorers; treat the rates as directional, not a conclusion."
        )


@handoff.command("compare")
@click.argument("dataset")
@click.option("--supervisor", "supervisor_id", default=None,
              help="Supervisor Agent ID. Reads supervisor_id in [tool.apx.deploy] if set.")
@click.option("--current-url", default=None,
              help="Base URL of the deployed current agent (its /invocations endpoint). "
                   "Mutually exclusive with --current-callable.")
@click.option("--current-callable", default=None,
              help="pkg.module:fn — a Python callable taking the question and returning text or a "
                   "mapping. Any framework, no adapter. Mutually exclusive with --current-url.")
@click.option("--token", default=None,
              help="Databricks bearer token for --current-url. Falls back to $DATABRICKS_TOKEN then "
                   "`databricks auth token --profile $DATABRICKS_CONFIG_PROFILE`.")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace client and "
                                              "the token-resolution fallback.")
@click.option("--experiment", default=None,
              help="Log both runs to this MLflow experiment, tagged apx.handoff.role=current|supervisor "
                   "with the dataset version recorded. Falls back to experiment in [tool.apx].")
@click.option("--judge-model", default=None,
              help="LLM judge override for the default scorers (e.g. 'databricks').")
@click.option("--genie-scorers/--no-genie-scorers", default=True,
              help="Include the Genie scorer bundle (default on).")
@click.option("--default-scorers/--no-default-scorers", default=True,
              help="Include the default judge scorers (default on).")
@click.option("--max-turns", type=int, default=None, help="Score at most this many dataset records.")
@click.option("--parity", is_flag=True,
              help="Migration parity (#1520): compare the source supervisor with the migrated app "
                   "or dev server (--current-url/--current-callable) on the dataset's "
                   "deterministic expectations (route, turns, forbidden, expected_tools) — "
                   "per-route pass rate and latency, regressed/fixed/both-fail counts and a "
                   "per-case diff. Scorer bundles and --experiment are not used.")
@click.option("--format", "fmt", type=click.Choice(["table", "json"]), default="table", show_default=True)
def handoff_compare_cmd(dataset: str, supervisor_id: str | None, current_url: str | None,
                        current_callable: str | None, token: str | None, profile: str | None,
                        experiment: str | None, judge_model: str | None,
                        genie_scorers: bool, default_scorers: bool, max_turns: int | None,
                        parity: bool, fmt: str) -> None:
    """Score DATASET against the current agent and a supervisor, side by side.

    DATASET is a local eval file or a catalog.schema.table Unity Catalog eval
    dataset (for example Genie turns harvested with
    `eval dataset add --from-traces --genie`). Both targets answer the same
    records with independent conversations; the report shows per-scorer pass
    rates, latency, outcome classes, not-assessed counts, and regressions.
    Evidence a target does not carry is reported as not assessed, never as a
    pass or a fail.
    """
    from dataclasses import asdict

    from . import _handoff_compare
    from ._eval import _default_scorers

    if (current_url is None) == (current_callable is None):
        raise click.UsageError("Pass exactly one of --current-url or --current-callable.")
    cfg = _read_apx_agent_config()
    supervisor_id = supervisor_id or cfg.get("supervisor_id")
    if not supervisor_id:
        raise click.UsageError(
            "--supervisor is required (or set supervisor_id in [tool.apx.deploy]). "
            "Create one with `apx-agent handoff generate --create`."
        )

    data, managed = _load_eval_dataset(dataset)
    if max_turns is not None:
        data = data[:max_turns] if isinstance(data, list) else data.to_df().head(max_turns)
    case_count = len(data) if isinstance(data, list) else 0

    ws = _require_sdk(profile)
    if parity:
        from .migrate.parity import echo_parity_report, run_parity_compare

        try:
            report = run_parity_compare(
                ws, data, supervisor_id=supervisor_id, dataset=dataset,
                current_url=current_url, current_callable=current_callable,
                token=token, profile=profile,
            )
        except _handoff_compare.HandoffCompareError as exc:
            raise click.ClickException(str(exc)) from exc
        except RuntimeError as exc:  # token resolution failure
            raise click.ClickException(str(exc)) from exc
        if fmt == "json":
            click.echo(json.dumps(asdict(report), indent=2, allow_nan=False))
        else:
            echo_parity_report(report)
        return
    try:
        invocation = _handoff_compare.resolve_supervisor_invocation(ws, supervisor_id)
        if current_url is not None:
            current_predict = _handoff_compare.url_predict_fn(current_url, token=token, profile=profile)
            current_identity = (
                "the token resolved for --current-url "
                "(--token / $DATABRICKS_TOKEN / databricks auth token)"
            )
            current_label = current_url
        else:
            assert current_callable is not None
            current_predict = _handoff_compare.callable_predict_fn(current_callable)
            current_identity = "the local process"
            current_label = current_callable
    except _handoff_compare.HandoffCompareError as exc:
        raise click.ClickException(str(exc)) from exc
    except RuntimeError as exc:  # token resolution failure
        raise click.ClickException(str(exc)) from exc

    scorers: list[Any] = []
    if genie_scorers:
        from ._genie_scorers import genie_scorers as _genie_bundle

        scorers.extend(_genie_bundle(workspace_client=ws))
    if default_scorers:
        scorers.extend(_default_scorers(judge_model))
    if not scorers:
        raise click.UsageError("--no-genie-scorers and --no-default-scorers leave nothing to score with.")

    effective_experiment = experiment or cfg.get("experiment")
    current = _handoff_compare.CompareTarget(
        role="current", label=current_label, identity=current_identity, predict=current_predict,
    )
    supervisor = _handoff_compare.CompareTarget(
        role="supervisor",
        label=invocation.display_name or supervisor_id,
        identity=_handoff_compare.calling_user_identity(ws),
        predict=_handoff_compare.supervisor_predict_fn(ws, invocation.endpoint_name),
    )
    dataset_uri = dataset if managed is None else managed.dataset_id
    try:
        report = _handoff_compare.run_handoff_compare(
            data=data, dataset=dataset, dataset_uri=dataset_uri, case_count=case_count,
            current=current, supervisor=supervisor, scorers=scorers,
            experiment=effective_experiment,
        )
    except _handoff_compare.HandoffCompareError as exc:
        raise click.ClickException(str(exc)) from exc
    if fmt == "json":
        click.echo(json.dumps(asdict(report), indent=2, allow_nan=False))
    else:
        _echo_compare_report(report)


@agents.command("create-supervisor")
@click.option("--name", required=True, help="Display name for the supervisor (e.g. 'Acme AI Assistant').")
@click.option("--description", default="", help="Short description shown in the Databricks UI.")
@click.option(
    "--instructions", default=None,
    help="System prompt controlling how the supervisor routes queries. "
         "Defaults to a sensible 'route to the best sub-agent' prompt.",
)
@click.option("--profile", default=None, help="Databricks CLI profile.")
@click.option("--save/--no-save", default=True,
              help="Write supervisor_id to pyproject.toml after creation (default: yes).")
def create_supervisor(
    name: str,
    description: str,
    instructions: str | None,
    profile: str | None,
    save: bool,
) -> None:
    """Create a Mosaic AI Supervisor Agent for your org's A2A registry.

    Run this once per workspace. The supervisor routes user queries across all
    agents published with ``apx-agent agents publish``. After creation, pin the
    printed supervisor_id in your org's shared pyproject.toml so every agent
    can publish with a single zero-argument command.

    DEPRECATED — use ``apx-agent supervisor create``. This alias still works.
    """
    click.echo(
        "# `agents create-supervisor` is deprecated; use `apx-agent supervisor create`.",
        err=True,
    )
    _do_create_supervisor(
        name=name, description=description, instructions=instructions,
        profile=profile, save=save,
    )


@agents.command("publish")
@click.option("--endpoint", default=None, help="Serving endpoint / app name. Defaults to name in [tool.apx.deploy].")
@click.option("--supervisor", "supervisor_id", default=None,
              help="Supervisor Agent ID. Reads supervisor_id in [tool.apx.deploy] if set; skipped when absent.")
@click.option("--description", default=None,
              help="Routing description. Defaults to the agent's description.")
@click.option("--display-name", default=None, help="Human-readable name. Defaults to name in [tool.apx.deploy].")
@click.option("--tool-id", default=None, help="Stable tool_id for idempotent Supervisor re-publish.")
@click.option("--endpoint-url", default=None, help="Full URL of the deployed agent (stored in registry table).")
@click.option("--endpoint-type", default="apps", type=click.Choice(["apps", "model-serving"]),
              help="Deployment type stored in registry. Default: apps.")
@click.option("--registry-table", default=None,
              help="UC Delta registry table. Defaults to registry_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_registry.")
@click.option("--tools-table", default=None,
              help="UC Delta tools table. Defaults to tools_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_tools.")
@click.option("--no-registry", is_flag=True, help="Skip the Delta registry write.")
@click.option("--no-tools", is_flag=True, help="Skip the tools registry write.")
@click.option("--module", default=None, help="Agent module spec (e.g. agent:agent). Used to enumerate tools for the tools registry.")
@click.option("--profile", default=None, help="Databricks CLI profile.")
def publish(
    endpoint: str | None,
    supervisor_id: str | None,
    description: str | None,
    display_name: str | None,
    tool_id: str | None,
    endpoint_url: str | None,
    endpoint_type: str,
    registry_table: str | None,
    tools_table: str | None,
    no_registry: bool,
    no_tools: bool,
    module: str | None,
    profile: str | None,
) -> None:
    """Advertise this agent + (when a supervisor is configured) wire it in.

    DEPRECATED — this kitchen-sink command is split by intent:
      * ``apx-agent agents advertise``  — discovery registry (agent + tools)
      * ``apx-agent supervisor add``    — wire into a Mosaic Supervisor

    This alias still works: it runs ``advertise`` and, when ``supervisor_id`` is
    configured, ``supervisor add`` — preserving the one-shot behavior.
    """
    click.echo(
        "# `agents publish` is deprecated; use `apx-agent agents advertise` "
        "(discovery) and `apx-agent supervisor add` (routing). Running both now.",
        err=True,
    )
    cfg = _read_apx_agent_config()
    supervisor_id = supervisor_id or cfg.get("supervisor_id")

    ws, resolved_endpoint, resolved_description = _do_advertise(
        endpoint=endpoint, display_name=display_name, description=description,
        endpoint_url=endpoint_url, endpoint_type=endpoint_type,
        registry_table=registry_table, tools_table=tools_table,
        no_registry=no_registry, no_tools=no_tools, module=module, profile=profile,
    )
    if supervisor_id:
        # Apps-deployed agents register as an "app" supervisor tool; a
        # serving-endpoint tool pointing at an app name would be broken.
        is_apps = endpoint_type == "apps"
        _do_supervisor_add(
            ws=ws, supervisor_id=supervisor_id,
            endpoint=None if is_apps else resolved_endpoint,
            app=resolved_endpoint if is_apps else None,
            description=resolved_description, display_name=display_name,
            tool_id=tool_id,
        )
    else:
        click.echo("  Supervisor A2A : (not configured — skipping; "
                   "run `apx-agent supervisor create` to enable A2A routing)")
    click.echo()


# ---------------------------------------------------------------------------
# mcp-config
# ---------------------------------------------------------------------------


@uc.command("mcp-config")
@click.option("--module", default="agent:agent", help='Agent module spec.')
@click.option("--host", "workspace_host", required=True, help="Databricks workspace host.")
@click.option("--name", default="databricks", help="Prefix for the mcpServers entries.")
@click.option(
    "--include-unsupported", is_flag=True,
    help="Include resources that don't map to a Managed MCP endpoint (serving endpoints, warehouses).",
)
def mcp_config(
    module: str,
    workspace_host: str,
    name: str,
    include_unsupported: bool,
) -> None:
    """Emit the Managed MCP client config snippet for the agent's resources."""
    from apx_agent import managed_mcp_client_config, managed_mcp_urls

    agent = _load_finalized_agent(module)
    endpoints = managed_mcp_urls(agent, workspace_host=workspace_host)
    config = managed_mcp_client_config(
        endpoints, name=name, include_unsupported=include_unsupported,
    )
    click.echo(json.dumps(config, indent=2))


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------




@agents.command()
@click.option("--app", "app_name", default=None,
              help="Databricks Apps name. Defaults to the current native project's App.")
@click.option("--profile", default=None,
              help="Databricks CLI profile.")
def logs(app_name: str | None, profile: str | None) -> None:
    """Fetch logs from an agent deployed as a Databricks App.

    \b
      apx-agent agents logs --profile P             Logs for the current native project
      apx-agent agents logs --app NAME [--profile P]  Logs for a named App
    """
    if not app_name:
        from ._inspection import _load_agent_config

        config = _load_agent_config(pyproject_path=Path.cwd() / "pyproject.toml")
        if config is not None and config.target == "durable_agent_server":
            app_name = _resolve_project_app_name(Path.cwd(), bundle_target="dev", profile=profile)
        else:
            raise click.UsageError("Pass --app NAME.")

    # Apps logs aren't on the Python SDK; shell out to the databricks CLI.
    import subprocess
    cmd = ["databricks", "apps", "logs", app_name]
    if profile:
        cmd.extend(["--profile", profile])
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise click.ClickException(
            "The 'databricks' CLI is required for --app logs. "
            "Install: https://docs.databricks.com/dev-tools/cli/install"
        ) from e
    if result.returncode != 0:
        raise click.ClickException(
            f"databricks apps logs failed (exit {result.returncode}):\n{result.stderr.strip()}"
        )
    click.echo(result.stdout)


# ---------------------------------------------------------------------------
# describe (was: info)
# ---------------------------------------------------------------------------


def _find_apx_specs(cwd: Path) -> list[Path]:
    """YAML files in *cwd* that load as a valid apx spec (best-effort)."""
    from ._yaml_spec import load_spec

    found = []
    for p in sorted([*cwd.glob("*.yaml"), *cwd.glob("*.yml")]):
        try:
            load_spec(p, strict=False)
            found.append(p)
        except Exception:
            continue
    return found


def _service_policy_description(config: "AgentConfig") -> dict[str, Any]:
    """Return safe Service Policy metadata without prompts or payloads."""
    return {
        "local_mode": config.service_policies.local_mode.value,
        "native_mode": config.service_policies.native_mode.value,
        "abac": config.service_policies.abac.model_dump(mode="json") if config.service_policies.abac else None,
        "attachments": [
            {
                "name": attachment.name,
                "target_type": attachment.target_type.value,
                "target": attachment.target,
                "mode": attachment.mode.value,
                "policies": [
                    {
                        "name": policy.name,
                        "kind": policy.kind.value,
                        "builtin": policy.builtin.value if policy.builtin else None,
                        "classifier": policy.classifier,
                        "function": policy.function,
                        "phase": policy.phase.value,
                        "rank": policy.rank,
                    }
                    for policy in attachment.policies
                ],
            }
            for attachment in config.service_policies.attachments
        ],
    }


def _describe_from_spec(yaml_path: Path, fmt: str) -> None:
    """Render what a YAML spec declares — pure-local, no agent resolution."""
    from ._yaml_spec import SpecValidationError, load_spec

    try:
        cfg = load_spec(yaml_path, strict=False)
    except SpecValidationError as e:
        raise click.ClickException(f"Invalid spec {yaml_path}: {e}") from e

    from ._app_state import declared_app_keys

    app_constants = declared_app_keys(cfg)
    payload = {
        "spec": str(yaml_path),
        "name": cfg.name,
        "model": cfg.model,
        "instructions": cfg.instructions,
        "template": cfg.template,
        "tools": cfg.tools,
        "sub_agents": cfg.sub_agents,
        "service_policies": _service_policy_description(cfg),
        "app_constants": app_constants,
    }
    if fmt == "json":
        click.echo(json.dumps(payload, indent=2))
        return

    click.echo(f"Agent spec: {yaml_path.name}")
    click.echo(f"  name:  {cfg.name}")
    click.echo(f"  model: {cfg.model}")
    if cfg.template:
        loc = f"{cfg.template.get('catalog')}.{cfg.template.get('schema')}"
        click.echo(f"  template: {cfg.template.get('name')} ({loc})")
    click.echo("\nInstructions:")
    if cfg.instructions.strip():
        click.echo(f"  {cfg.instructions}")
    else:
        click.echo("  (empty — add 'instructions:' to the YAML to say what it does)")
    if app_constants:
        click.echo("\nApp constants (keys only):")
        for key in app_constants:
            click.echo(f"  - {key}")
    click.echo(f"\nDeclared tools ({len(cfg.tools)}):")
    if not cfg.tools:
        click.echo("  (none)")
    for t in cfg.tools:
        click.echo(f"  - {t.get('type', '?')}: {t.get('name', '')}".rstrip())
    policy_info = _service_policy_description(cfg)
    attachments = policy_info["attachments"]
    click.echo(f"\nService Policies ({len(attachments)} attachments):")
    if not attachments:
        click.echo("  (none)")
    for attachment in attachments:
        click.echo(
            f"  - {attachment['name']}: {attachment['target_type']} "
            f"{attachment['target']} ({attachment['mode']})"
        )
        for policy in attachment["policies"]:
            click.echo(
                f"    - {policy['name']}: {policy['kind']} "
                f"{policy['phase']} rank={policy['rank']}"
            )
    if cfg.sub_agents:
        click.echo(f"\nSub-agents ({len(cfg.sub_agents)}):")
        for s in cfg.sub_agents:
            click.echo(f"  - {s}")


def _pick_local_spec(specs: "list[Path]") -> Path:
    """Interactive picklist of local ``.yaml`` agent specs → the chosen path.

    Used when ``agents describe`` finds more than one spec in the project. In a
    terminal it prompts (same style as the deployed-agent picklist);
    non-interactively it lists the specs and exits with guidance."""
    specs = sorted(specs, key=lambda p: p.name)
    if not sys.stdin.isatty():
        listing = "\n".join(f"  {p.name}" for p in specs)
        raise click.ClickException(
            "Multiple specs here — pass one:\n"
            f"  apx-agent agents describe <spec>.yaml\n\n{listing}"
        )
    click.secho("\nLocal agent specs:", fg="cyan", bold=True)
    click.echo()
    for i, p in enumerate(specs, 1):
        num = click.style(f"  {i:2})", fg="bright_green", bold=True)
        click.echo(f"{num} {click.style(p.name, fg='cyan')}")
    click.echo()
    idx = click.prompt(
        click.style("Spec number", fg="cyan", bold=True),
        type=click.IntRange(1, len(specs)),
        default=1,
    )
    return specs[idx - 1]


def _pick_app_agent(profile: str | None) -> str:
    """Interactive picklist of deployed app agents → the chosen app name.

    Used when ``agents describe --app`` is run without a name. In a terminal it
    discovers the workspace's running apx agents and prompts; non-interactively
    it lists them and exits with guidance (never hangs)."""
    from ._apps_discovery import discover_app_agents

    ws = _require_sdk(profile)
    click.secho("(discovering deployed agents…)", fg="bright_black", err=True)
    agents_ = sorted(discover_app_agents(ws), key=lambda a: a.app_name)
    if not agents_:
        raise click.ClickException(
            "No deployed app agents found. Run `apx-agent agents list` to check, "
            "or deploy one with `apx-agent agents deploy`."
        )
    if not sys.stdin.isatty():
        listing = "\n".join(f"  {a.app_name}" for a in agents_)
        raise click.ClickException(
            "Multiple deployed agents — pass one:\n"
            f"  apx-agent agents describe <name> --app\n\n{listing}"
        )
    click.secho("\nDeployed agents:", fg="cyan", bold=True)
    click.echo()
    for i, a in enumerate(agents_, 1):
        num = click.style(f"  {i:2})", fg="bright_green", bold=True)
        tools = f"{a.tool_count} tool{'' if a.tool_count == 1 else 's'}"
        click.echo(f"{num} {click.style(a.name, fg='cyan')}  "
                   f"{click.style(tools, fg='bright_black')}")
    click.echo()
    idx = click.prompt(
        click.style("Agent number", fg="cyan", bold=True),
        type=click.IntRange(1, len(agents_)),
        default=1,
    )
    return agents_[idx - 1].app_name


def _describe_app_agent(name: str, profile: str | None, fmt: str) -> None:
    """Fetch and print a deployed Databricks App agent's live A2A card."""
    from ._apps_discovery import fetch_app_card

    ws = _require_sdk(profile)
    hit = fetch_app_card(ws, name)
    if hit is None:
        raise click.ClickException(
            f"No running app agent named {name!r} found. "
            "Run `apx-agent agents list` to see what's deployed."
        )
    card = hit["card"]
    if fmt == "json":
        click.echo(json.dumps(hit, indent=2, default=str))
        return

    skills = card.get("skills") or []
    click.echo(f"{card.get('name') or name}   (app: {hit['app_name']})")
    if card.get("description"):
        click.echo(card["description"])
    click.echo(f"URL: {hit['url']}")
    caps = card.get("capabilities") or {}
    flags = [k for k in ("streaming", "multiTurn") if caps.get(k)]
    if flags:
        click.echo(f"Capabilities: {', '.join(flags)}")
    click.echo(f"\nTools ({len(skills)}):")
    if not skills:
        click.echo("  (none advertised)")
    for s in skills:
        sid = s.get("name") or s.get("id") or "?"
        desc = (s.get("description") or "").strip().splitlines()
        params = list((s.get("inputSchema") or {}).get("properties", {}).keys())
        line = f"  {sid:<24}  {desc[0] if desc else ''}"
        click.echo(line.rstrip())
        if params:
            click.echo(f"  {'':<24}  params: {', '.join(params)}")


@agents.command("describe")
@click.argument("spec", required=False, default=None, metavar="[SPEC]")
@click.option("--module", default="agent:agent", help='Agent module spec.')
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format.",
)
@click.option("--app", "app", is_flag=True,
              help="SPEC is a deployed Databricks App name; fetch its live A2A card.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile (~/.databrickscfg). Used with --app.")
def info(spec: str | None, module: str, fmt: str, app: bool, profile: str | None) -> None:
    """Introspect an agent — tools, resources, sub-agents, instructions.

    SPEC may be a .yaml spec (shows what it declares). Omit it inside a
    scaffolded project to introspect the materialized agent, or when only a
    lone spec is present it's auto-detected. Omit it OUTSIDE a project to pick
    from the workspace's deployed agents (the ``--app`` picklist, no flag
    needed). A BARE name (e.g. ``payroll-coworker``) is taken as a deployed
    Databricks App — no ``--app`` needed; its live A2A card is fetched.

    With ``--app``, SPEC is the name of a deployed Databricks App: its live A2A
    card is fetched and its tools printed (see ``apx-agent agents list``). Run
    ``--app`` WITHOUT a name to pick from a list of deployed agents.

    Pure local — no Databricks calls — unless SPEC is a deployed-app name or
    ``--app`` is given.
    """
    if app:
        if not spec:
            spec = _pick_app_agent(profile)  # picklist of deployed agents
        _describe_app_agent(spec, profile, fmt)
        return

    # Auto-detect: a BARE name (not a .yaml/.yml spec, not a `module:attr`
    # path) is never a local describe target — the local path below only
    # resolves .yaml specs and module:attr. So treat it as a deployed app name,
    # making `agents describe payroll-coworker` just work without --app.
    if spec and not spec.endswith((".yaml", ".yml")) and ":" not in spec:
        _describe_app_agent(spec, profile, fmt)
        return
    if spec and ":" in spec:
        module = spec

    from apx_agent._resources import (
        _iter_sub_agents,
        _iter_tool_fns,
        collect_resource_specs,
        get_resources,
    )
    from apx_agent._tool import get_tool_metadata

    # A .yaml SPEC (explicit, or passed via --module) → describe the spec.
    spec_arg = spec if (spec and spec.endswith((".yaml", ".yml"))) else None
    if spec_arg is None and module.endswith((".yaml", ".yml")):
        spec_arg = module
    if spec_arg is not None:
        spec_path = Path(spec_arg)
        if not spec_path.exists():
            raise click.ClickException(f"Spec file not found: {spec_arg}")
        _describe_from_spec(spec_path, fmt)
        return

    # No explicit module/spec: prefer a materialized project, else a lone spec,
    # else fall back to the DEPLOYED picklist (so a bare `agents describe`
    # outside a project just lets you pick a deployed agent — no --app needed).
    if module == "agent:agent":
        detected = _detect_module_spec()
        if detected is not None:
            module = detected
        else:
            specs = _find_apx_specs(Path.cwd())
            if len(specs) == 1:
                _describe_from_spec(specs[0], fmt)
                return
            if len(specs) > 1:
                _describe_from_spec(_pick_local_spec(specs), fmt)
                return
            # Nothing local here → pick from the workspace's deployed agents.
            _describe_app_agent(_pick_app_agent(profile), profile, fmt)
            return

    # Finalize so `apx-agent agents describe` reports the same tools/resources the serve and
    # deploy paths will, including Python-declared tools and their governance.
    agent = _load_finalized_agent(module)

    # Walk the whole tree — HandoffAgent / SequentialAgent / etc. have no
    # _tool_fns of their own; the tools live on nested LlmAgents.
    tool_fns = list(_iter_tool_fns(agent))
    sub_agents = list(_iter_sub_agents(agent))
    instructions = getattr(agent, "_instructions", None) or ""

    tools_info: list[dict[str, Any]] = []
    for fn in tool_fns:
        meta = get_tool_metadata(fn)
        doc_lines = (fn.__doc__ or "").strip().splitlines()
        tools_info.append({
            "name": fn.__name__,
            "doc": doc_lines[0] if doc_lines else "",
            "uc_name": meta.uc_name if meta else None,
            "grants": list(meta.grants) if meta else [],
            "resources": [
                {"kind": s.kind, "identifier": s.identifier}
                for s in get_resources(fn)
            ],
        })

    resource_specs = collect_resource_specs(agent)
    resources_info = [
        {"kind": s.kind, "identifier": s.identifier}
        for s in resource_specs
    ]

    from ._app_state import declared_app_keys

    app_constants = declared_app_keys(agent)
    payload = {
        "module": module,
        "instructions": instructions,
        "tools": tools_info,
        "sub_agents": sub_agents,
        "resources": resources_info,
        "app_constants": app_constants,
    }

    if fmt == "json":
        click.echo(json.dumps(payload, indent=2))
        return

    # text format
    click.echo(f"Agent loaded from {module}")
    if instructions:
        click.echo("\nInstructions:")
        click.echo(f"  {instructions}")
    if app_constants:
        click.echo("\nApp constants (keys only):")
        for key in app_constants:
            click.echo(f"  - {key}")
    click.echo(f"\nTools ({len(tools_info)}):")
    if not tools_info:
        click.echo("  (none — add tools with @tool, uc_function_tool(), or genie_tool())")
    for t in tools_info:
        line = f"  - {t['name']}"
        if t["uc_name"]:
            line += f"  →  UC: {t['uc_name']}"
            if t["grants"]:
                line += f"  (grants: {', '.join(t['grants'])})"
        click.echo(line)
        if t["doc"]:
            click.echo(f"      {t['doc']}")
    if sub_agents:
        click.echo(f"\nSub-agents ({len(sub_agents)}):")
        for s in sub_agents:
            click.echo(f"  - {s}")
    click.echo(f"\nDeclared resources ({len(resources_info)}):")
    for r in resources_info:
        click.echo(f"  - {r['kind']:<24} {r['identifier']}")


# ---------------------------------------------------------------------------
# traces list — inspect MLflow traces
# ---------------------------------------------------------------------------


@traces.command("list")
@click.option("--experiment", default=None,
              help="MLflow experiment name/id. Falls back to "
                   "experiment in [tool.apx] in pyproject.toml.")
@click.option("--agent", "agent_name", default=None,
              help="Filter to traces where apx.agent.name matches.")
@click.option("--operation", default=None,
              help="Filter by apx.operation (predict, tool_call, model_call, etc.).")
@click.option("--user", "user_filter", default=None,
              help="Filter to traces from this user (matches apx.user or mlflow.user tag).")
@click.option("--min-latency", "min_latency_ms", default=None, type=int,
              help="Only show traces with duration >= MIN_LATENCY ms.")
@click.option("--error-only", is_flag=True, default=False,
              help="Only show traces with ERROR or FAILED status.")
@click.option("--tag", "tag_filters", multiple=True, metavar="KEY=VAL",
              help="Filter by an attribute tag value — KEY=VAL (repeatable).")
@click.option("--limit", default=20, type=int, help="Max traces to return.")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def trace(
    experiment: str | None,
    agent_name: str | None,
    operation: str | None,
    user_filter: str | None,
    min_latency_ms: int | None,
    error_only: bool,
    tag_filters: tuple[str, ...],
    limit: int,
    fmt: str,
) -> None:
    """Fetch recent MLflow traces for a deployed agent.

    Use --user, --min-latency, --error-only, and --tag to narrow results.
    All filters combine with AND semantics.
    """
    try:
        import mlflow
    except ImportError as e:
        raise click.ClickException(
            "apx-agent traces list requires mlflow. Install with: uv add 'apx-agent[eval]'"
        ) from e

    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if not effective_experiment:
        raise click.UsageError(
            "Pass --experiment NAME or set experiment in [tool.apx] in pyproject.toml."
        )

    # Parse --tag KEY=VAL filters now; validate before hitting the API.
    parsed_tag_filters: list[tuple[str, str]] = []
    for kv in tag_filters:
        if "=" not in kv:
            raise click.UsageError(f"--tag value must be KEY=VAL, got: {kv!r}")
        k, v = kv.split("=", 1)
        parsed_tag_filters.append((k.strip(), v.strip()))

    from ._mlflow_tracing import mlflow_filter_literal, search_traces_for_experiment

    filter_parts: list[str] = []
    try:
        if agent_name:
            filter_parts.append(f"attributes.`apx.agent.name` = {mlflow_filter_literal(agent_name)}")
        if operation:
            filter_parts.append(f"attributes.`apx.operation` = {mlflow_filter_literal(operation)}")
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    filter_string = " AND ".join(filter_parts) if filter_parts else None

    # Fetch more than requested when post-filters are active so we can still
    # return --limit rows after they trim the result set.
    fetch_limit = limit * 4 if (user_filter or min_latency_ms or error_only or parsed_tag_filters) else limit

    try:
        raw = search_traces_for_experiment(
            effective_experiment,
            filter_string=filter_string,
            max_results=fetch_limit,
        )
    except Exception as e:
        raise click.ClickException(f"mlflow.search_traces failed: {e}") from e

    rows = _normalise_trace_rows(raw)

    # Post-filters (applied client-side for broad MLflow version compat).
    if error_only:
        rows = [r for r in rows if (r.get("status") or "").upper() in ("ERROR", "FAILED")]
    if user_filter:
        rows = [r for r in rows if (r.get("user") or "") == user_filter]
    if min_latency_ms is not None:
        rows = [r for r in rows if (r.get("duration_ms") or 0) >= min_latency_ms]
    for tag_key, tag_val in parsed_tag_filters:
        rows = [r for r in rows if str((r.get("tags") or {}).get(tag_key, "")) == tag_val]
    rows = rows[:limit]

    if fmt == "json":
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    if not rows:
        click.echo("No traces matched.")
        click.echo("Possible causes:")
        click.echo("  • The agent hasn't handled any requests yet — send a message via the Chat UI or API.")
        click.echo("  • Tracing isn't enabled — set MLFLOW_TRACKING_URI or configure an experiment.")
        click.echo("  • Wrong experiment name — check experiment in [tool.apx] in pyproject.toml.")
        return
    click.echo(f"{'TRACE_ID':<36}  {'AGENT':<20}  {'OPERATION':<14}  {'STATUS':<8}  {'DURATION_MS':>10}")
    for r in rows:
        click.echo(
            f"{r.get('trace_id', ''):<36}  "
            f"{(r.get('agent_name') or '-'):<20}  "
            f"{(r.get('operation') or '-'):<14}  "
            f"{(r.get('status') or '-'):<8}  "
            f"{(r.get('duration_ms') or 0):>10}"
        )


def _normalise_trace_rows(traces: Any) -> list[dict[str, Any]]:
    """Convert mlflow.search_traces output to a uniform list of dicts.

    mlflow returns either a list of Trace objects or a pandas DataFrame
    depending on the version + return_type kwarg. This helper accepts
    either and produces a flat list of dicts with the keys the CLI prints.
    Includes ``user`` (from apx.user / mlflow.user tags) and ``tags`` for
    client-side post-filtering in ``traces list``.
    """
    rows: list[dict[str, Any]] = []
    # DataFrame case
    if hasattr(traces, "to_dict"):
        try:
            records = traces.to_dict(orient="records")  # type: ignore[union-attr]
        except Exception:
            records = []
        for rec in records:
            attrs = rec.get("tags") or rec.get("attributes") or {}
            rows.append({
                "trace_id": rec.get("trace_id") or rec.get("request_id"),
                "agent_name": attrs.get("apx.agent.name"),
                "operation": attrs.get("apx.operation"),
                "user": attrs.get("apx.user") or attrs.get("mlflow.user"),
                "status": rec.get("status"),
                "duration_ms": rec.get("execution_time_ms"),
                "tags": attrs,
            })
        return rows
    # List-of-Trace case
    for t in traces or []:
        info = getattr(t, "info", None)
        data = getattr(t, "data", None)
        spans = getattr(data, "spans", None) or []
        # Pull root-span attributes if available; otherwise fall back to
        # trace-level tags.
        root_attrs: dict[str, Any] = {}
        if spans:
            root = spans[0]
            root_attrs = dict(getattr(root, "attributes", {}) or {})
        tags = dict(getattr(info, "tags", {}) or {}) if info else {}
        merged_attrs = {**tags, **root_attrs}
        rows.append({
            "trace_id": getattr(info, "trace_id", None) or getattr(info, "request_id", None),
            "agent_name": merged_attrs.get("apx.agent.name"),
            "operation": merged_attrs.get("apx.operation"),
            "user": merged_attrs.get("apx.user") or merged_attrs.get("mlflow.user"),
            "status": getattr(info, "status", None),
            "duration_ms": getattr(info, "execution_time_ms", None),
            "tags": merged_attrs,
        })
    return rows


# ---------------------------------------------------------------------------
# traces get — drill into a single trace by ID
# ---------------------------------------------------------------------------


@traces.command("get")
@click.argument("trace_id")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def traces_get_cmd(trace_id: str, fmt: str) -> None:
    """Show details and the span tree for a single trace by TRACE_ID."""
    try:
        import mlflow
    except ImportError as e:
        raise click.ClickException(
            "apx-agent traces get requires mlflow. Install with: uv add 'apx-agent[eval]'"
        ) from e

    try:
        trace = mlflow.get_trace(trace_id, silent=True)
    except Exception as e:
        raise click.ClickException(f"mlflow.get_trace failed: {e}") from e

    if trace is None:
        raise click.ClickException(
            f"Trace {trace_id!r} not found. "
            "Check the ID with:  apx-agent traces list"
        )

    info = getattr(trace, "info", None)
    data = getattr(trace, "data", None)
    spans = getattr(data, "spans", None) or []
    tags = dict(getattr(info, "tags", {}) or {}) if info else {}

    if fmt == "json":
        span_dicts = []
        for sp in spans:
            span_dicts.append({
                "name": getattr(sp, "name", None),
                "span_id": getattr(sp, "span_id", None),
                "parent_span_id": getattr(sp, "parent_span_id", None),
                "start_time_ns": getattr(sp, "start_time_ns", None),
                "end_time_ns": getattr(sp, "end_time_ns", None),
                "status": str(getattr(sp, "status", None)),
                "attributes": dict(getattr(sp, "attributes", {}) or {}),
            })
        click.echo(json.dumps({
            "trace_id": getattr(info, "trace_id", None) or getattr(info, "request_id", None),
            "status": str(getattr(info, "status", None)),
            "duration_ms": getattr(info, "execution_time_ms", None),
            "tags": tags,
            "spans": span_dicts,
        }, indent=2, default=str))
        return

    tid = getattr(info, "trace_id", None) or getattr(info, "request_id", trace_id)
    status = str(getattr(info, "status", "-"))
    duration = getattr(info, "execution_time_ms", None)
    duration_str = f"{duration} ms" if duration is not None else "-"
    click.echo(f"trace:    {tid}")
    click.echo(f"status:   {status}")
    click.echo(f"duration: {duration_str}")
    if tags:
        click.echo("tags:")
        for k, v in sorted(tags.items()):
            click.echo(f"  {k}: {v}")

    if not spans:
        click.echo("(no spans recorded)")
        return

    # Build parent→children index for tree rendering.
    children: dict[str | None, list[Any]] = {}
    for sp in spans:
        pid = getattr(sp, "parent_span_id", None)
        children.setdefault(pid, []).append(sp)

    click.echo("\nspans:")

    def _print_span(sp: Any, indent: int) -> None:
        name = getattr(sp, "name", "?")
        sid = getattr(sp, "span_id", "?")
        sp_status = str(getattr(sp, "status", "?"))
        start_ns = getattr(sp, "start_time_ns", None)
        end_ns = getattr(sp, "end_time_ns", None)
        span_ms = int((end_ns - start_ns) / 1_000_000) if (start_ns and end_ns) else None
        span_ms_str = f"  [{span_ms} ms]" if span_ms is not None else ""
        prefix = "  " * indent
        click.echo(f"{prefix}├─ {name}  ({sp_status}){span_ms_str}  id={sid}")
        for child in children.get(sid, []):
            _print_span(child, indent + 1)

    # Print top-level spans (those with no parent or whose parent is unknown).
    known_ids = {getattr(sp, "span_id", None) for sp in spans}
    roots = [
        sp for sp in spans
        if getattr(sp, "parent_span_id", None) not in known_ids
    ]
    for root in roots:
        _print_span(root, 0)


# ---------------------------------------------------------------------------
# traces feedback — attach and inspect trace-linked human feedback
# ---------------------------------------------------------------------------


@traces.command("feedback")
@click.argument("trace_id")
@click.option("--name", required=True, help="Assessment or judge-compatible name.")
@click.option("--value", required=True, help="Boolean, number, or string value.")
@click.option("--comment", default=None, help="Reviewer rationale or comment.")
@click.option("--source", default=None, help="Reviewer or review application source.")
@click.option("--idempotency-key", default=None, help="Best-effort replay key.")
@click.option(
    "--evidence", "evidence_items", multiple=True, metavar="KEY=VALUE",
    help="Evidence metadata (repeatable).",
)
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def traces_feedback_cmd(
    trace_id: str,
    name: str,
    value: str,
    comment: str | None,
    source: str | None,
    idempotency_key: str | None,
    evidence_items: tuple[str, ...],
    fmt: str,
) -> None:
    """Attach human feedback to an existing TRACE_ID."""
    from dataclasses import asdict

    from ._trace_feedback import TraceFeedback, attach_feedback

    evidence: dict[str, str] = {}
    for item in evidence_items:
        if "=" not in item:
            raise click.UsageError(f"--evidence value must be KEY=VALUE, got: {item!r}")
        key, evidence_value = item.split("=", 1)
        if not key.strip():
            raise click.UsageError("--evidence KEY must be non-empty")
        evidence[key.strip()] = evidence_value.strip()

    try:
        parsed_value = json.loads(value)
    except json.JSONDecodeError:
        parsed_value = value

    try:
        result = attach_feedback(TraceFeedback(
            trace_id=trace_id,
            name=name,
            value=parsed_value,
            comment=comment,
            source=source,
            idempotency_key=idempotency_key,
            evidence=evidence or None,
        ))
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if fmt == "json":
        click.echo(json.dumps(asdict(result), indent=2, sort_keys=True))
        return
    action = "created" if result.created else "reused"
    click.echo(
        f"Feedback {action}: trace={result.trace_id} name={result.name} "
        f"id={result.feedback_id or '-'}"
    )


@traces.command("feedback-view")
@click.argument("trace_id")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def traces_feedback_view_cmd(trace_id: str, fmt: str) -> None:
    """Show normalized assessments attached to TRACE_ID."""
    from dataclasses import asdict

    from ._trace_feedback import get_feedback_view

    try:
        view = get_feedback_view(trace_id)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if fmt == "json":
        click.echo(json.dumps(asdict(view), indent=2, sort_keys=True))
        return
    click.echo(f"trace: {view.trace_id}")
    for assessment in view.assessments:
        click.echo(
            f"{assessment.kind}: {assessment.name or '-'}={assessment.value} "
            f"source={assessment.source_id or '-'}"
        )


# ---------------------------------------------------------------------------
# traces delete — purge traces
# ---------------------------------------------------------------------------


@traces.command("delete")
@click.option("--trace-id", "trace_ids", multiple=True,
              help="Specific trace IDs to delete (repeatable).")
@click.option("--experiment", default=None,
              help="MLflow experiment name. Falls back to experiment in [tool.apx]. "
                   "Required when using --hours instead of --trace-id.")
@click.option("--hours", default=None, type=int,
              help="Delete traces older than HOURS hours. "
                   "Mutually exclusive with --trace-id.")
@click.option("--max-traces", default=None, type=int,
              help="Cap the number of traces deleted when using --hours.")
@click.option("--yes", "-y", "assume_yes", is_flag=True,
              help="Skip confirmation prompt.")
def traces_delete_cmd(
    trace_ids: tuple[str, ...],
    experiment: str | None,
    hours: int | None,
    max_traces: int | None,
    assume_yes: bool,
) -> None:
    """Delete traces from the MLflow store.

    Two modes:

    \b
      By ID:    apx-agent traces delete --trace-id abc123 --trace-id def456
      By age:   apx-agent traces delete --experiment /exp/my-agent --hours 48
    """
    try:
        import mlflow
    except ImportError as e:
        raise click.ClickException(
            "apx-agent traces delete requires mlflow. Install with: uv add 'apx-agent[eval]'"
        ) from e

    if trace_ids and hours is not None:
        raise click.UsageError("--trace-id and --hours are mutually exclusive.")
    if not trace_ids and hours is None:
        raise click.UsageError("Pass --trace-id ID [...] or --hours N to select traces.")

    if trace_ids:
        if not assume_yes:
            click.confirm(
                f"Delete {len(trace_ids)} trace(s)? This cannot be undone.", abort=True
            )
        client = mlflow.MlflowClient()
        # delete_traces requires experiment_id; look it up from any experiment
        # associated with these traces by fetching each one.
        exp_ids: set[str] = set()
        for tid in trace_ids:
            t = mlflow.get_trace(tid, silent=True)
            if t is None:
                click.echo(f"  warning: trace {tid!r} not found, skipping.", err=True)
                continue
            info = getattr(t, "info", None)
            eid = getattr(info, "experiment_id", None)
            if eid:
                exp_ids.add(eid)
        if not exp_ids:
            raise click.ClickException("Could not resolve experiment IDs for the given trace IDs.")
        deleted = 0
        for eid in exp_ids:
            deleted += client.delete_traces(
                experiment_id=eid,
                trace_ids=list(trace_ids),
            )
        click.echo(f"Deleted {deleted} trace(s).")
        return

    # --hours mode
    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if not effective_experiment:
        raise click.UsageError(
            "Pass --experiment NAME or set experiment in [tool.apx] in pyproject.toml."
        )
    import time as _time
    assert hours is not None
    cutoff_ms = int((_time.time() - hours * 3600) * 1000)
    if not assume_yes:
        click.confirm(
            f"Delete traces in {effective_experiment!r} older than {hours}h? "
            "This cannot be undone.",
            abort=True,
        )
    try:
        exp = mlflow.get_experiment_by_name(effective_experiment)
    except Exception as e:
        raise click.ClickException(f"Could not find experiment {effective_experiment!r}: {e}") from e
    if exp is None:
        raise click.ClickException(f"Experiment {effective_experiment!r} not found.")
    client = mlflow.MlflowClient()
    kwargs: dict[str, Any] = {"experiment_id": exp.experiment_id, "max_timestamp_millis": cutoff_ms}
    if max_traces is not None:
        kwargs["max_traces"] = max_traces
    deleted = client.delete_traces(**kwargs)
    click.echo(f"Deleted {deleted} trace(s).")


# ---------------------------------------------------------------------------
# eval lint — static checks
# ---------------------------------------------------------------------------


@eval_group.command("lint")
@click.option("--module", default="agent:agent", help="Agent module spec.")
@click.option("--model", default=None,
              help="Model endpoint to lint (in addition to any compiled into the tree).")
@click.option("--format", "fmt",
              type=click.Choice(["text", "json"]),
              default="text",
              help="Output format.")
def lint_cmd(module: str, model: str | None, fmt: str) -> None:
    """Run static checks against an agent — instructions, tool docstrings,
    sub-agent URL env vars, model name shape.

    Exits non-zero if any ERROR findings are reported. WARNING findings
    are reported but don't fail. Pair with ``apx-agent eval test`` (smoke) and
    ``apx-agent eval run`` (behavior) for a full pre-deploy check.
    """
    from ._lint import Severity, lint_agent

    agent = _load_finalized_agent(module)

    from ._inspection import _load_agent_config
    from ._settings import resolve_settings

    declared = resolve_settings(agent, _load_agent_config())
    effective_model = model or (declared.model if "model" in declared.model_fields_set else None)

    findings = lint_agent(agent, model=effective_model)

    if fmt == "json":
        click.echo(json.dumps(
            [
                {
                    "code": f.code,
                    "severity": f.severity.value,
                    "location": f.location,
                    "message": f.message,
                }
                for f in findings
            ],
            indent=2,
        ))
    else:
        if not findings:
            click.echo("apx-agent eval lint: clean — no findings.")
        else:
            for f in findings:
                marker = {
                    Severity.ERROR: "ERROR",
                    Severity.WARNING: "warn ",
                    Severity.INFO: "info ",
                }[f.severity]
                click.echo(f"  [{marker}] {f.code}  {f.location}")
                click.echo(f"           {f.message}")

    n_errors = sum(1 for f in findings if f.is_error())
    if n_errors:
        click.echo(f"\napx lint: {n_errors} error(s).", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# hot-swap — change LLM endpoint on a deployed agent without re-logging
# ---------------------------------------------------------------------------


@agents.command("hot-swap")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("agents hot-swap"),
              default="apps",
              help="Deploy target: 'apps' re-deploys the Apps bundle with a different --var. "
                   "See docs/apps-canary-hotswap-design.md.")
@click.option("--model", "llm_arg", default=None,
              help="New LLM endpoint name (synonymous with --llm-endpoint).")
@click.option("--llm-endpoint", "llm_endpoint", default=None,
              help="New LLM endpoint name (e.g. databricks-claude-opus-4-7).")
@click.option("--profile", default=None,
              help="Databricks CLI profile.")
@click.option("--bundle-target", default="prod",
              help="DAB target to redeploy. Default 'prod'.")
@click.option("--var-name", default=None,
              help="Bundle variable name to override. Default 'llm_endpoint_name'.")
@click.option("--app-name", default=None,
              help="Workspace App name for the result record. "
                   "Defaults to the resolved app name from databricks.yml.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure).")
def hot_swap_cmd(
    deploy_target: str,
    llm_arg: str | None,
    llm_endpoint: str | None,
    profile: str | None,
    bundle_target: str,
    var_name: str | None,
    app_name: str | None,
    as_json: bool,
) -> None:
    """Hot-swap a deployed agent's LLM endpoint.

    Re-deploys the Apps bundle with a different `--var llm_endpoint_name=NEW`;
    the App restarts off the new env. See docs/apps-canary-hotswap-design.md.
    For canary soak environments, use `apx-agent canary` instead.
    """
    with _json_cli_errors(as_json):
        new_value = llm_endpoint or llm_arg
        if not new_value:
            raise click.UsageError("--llm-endpoint is required.")
        _hot_swap_apps_cli(
            new_value=new_value,
            profile=profile,
            bundle_target=bundle_target,
            var_name=var_name,
            app_name=app_name,
            as_json=as_json,
        )




def _hot_swap_apps_cli(
    *,
    new_value: str,
    profile: str | None,
    bundle_target: str,
    var_name: str | None,
    app_name: str | None,
    as_json: bool = False,
) -> None:
    """Click handler body for the Apps hot-swap path."""
    from ._hot_swap_apps import DEFAULT_LLM_VAR_NAME, hot_swap_apps

    cwd = Path.cwd()
    # Resolve the app_name from the bundle if the operator didn't pass one.
    if app_name is None:
        doc = _read_databricks_yml(cwd)
        _, app_name = _resolve_app_name(doc)

    try:
        result = hot_swap_apps(
            cwd=cwd,
            app_name=app_name,
            new_value=new_value,
            run_cmd=_run_databricks_cmd,
            profile=profile,
            bundle_target=bundle_target,
            var_name=var_name or DEFAULT_LLM_VAR_NAME,
        )
    except Exception as e:
        raise click.ClickException(f"hot-swap --target apps failed: {type(e).__name__}: {e}") from e

    if as_json:
        click.echo(json.dumps({
            "ok": True,
            "target": "apps",
            "app_name": result.app_name,
            "bundle_target": result.bundle_target,
            "var_name": result.var_name,
            "new_value": result.new_value,
            "previous_value": result.previous_value,
        }))
        return
    click.echo(f"apx-agent agents hot-swap --target apps: {result.app_name}")
    click.echo(f"  bundle target:  {result.bundle_target}")
    click.echo(f"  var:            {result.var_name}")
    click.echo(f"  new value:      {result.new_value}")
    click.echo(
        f"  previous value: {result.previous_value or '(none — var had no default)'}"
    )
    click.echo(
        "  (the App is restarting; check `databricks apps get` to confirm RUNNING)"
    )


@agents.command(
    "redeploy",
    context_settings={"ignore_unknown_options": True},
)
@click.argument("uc_name", metavar="NAME")
@click.argument("extra_args", nargs=-1, type=click.UNPROCESSED)
def redeploy_cmd(uc_name: str, extra_args: tuple[str, ...]) -> None:
    """Redeploy an already-deployed agent from its remembered local checkout.

    NAME is the same three-part UC name ``apx-agent agents status`` takes.
    Looks up the local project directory this agent was last deployed from —
    recorded automatically by a successful ``apx-agent agents deploy`` — then
    reruns ``apx-agent agents deploy`` from there, relying on whatever's
    already persisted in that project's own ``pyproject.toml``/
    ``databricks.yml`` rather than replaying historical flags. Anything
    passed after NAME is forwarded to that inner deploy call unchanged, e.g.
    ``apx-agent agents redeploy main.apx.my-agent --env FOO=bar``.

    Only works for agents deployed from THIS machine — there is no
    cross-machine lookup. If nothing is recorded, cd into the agent's project
    directory and run ``apx-agent agents deploy`` directly.
    """
    import subprocess

    entry = _load_deploy_history_entry(uc_name)
    if entry is None:
        raise click.ClickException(
            f"No local deploy history for {uc_name}. Redeploy manually: cd "
            "into its project directory and run `apx-agent agents deploy`."
        )
    path = Path(entry["path"])
    if not path.is_dir():
        raise click.ClickException(
            f"{uc_name} was last deployed from {path}, which no longer "
            "exists locally. cd into its current project directory and run "
            "`apx-agent agents deploy` directly."
        )
    local_sha = _git_head_sha(path)
    stored_sha = entry.get("git_sha")
    if local_sha and stored_sha and local_sha != stored_sha:
        click.echo(
            f"# local HEAD ({local_sha}) differs from the last deployed "
            f"commit ({stored_sha}) at {path}",
            err=True,
        )
    if _git_is_dirty(path):
        click.echo(f"# working tree at {path} has uncommitted changes", err=True)
    click.echo(f"# redeploying {uc_name} from {path}", err=True)
    result = subprocess.run(
        ["apx-agent", "agents", "deploy", *extra_args], cwd=str(path),
    )
    raise click.exceptions.Exit(result.returncode)


# ---------------------------------------------------------------------------
# eval test — local smoke test
# ---------------------------------------------------------------------------


@eval_group.command("test")
@click.option("--module", default="agent:agent", help="Agent module spec.")
@click.option("--prompt", "prompts", multiple=True,
              help='Prompt to send. Repeat for multiple; defaults to one "hi" prompt.')
@click.option("--prompts-file", "prompts_file", default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="Newline-separated file of prompts (one per line).")
@click.option("--model", default=None,
              help="LLM endpoint. Defaults to model= on the agent.")
def test_cmd(
    module: str,
    prompts: tuple[str, ...],
    prompts_file: str | None,
    model: str | None,
) -> None:
    """Compile the agent locally and send sample prompts through it.

    Smoke test for "did I break the import / can the agent at least
    accept a message and return something?" No eval dataset or quality scorers
    required. Uses the eval extra (MLflow) for the ChatAgent runtime.
    """
    agent = _load_finalized_agent(module)

    from ._inspection import _load_agent_config
    from ._settings import resolve_settings

    declared = resolve_settings(agent, _load_agent_config())
    effective_model = model or (declared.model if "model" in declared.model_fields_set else None)
    if not effective_model:
        raise click.UsageError(
            "Pass --model NAME or set model= on the agent in agent.py."
        )

    prompt_list: list[str] = list(prompts)
    if prompts_file:
        with open(prompts_file) as f:
            prompt_list.extend(line.strip() for line in f if line.strip())
    if not prompt_list:
        prompt_list = ["hi"]

    try:
        from apx_agent import compile_to_chat_agent
        from mlflow.types.agent import ChatAgentMessage
    except ImportError as e:
        raise click.ClickException(
            "apx-agent eval test requires the eval extra (mlflow). "
            "Install with: uv add 'apx-agent[eval]'"
        ) from e

    chat_agent = compile_to_chat_agent(agent, model=effective_model)

    import time
    failures = 0
    for i, prompt in enumerate(prompt_list, start=1):
        click.echo(f"\n--- prompt {i}: {prompt!r}")
        start = time.time()
        try:
            response = chat_agent.predict(
                messages=[ChatAgentMessage(role="user", content=prompt)],
            )
            elapsed_ms = int((time.time() - start) * 1000)
            messages = getattr(response, "messages", []) or []
            assistant = next(
                (m for m in reversed(messages)
                 if getattr(m, "role", None) == "assistant"),
                None,
            )
            text = getattr(assistant, "content", "") if assistant else ""
            preview_lines = (text or "").strip().splitlines()
            preview = preview_lines[0] if preview_lines else "(empty)"
            click.echo(f"    ok  ({elapsed_ms} ms)  {preview[:120]}")
        except Exception as e:
            failures += 1
            elapsed_ms = int((time.time() - start) * 1000)
            click.echo(f"    FAIL ({elapsed_ms} ms): {type(e).__name__}: {e}", err=True)

    click.echo(
        f"\n{len(prompt_list) - failures}/{len(prompt_list)} prompts passed.",
        err=True,
    )
    if failures:
        raise click.exceptions.Exit(1)


# ---------------------------------------------------------------------------
# list — discover deployed apx-agents
# ---------------------------------------------------------------------------


# (list group removed — use `apx-agent agents list` or `apx-agent uc catalogs/schemas/tables/tools`)


def _connect_workspace(profile: str | None) -> "tuple[Any, Any]":
    """Return (WorkspaceClient, Config), with an interactive profile picker on auth errors.

    When no profile is given and auth is ambiguous (e.g. multiple profiles for
    the same host), prompts the user to pick one interactively. Falls back to a
    plain error list when stdin is not a TTY (CI / piped usage).
    """
    try:
        from databricks.sdk import WorkspaceClient
        from databricks.sdk.config import Config
        cfg = Config(profile=profile) if profile else Config()
        return WorkspaceClient(config=cfg), cfg
    except ImportError as e:
        raise click.ClickException(
            "databricks-sdk is required. Install with: uv add databricks-sdk"
        ) from e
    except Exception as e:
        if profile is not None:
            raise click.ClickException(
                f"Could not connect to Databricks with profile '{profile}': {e}"
            ) from e
        # No profile given — offer an interactive picker when running in a terminal.
        profiles = _list_databricks_profiles()
        if not profiles:
            raise click.ClickException(
                f"Could not resolve Databricks authentication: {e}\n"
                "Run: databricks auth login --host <workspace-url>"
            ) from e
        # Prefer profiles marked valid; fall back to all if none are valid.
        display = [(n, h) for n, h, v in profiles if v] or [(n, h) for n, h, _ in profiles]
        if sys.stdin.isatty():
            click.secho("\nMultiple Databricks profiles found.", fg="cyan", bold=True)
            click.echo("Pick one:\n")
            for i, (name, host) in enumerate(display, 1):
                num = click.style(f"  {i:2})", fg="bright_green", bold=True)
                click.echo(f"{num} {click.style(name, fg='cyan')}  "
                           f"{click.style(f'({host})', fg='bright_black')}")
            click.echo()
            idx = click.prompt(
                click.style("Profile number", fg="cyan", bold=True),
                type=click.IntRange(1, len(display)),
                default=1,
            )
            chosen = display[idx - 1][0]
            click.secho(
                f"\nTip: export DATABRICKS_CONFIG_PROFILE={chosen}  "
                f"(or pass --profile {chosen}) to skip this prompt.\n",
                fg="bright_black",
            )
            return _connect_workspace(chosen)
        # Non-interactive fallback: list profiles and exit cleanly.
        names = [n for n, _ in display]
        hint = "\n".join(f"  {n}" for n in names)
        raise click.ClickException(
            f"Could not resolve Databricks authentication.\n"
            f"Pass --profile to choose one:\n{hint}\n\n"
            f"Example:  apx-agent <command> --profile {names[0]}"
        ) from None


def _require_sdk(profile: str | None = None) -> "Any":
    """Return a WorkspaceClient, optionally scoped to a named config profile."""
    ws, _ = _connect_workspace(profile)
    return ws


def _fleet_resolve(
    ws: Any,
    *,
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
) -> list[Any]:
    """List registered models and resolve them with the fleet selector."""
    from apx_agent import _fleet

    try:
        models = list(ws.registered_models.list(
            catalog_name=catalog, schema_name=schema, include_browse=False,
        ))
    except TypeError:
        models = list(ws.registered_models.list())  # type: ignore[call-arg]
    try:
        where = _fleet.parse_where(list(where_exprs))
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    return _fleet.resolve_agents(
        models, catalog=catalog, schema=schema, name_glob=name_glob,
        where=where, uc_names=list(uc_names) or None,
    )


def _fleet_select_options(f: Any) -> Any:
    """Reusable selection options shared by every fleet command."""
    f = click.option("--catalog", default=None, help="Restrict to a UC catalog.")(f)
    f = click.option("--schema", default=None,
                     help="Restrict to a UC schema (requires --catalog).")(f)
    f = click.option("--name", "name_glob", default=None,
                     help="Glob match against apx.agent.name (e.g. 'payroll-*').")(f)
    f = click.option("--where", "where_exprs", multiple=True,
                     help="Tag predicate key=value (repeatable, AND-ed).")(f)
    f = click.option("--uc-name", "uc_names", multiple=True,
                     help="Explicit registered-model name; bypasses filters.")(f)
    f = click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
                     help="Databricks config profile.")(f)
    return f


def _discover_local_agents(start: Path) -> list[dict[str, Any]]:
    """Agents DECLARED in the local project — AST-parsed from source, no auth.

    Walks up from ``start`` to the nearest ``pyproject.toml`` (the project root),
    then AST-parses every ``agent.py`` / ``agent_router.py`` under it for the
    agents it assigns. Returns ``[{agent_name, kind, tool_count, source}]``.
    A composition project yields one row per declared leaf + the root wrapper.
    """
    from ._ui_edit import _parse_agent_nodes

    root = start.resolve()
    for d in [root, *root.parents]:
        if (d / "pyproject.toml").is_file():
            root = d
            break
    skip = {".venv", "node_modules", ".worktrees", ".git", "__pycache__", "dist", "build"}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pattern in ("agent.py", "agent_router.py"):
        for p in sorted(root.rglob(pattern)):
            if any(part in skip for part in p.parts):
                continue
            rel = str(p.relative_to(root))
            if rel in seen:
                continue
            seen.add(rel)
            try:
                nodes = _parse_agent_nodes(p.read_text())
            except Exception:
                continue
            for n in nodes:
                rows.append({
                    "agent_name": n["name"],
                    "kind": n.get("wrapper") or "Agent",
                    "tool_count": len(n.get("tools") or []),
                    "source": rel,
                })
    rows.sort(key=lambda r: (r["source"], r["agent_name"]))
    return rows


def _registry_list_rows(
    ws: "WorkspaceClient", *, fmt: str, include_stale: bool
) -> list[dict[str, Any]]:
    """Best-effort read of the agent-registry routing ledger for ``agents list`` (#1439).

    Returns [] when the registry can't be resolved or read — the UC/Apps
    listing must never break because the ledger is missing or unreachable.
    The warning goes to stderr, and only in text mode: json mode keeps stdout
    parseable.
    """
    try:
        cfg = _read_apx_agent_config()
        table = _cli_registry_tables(ws, cfg, None, None).agents
        from ._publish import list_registry_agents

        return list_registry_agents(registry_table=table, ws=ws, include_stale=include_stale)
    except Exception as exc:
        if fmt != "json":
            click.echo(
                f"warning: agent registry unreadable ({exc}); listing without it",
                err=True,
            )
        return []


@agents.command("list")
@click.option("--local", "local_only", is_flag=True,
              help="List agents DECLARED in the current project (offline — no Databricks calls).")
@click.option("--catalog", default=None,
              help="Restrict to a UC catalog. Default: any.")
@click.option("--schema", default=None,
              help="Restrict to a UC schema (requires --catalog).")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--apps-only", is_flag=True,
              help="Only agents deployed as Databricks Apps (skip the UC-registered scan).")
@click.option("--include-stale", is_flag=True,
              help="Also show expired and retired agent-registry rows (hidden by default).")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile (~/.databrickscfg).")
def list_agents_cmd(
    local_only: bool, catalog: str | None, schema: str | None, fmt: str,
    apps_only: bool, profile: str | None, include_stale: bool,
) -> None:
    """Discover apx-agents — locally declared or deployed to the workspace.

    ``--local`` lists agents DECLARED in the current project by AST-parsing its
    source — fully offline, no Databricks calls (handy in a fresh clone, CI, or
    before any deploy). Without it, lists agents DEPLOYED to the workspace from
    two sources merged into one table with a SERVING column: UC-registered
    models tagged ``apx.agent.name`` and agents running as Databricks Apps
    (probed via their A2A card). ``--apps-only`` skips the UC scan.

    Agents present only in the agent-registry routing ledger (e.g. registered
    by a builder deploy) join the table as ``registry:<target>/<stage>`` rows;
    expired and retired rows stay hidden unless ``--include-stale``.
    """
    if local_only:
        if catalog or schema or apps_only or include_stale:
            raise click.UsageError(
                "--local reads project source; it can't combine with "
                "--catalog/--schema/--apps-only/--include-stale (those scope the workspace scan)."
            )
        local_rows = _discover_local_agents(Path.cwd())
        if fmt == "json":
            click.echo(json.dumps(local_rows, indent=2, default=str))
            return
        if not local_rows:
            click.echo("No agents declared in this project.")
            click.echo("Scaffold one with:  apx-agent agents scaffold <NAME>")
            return
        name_w = max((len(r["agent_name"]) for r in local_rows), default=5)
        kind_w = max((len(r["kind"]) for r in local_rows), default=4)
        click.echo(f"{'AGENT':<{name_w}}  {'KIND':<{kind_w}}  TOOLS  SOURCE")
        for r in local_rows:
            click.echo(f"{r['agent_name']:<{name_w}}  {r['kind']:<{kind_w}}  "
                       f"{r['tool_count']:>5}  {r['source']}")
        return

    if schema and not catalog:
        raise click.UsageError("--schema requires --catalog.")
    if apps_only and (catalog or schema):
        raise click.UsageError("--apps-only can't be combined with --catalog/--schema (those scope the UC scan).")

    ws = _require_sdk(profile)
    agents_ = [] if apps_only else _fleet_resolve(
        ws, catalog=catalog, schema=schema, name_glob=None,
        where_exprs=(), uc_names=(),
    )
    rows: list[dict[str, Any]] = []
    # app_name -> row, so app discovery can fill in the live URL for an
    # apps-deploy that also registered a UC manifest (rather than duplicate it).
    by_app_name: dict[str, dict[str, Any]] = {}
    from ._apps_registry import tag_value
    for a in agents_:
        resource_count = 0
        try:
            resource_count = len(json.loads(tag_value(a.tags, "apx.agent.metadata") or "{}")
                                 .get("resources") or [])
        except Exception:
            pass
        serving = "apps" if tag_value(a.tags, "apx.serving") == "apps" else "model-serving"
        row = {
            "agent_name": a.name,
            "serving": serving,
            "model_endpoint": a.model,
            "uc_name": a.uc_name,
            "url": None,
            "tool_count": tag_value(a.tags, "apx.agent.tool_count"),
            "resource_count": resource_count,
        }
        rows.append(row)
        if a.app_name:
            by_app_name[a.app_name] = row

    # App-discovered agents: probe Databricks Apps for their A2A card. Merge into
    # the UC manifest row when app_name matches; otherwise add a standalone row
    # (an apps-deploy that never registered a UC manifest, e.g. no UC name).
    from ._apps_discovery import discover_app_agents

    if fmt != "json":
        click.echo("(checking Databricks Apps for agents…)", err=True)
    app_agents = discover_app_agents(ws)
    for app in app_agents:
        existing = by_app_name.get(app.app_name)
        if existing is not None:
            existing["url"] = app.url
            continue
        rows.append({
            "agent_name": app.name,
            "serving": "apps",
            "model_endpoint": None,
            "uc_name": None,
            "url": app.url,
            "tool_count": app.tool_count,
            "resource_count": 0,
        })

    # Routing-ledger rows (#1439): agents present only in the agent registry
    # (e.g. registered by a builder deploy) join the listing. Expired and
    # retired rows stay hidden unless --include-stale. Advisory: a registry
    # that can't be read never breaks the listing.
    known = {r["agent_name"] for r in rows}
    for row in _registry_list_rows(ws, fmt=fmt, include_stale=include_stale):
        if row.get("name") in known:
            continue
        target = row.get("runtime_target")
        stage = row.get("stage")
        serving = "registry"
        if target:
            serving += f":{target}"
        if stage:
            serving += f"/{stage}"
        rows.append({
            "agent_name": row.get("name"),
            "serving": serving,
            "model_endpoint": None,
            "uc_name": None,
            "url": row.get("endpoint_url"),
            "tool_count": None,
            "resource_count": 0,
            "stage": stage,
        })

    rows.sort(key=lambda r: (r["serving"], (r["agent_name"] or "")))

    if fmt == "json":
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    if not rows:
        click.echo("No apx agents found in this workspace.")
        click.echo("Deploy one with:  apx-agent agents deploy")
        click.echo("Then run this command again to see it here.")
        return

    # Widths sized to the data so columns stay aligned regardless of name length.
    # UC NAME is dropped entirely when no agent has one (e.g. an all-Apps fleet),
    # and the long, variable ENDPOINT/URL goes last so it never shifts the
    # right-aligned TOOLS column around.
    show_uc = any(r["uc_name"] for r in rows)
    name_w = max(len("AGENT"), *(len(r["agent_name"] or "-") for r in rows))
    srv_w = max(len("SERVING"), *(len(r["serving"]) for r in rows))
    uc_w = max(len("UC NAME"), *(len(r["uc_name"] or "-") for r in rows)) if show_uc else 0

    header = f"{'AGENT':<{name_w}}  {'SERVING':<{srv_w}}  "
    if show_uc:
        header += f"{'UC NAME':<{uc_w}}  "
    header += f"{'TOOLS':>5}  ENDPOINT"
    click.echo(header)

    for r in rows:
        endpoint = r["model_endpoint"] or r["url"] or "-"
        line = f"{(r['agent_name'] or '-'):<{name_w}}  {r['serving']:<{srv_w}}  "
        if show_uc:
            line += f"{(r['uc_name'] or '-'):<{uc_w}}  "
        line += f"{(r['tool_count'] or '-'):>5}  {endpoint}"
        click.echo(line)

    # Tell the user how to act on a row — close the list→inspect gap.
    click.secho(
        "\n↳ inspect one:  apx-agent agents describe --app   (pick from a list)",
        fg="bright_black",
    )


@agents.command("cleanup")
@click.option("--apply", "apply", is_flag=True,
              help="Actually mark the expired rows retired. Default: dry-run.")
@click.option("--registry-table", default=None,
              help="UC Delta agent registry table. Defaults to registry_table in "
                   "[tool.apx.deploy] or <workspace default catalog>.apx.agent_registry.")
@click.option("--warehouse-id", default=None,
              help="SQL warehouse to use; auto-discovered when omitted.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout instead of text.")
def cleanup_registry_cmd(
    apply: bool,
    registry_table: str | None,
    warehouse_id: str | None,
    profile: str | None,
    as_json: bool,
) -> None:
    """Mark expired agent-registry rows ``retired`` — dry-run by default (#1439).

    Expired rows are previews whose host outlived its TTL; readers already
    report them as retired, so this only persists that state. The command
    never deletes rows and never touches a row that has not expired. Run with
    --apply to write; without it, prints the rows it would retire.
    """
    ws, _cfg = _connect_workspace(profile)
    cfg = _read_apx_agent_config()
    table = _cli_registry_tables(ws, cfg, registry_table, None).agents
    from ._publish import retire_expired_registry_rows

    try:
        rows = retire_expired_registry_rows(
            registry_table=table, ws=ws, warehouse_id=warehouse_id, apply=apply,
        )
    except Exception as exc:
        raise click.ClickException(f"registry cleanup failed: {exc}") from exc
    verb = "retired" if apply else "would retire"
    if as_json:
        click.echo(json.dumps(
            {"dry_run": not apply, "registry_table": table, "rows": rows},
            indent=2, default=str,
        ))
        return
    if not rows:
        click.echo(f"No expired rows in {table}.")
        return
    click.echo(f"{verb} {len(rows)} expired row(s) in {table}:")
    for row in rows:
        click.echo(f"  {row.get('name')}  (agent_id={row.get('agent_id')}, stage={row.get('stage')})")
    if not apply:
        click.echo("Dry-run — re-run with --apply to write.")


# ---------------------------------------------------------------------------
# agents status — post-deploy health + provenance in one command (issue #410)
# ---------------------------------------------------------------------------


def _probe_local_sub_agents(cwd: Path) -> list[_doctor_mod.SubAgentProbe]:
    """Reachability of the local project's declared sub-agents (issue #445).

    Empty when ``cwd`` isn't an apx project or declares no ``sub_agents``.
    Never raises — ``agents status`` must not crash because a local
    pyproject is unreadable.
    """
    try:
        from ._doctor_durable import effective_config_isolated

        cfg = effective_config_isolated(cwd)  # sub_agents are declared on the agent (3d)
    except Exception:
        return []
    if cfg is None or not cfg.sub_agents:
        return []
    return _doctor_mod.probe_sub_agents(cfg.sub_agents)


@agents.command("status")
@click.argument("uc_name", metavar="[NAME]", required=False)
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile (~/.databrickscfg).")
def agents_status_cmd(uc_name: str | None, fmt: str, profile: str | None) -> None:
    """Is the deployed agent up, and what's running? — post-deploy health check.

    Resolves the latest deployed version from Unity Catalog, then probes the
    live target: a Databricks Apps deploy gets its app state plus a quick
    ``/readyz`` probe; a model-serving deploy gets its endpoint ready state.
    Prints target, state, URL, deployed version, and git provenance — with a
    drift line comparing the deployed commit to local HEAD when run inside a
    git repo.

    NAME is a three-part UC name (``catalog.schema.model``); when omitted, the
    current project's UC name resolves the same way ``apx-agent doctor``'s
    deploy-provenance check does.

    When the local project declares ``sub_agents``, a sub-agents section
    reports each declared peer's agent-card reachability (issue #445) —
    informational only, it never changes the exit code.

    Exit code: 0 when healthy; 1 when the deployed target exists but is not
    healthy (app not RUNNING, /readyz failed, endpoint not ready) or the
    target / UC could not be reached.
    """
    from ._apps_registry import (
        APP_NAME_TAG,
        GIT_DIRTY_TAG,
        GIT_SHA_TAG,
        SERVING_TAG,
        _uc_registry_context,
        tag_value,
    )

    resolved = uc_name or _resolve_project_uc_name(Path.cwd())
    if resolved is None:
        raise click.ClickException(
            "No agent to check: pass a three-part UC name "
            "(apx-agent agents status catalog.schema.model), or run inside an "
            "apx project with registered_model in [tool.apx.deploy] (or a "
            "databricks.yml Apps bundle + non-placeholder catalog/schema)."
        )

    # 1. What's deployed, per the UC version ledger.
    try:
        from mlflow.tracking import MlflowClient
        with _uc_registry_context():
            client = MlflowClient()
            versions = client.search_model_versions(f"name='{resolved}'")
            latest_summary = (
                max(versions, key=lambda v: int(v.version)) if versions else None
            )
            version = str(latest_summary.version) if latest_summary else None
            latest = (
                client.get_model_version(resolved, version) if version else None
            )
            registered = client.get_registered_model(resolved) if version else None
    except Exception as exc:
        raise click.ClickException(
            f"could not reach Unity Catalog for {resolved!r}: {exc}"
        ) from exc
    if not versions or latest is None or registered is None or version is None:
        raise click.ClickException(
            f"nothing deployed under {resolved!r} — no registered versions. "
            "Deploy with `apx-agent agents deploy` first."
        )
    registered_tags = getattr(registered, "tags", {}) or {}
    version_tags = getattr(latest, "tags", {}) or {}
    tags: dict[str, str] = dict(registered_tags)
    ws, cfg = _connect_workspace(profile)
    tags.update(dict(version_tags))  # version tags win

    # 2. Probe the live target.
    target = "apps" if tag_value(tags, SERVING_TAG) == "apps" else "model-serving"
    readyz: bool | None = None
    readyz_detail: str | None = None
    if target == "apps":
        name = tag_value(tags, APP_NAME_TAG)
        if not name:
            raise click.ClickException(
                f"{resolved} version {version} is an Apps deploy but records "
                f"no {APP_NAME_TAG} tag — cannot locate the App. Re-deploy, or "
                "re-stamp tags with `apx-agent agents adopt --app <name>`."
            )
        try:
            app = ws.apps.get(name)
        except Exception as exc:
            raise click.ClickException(f"could not reach app {name!r}: {exc}") from exc
        raw_state = getattr(getattr(app, "app_status", None), "state", None)
        state = (
            str(getattr(raw_state, "value", raw_state))
            if raw_state is not None else "UNKNOWN"
        )
        url = getattr(app, "url", None)
        if url:
            # Fewer attempts than the deploy gate: status should be snappy —
            # the app has been up for a while (or plainly isn't).
            result = _check_readyz(url, profile=profile, attempts=2, delay_s=2.0)
            readyz = result.is_ready
            if not result.is_ready:
                readyz_detail = str(result.checks)
        healthy = state == "RUNNING" and readyz is True
    else:
        name = tag_value(tags, "apx.agent.model")
        if not name:
            raise click.ClickException(
                f"{resolved} version {version} records no apx.agent.model tag "
                "— cannot locate its serving endpoint. Re-deploy with this "
                "apx-agent version to stamp it."
            )
        try:
            endpoint = ws.serving_endpoints.get(name)
        except Exception as exc:
            raise click.ClickException(
                f"could not reach serving endpoint {name!r}: {exc}"
            ) from exc
        ready = getattr(getattr(endpoint, "state", None), "ready", None)
        state = (
            str(getattr(ready, "value", ready)) if ready is not None else "UNKNOWN"
        )
        url = (
            f"{cfg.host.rstrip('/')}/serving-endpoints/{name}/invocations"
            if cfg.host else None
        )
        # ponytail: endpoint state + version is the ceiling for this iteration
        # — no smoke invocation; state.ready already answers "is it up".
        healthy = state == "READY"

    # 3. Provenance + drift vs local HEAD (issue #403 tags).
    git_sha = tag_value(tags, GIT_SHA_TAG)
    dirty = tag_value(tags, GIT_DIRTY_TAG) == "true"
    local_sha = _git_head_sha(Path.cwd())
    drift: str | None = None  # None: not a git repo, or no recorded provenance
    drift_line: str | None = None
    if git_sha and local_sha:
        if git_sha == local_sha:
            drift = "match"
            drift_line = (
                f"none — deployed commit matches local HEAD ({local_sha[:12]})"
            )
        else:
            drift = "drift"
            drift_line = (
                f"deployed {git_sha[:12]} != local HEAD {local_sha[:12]} "
                "— re-deploy to ship HEAD"
            )

    # 4. Local project sub-agents (issue #445): probe each declared peer's
    #    agent card. Informational — never changes `healthy` or the exit
    #    code (a down peer degrades the orchestrator, it doesn't kill it).
    sub_probes = _probe_local_sub_agents(Path.cwd())

    if fmt == "json":
        click.echo(json.dumps({
            "uc_name": resolved,
            "target": target,
            "name": name,
            "state": state,
            "url": url,
            "version": version,
            "git_sha": git_sha,
            "git_dirty": dirty if git_sha else None,
            "local_sha": local_sha,
            "drift": drift,
            "readyz": readyz,
            "sub_agents": [p.as_dict() for p in sub_probes],
            "healthy": healthy,
        }, indent=2))
    else:
        rows = [
            ("AGENT", resolved),
            ("TARGET", target),
            ("APP" if target == "apps" else "ENDPOINT", name),
            ("STATE", state),
        ]
        if target == "apps":
            if readyz is True:
                rows.append(("READYZ", "ready"))
            elif readyz is False:
                rows.append(("READYZ", f"failed — {readyz_detail}"))
            else:
                rows.append(("READYZ", "not probed (app has no URL)"))
        rows.append(("URL", url if url else "-"))
        rows.append(("VERSION", version))
        if git_sha:
            sha_display = f"{git_sha[:12]} (dirty tree)" if dirty else git_sha[:12]
        else:
            sha_display = "(none recorded — deployed before provenance stamping)"
        rows.append(("GIT SHA", sha_display))
        if drift_line:
            rows.append(("DRIFT", drift_line))
        rows.append(("HEALTHY", "yes" if healthy else "no"))
        width = max(len(key) for key, _ in rows)
        for key, value in rows:
            click.echo(f"{key:<{width}}  {value}")
        if sub_probes:
            click.echo(f"\nSub-agents ({len(sub_probes)}):")
            for p in sub_probes:
                if p.reachable:
                    detail = f"reachable ({p.name})" if p.name else "reachable"
                else:
                    detail = f"unreachable ({p.error})"
                click.echo(f"  {p.url}  {detail}")

    if not healthy:
        raise click.exceptions.Exit(1)


# ---------------------------------------------------------------------------
# agents register — single-agent UC manifest backfill (issue #418)
# ---------------------------------------------------------------------------


@agents.command("register")
@click.option("--module", default="agent:agent", help="Agent module spec.")
@click.option(
    "--uc-name", default=None,
    help="UC three-part name (catalog.schema.model) to register the manifest "
         "under. Overrides registered_model in [tool.apx.deploy] and the "
         "catalog/schema-composed default.",
)
@click.option(
    "--bundle-target", default="dev",
    help="DAB target recorded on the manifest's apx.apps.bundle_target tag. "
         "Default: dev.",
)
@click.option(
    "--yes", "-y", "assume_yes", is_flag=True,
    help="Skip the confirmation prompt.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure).")
def register_agent_cmd(
    module: str,
    uc_name: str | None,
    bundle_target: str,
    assume_yes: bool,
    profile: str | None,
    as_json: bool,
) -> None:
    """Backfill the UC version manifest for an already-live Apps deploy.

    Deploy-time registration is best-effort: when it fails, the App stays
    live but has NO ledger entry — invisible to `agents list` / topology /
    governance (issue #418). Run this from the project directory to register
    the manifest for one agent, without a workspace-wide `fleet backfill`.

    Resolves the app name and UC name exactly as `agents deploy --target
    apps` does, verifies the App actually exists in the workspace (refuses
    to ledger a nonexistent app), then registers the manifest with fresh
    git/lock provenance tags. Unlike the deploy-time step, a registration
    failure here IS fatal — a backfill has no green deploy to protect.
    """
    with _json_cli_errors(as_json):
        cwd = Path.cwd()
        config = _with_agent_settings(_read_apx_agent_config(), cwd, module=module)
        profile = profile or config.get("profile")
        if profile:
            # register_apps_manifest logs via ambient mlflow auth — make the
            # chosen profile the ambient one, like `uc publish` does.
            os.environ["DATABRICKS_CONFIG_PROFILE"] = profile

        app_name = _resolve_project_app_name(cwd)
        resolved_uc = _resolve_apps_uc_name(config, app_name, override=uc_name)
        if resolved_uc is None:
            raise click.ClickException(
                "no UC model name resolved. Set "
                "registered_model in [tool.apx.deploy] (or a non-placeholder "
                "catalog + schema) in pyproject.toml, or pass --uc-name."
            )
        model = config.get("model")
        if not model:
            raise click.ClickException(
                "no LLM model (model= on the agent) to log "
                f"{resolved_uc} with. Set a model first."
            )

        # Refuse to ledger an app that isn't actually deployed.
        ws, _cfg = _connect_workspace(profile)
        try:
            ws.apps.get(app_name)
        except Exception as exc:
            raise click.ClickException(
                f"app {app_name!r} not found in the workspace — refusing to "
                f"register a manifest for an app that isn't deployed: {exc}\n"
                "Deploy it first: apx-agent agents deploy --target apps"
            ) from exc

        if not assume_yes:
            click.echo("Will register a UC version manifest:")
            click.echo(f"  • app:       {app_name} (verified live)")
            click.echo(f"  • UC name:   {resolved_uc}")
            click.echo(f"  • DAB target: {bundle_target}")
            click.confirm("Proceed?", abort=True)

        agent = _load_finalized_agent(module)
        from ._apps_registry import register_apps_manifest
        try:
            _ensure_uc_registered_model_parent(
                resolved_uc, profile=profile, log=click.echo,
            )
            res = register_apps_manifest(
                agent,
                uc_name=resolved_uc,
                model=model,
                app_name=app_name,
                bundle_target=bundle_target,
                agent_name=config.get("name") or app_name,
                extra_version_tags=_provenance_version_tags(cwd),
                profile=profile,
            )
        except Exception as exc:
            raise click.ClickException(
                f"UC registration failed: {exc}"
            ) from exc

        if as_json:
            click.echo(json.dumps({
                "ok": True,
                "uc_name": res.uc_name,
                "version": res.version,
                "app_name": res.app_name,
                "bundle_target": bundle_target,
            }))
        else:
            click.echo(
                f"registered {res.uc_name} version {res.version} "
                f"(manifest for App {res.app_name}; not promoted to serving)"
            )


# ---------------------------------------------------------------------------
# agents delete — remove UC model + serving endpoint + Databricks App
# ---------------------------------------------------------------------------


def _registry_row_age(updated_at: Any) -> str:
    """Render a registry row's ``updated_at`` (epoch seconds) as an age.

    Registry rows carry when they were last advertised; surfacing that age in
    the dependents warning tells the operator whether a referencing row is
    live routing or a stale leftover (#446).
    """
    try:
        days = int((time.time() - float(updated_at)) // 86400)
    except (TypeError, ValueError):
        return "unknown age"
    if days <= 0:
        return "today"
    return f"{days}d ago"


@agents.command("delete")
@click.option(
    "--uc-name", required=True,
    help="Three-part UC name of the registered model (catalog.schema.model).",
)
@click.option(
    "--app", "app_name", default=None,
    help="Databricks App name to delete. Auto-detected from UC tags when omitted.",
)
@click.option(
    "--yes", "-y", "assume_yes", is_flag=True,
    help="Skip confirmation prompt.",
)
@click.option(
    "--purge", is_flag=True,
    help="Also delete the discoverable deploy leftovers: the auto-created "
         "MLflow experiment (/Users/<you>/<app>-<target>), any soaking "
         "canary App (<app>-canary-*), and the DAB workspace files "
         "(~/.bundle/<app>/<target>). Lakebase session tables are NEVER "
         "dropped — data deletion stays manual; a notice names them.",
)
@click.option("--registry-table", default=None,
              help="UC Delta agent registry table for the advertise-row cleanup. "
                   "Defaults to registry_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_registry.")
@click.option("--tools-table", default=None,
              help="UC Delta tools registry table for the advertise-row cleanup. "
                   "Defaults to tools_table in [tool.apx.deploy] or <workspace default catalog>.apx.agent_tools.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok/deleted/errors) instead of progress text.")
def delete_agent_cmd(
    uc_name: str,
    app_name: str | None,
    assume_yes: bool,
    purge: bool,
    registry_table: str | None,
    tools_table: str | None,
    profile: str | None,
    as_json: bool,
) -> None:
    """Delete a deployed agent — UC model registration and app.

    Removes:

    \b
      1. The registered model in Unity Catalog (--uc-name)
      2. The Databricks App (--app or auto-detected from UC tags)
      3. The agent's advertise-registry rows (agent registry + tools registry
         tables), when those tables exist — so discovery stops advertising
         a deleted agent

    Before the confirmation prompt, the advertise registry is also scanned
    (best-effort) for OTHER agents whose rows reference this one — deleting
    an agent that others route to is silent breakage, so any hits are listed
    with how stale their registry row is.

    With --purge, also removes what is discoverable from tags and naming
    conventions (best-effort, aggregated errors):

    \b
      4. The auto-created MLflow experiment — the apx.mlflow.experiment_id
         tag when recorded, else /Users/<you>/<app>-<target>
      5. Any soaking canary App (<app>-canary-<version>)
      6. The DAB deploy root in the workspace (~/.bundle/<app>/<target>)

    Lakebase session-store tables are never dropped automatically — the
    command prints the tables to DROP instead. Anything --purge cannot
    derive with confidence is reported as "not removed: <reason>".

    Pass --yes to skip the interactive confirmation prompt.
    """
    def _out(msg: str) -> None:
        # Progress/notice text: routed to stderr under --json so stdout
        # carries only the final JSON object.
        click.echo(msg, err=as_json)

    ws, ws_cfg = _connect_workspace(profile)

    # Resolve the app from UC tags when not explicitly given.
    # --purge always needs the tags (bundle_target, experiment id).
    resolved_app = app_name
    uc_tags: dict[str, str] = {}
    if purge or not resolved_app:
        try:
            model = ws.registered_models.get(uc_name)
            uc_tags = {t.key: t.value for t in (getattr(model, "tags", None) or [])}
        except Exception:
            pass
    from ._apps_registry import tag_value
    if not resolved_app:
        resolved_app = tag_value(uc_tags, "apx.apps.app_name")

    # Advertise-registry cleanup + dependents scan (#446). Best-effort: only
    # attempted when the registry tables affirmatively exist — an agent that
    # was never advertised has nothing to deregister.
    from apx_agent._publish import _slug, find_registry_dependents, remove_from_registry

    cfg = _read_apx_agent_config()

    # The registry keys rows on _slug(f"{name}_{host_short}") — mirror the
    # advertise-side derivation for the app name.
    host = getattr(ws_cfg, "host", None)
    host_short = host.replace("https://", "").split(".")[0] if isinstance(host, str) else ""
    victim_agent_ids = [_slug(f"{resolved_app}_{host_short}")] if resolved_app else []

    registry_ready = False
    if not victim_agent_ids:
        _out(
            "Notice: registry cleanup skipped (no app name to "
            "derive the agent's registry rows from)."
        )
    else:
        try:
            tables = _cli_registry_tables(ws, cfg, registry_table, tools_table)
            registry_table, tools_table = tables.agents, tables.tools
            registry_ready = (
                ws.tables.exists(registry_table).table_exists is True
                and ws.tables.exists(tools_table).table_exists is True
            )
        except Exception as exc:
            _out(
                f"Notice: registry cleanup skipped (could not check "
                f"{registry_table} / {tools_table}: {exc})"
            )
        else:
            if not registry_ready:
                _out(
                    f"Notice: registry cleanup skipped ({registry_table} / "
                    f"{tools_table} not found — nothing advertised)."
                )

    dependents: list[dict[str, Any]] = []
    if registry_ready:
        # registry_ready is only set once both tables resolved.
        assert registry_table is not None and tools_table is not None
        try:
            dependents = find_registry_dependents(
                agent_ids=victim_agent_ids,
                references=[n for n in (uc_name, resolved_app) if n],
                registry_table=registry_table, tools_table=tools_table, ws=ws,
            )
        except Exception as exc:
            click.echo(
                f"Notice: could not scan the registry for dependents: {exc}",
                err=True,
            )

    # --purge: enumerate the discoverable leftovers BEFORE the confirmation
    # prompt so the summary lists everything that will (and won't) go.
    purge_notices: list[str] = []
    experiment_id: str | None = None
    experiment_label: str | None = None
    canary_apps: list[str] = []
    bundle_path: str | None = None
    if purge:
        bundle_target = tag_value(uc_tags, "apx.apps.bundle_target") or "dev"
        user_name: str | None = None
        try:
            user_name = ws.current_user.me().user_name
        except Exception as exc:
            purge_notices.append(
                "not removed: MLflow experiment + bundle workspace files "
                f"(could not resolve current user: {exc})"
            )

        # a. MLflow experiment — explicit tag first, else the canonical path
        # deploy --auto-experiment creates (/Users/<you>/<app>-<target>).
        experiment_id = uc_tags.get("apx.mlflow.experiment_id")
        if experiment_id:
            experiment_label = (
                f"MLflow experiment id {experiment_id} "
                "(from apx.mlflow.experiment_id tag)"
            )
        elif user_name and resolved_app:
            exp_path = f"/Users/{user_name}/{resolved_app}-{bundle_target}"
            try:
                got = ws.experiments.get_by_name(exp_path)
                experiment_id = getattr(
                    getattr(got, "experiment", None), "experiment_id", None,
                )
            except Exception:
                experiment_id = None
            if experiment_id:
                experiment_label = f"MLflow experiment: {exp_path} (id {experiment_id})"
            else:
                purge_notices.append(
                    f"not removed: MLflow experiment (nothing at {exp_path})"
                )
        elif user_name:
            purge_notices.append(
                "not removed: MLflow experiment (no App name to derive "
                "/Users/<you>/<app>-<target> from)"
            )

        # b. Soaking canary Apps — canary deploy names them
        # <app>-canary-<version> (see _canary_apps.canary_app_name).
        if resolved_app:
            prefix = f"{resolved_app}-canary-"
            try:
                canary_apps = sorted(
                    a.name for a in ws.apps.list()
                    if a.name and a.name.startswith(prefix)
                )
            except Exception as exc:
                purge_notices.append(
                    f"not removed: canary Apps (could not list Apps: {exc})"
                )
        else:
            purge_notices.append(
                "not removed: canary Apps (no App name to derive "
                "<app>-canary-* from)"
            )

        # c. DAB workspace files — scaffolded bundles set bundle.name to the
        # app name, so the deploy root is ~/.bundle/<app>/<target>. Only
        # delete when that exact path exists in the workspace.
        if user_name and resolved_app:
            candidate = f"/Users/{user_name}/.bundle/{resolved_app}/{bundle_target}"
            try:
                ws.workspace.get_status(candidate)
                bundle_path = candidate
            except Exception:
                purge_notices.append(
                    f"not removed: bundle workspace files (nothing at {candidate})"
                )
        elif user_name:
            purge_notices.append(
                "not removed: bundle workspace files (no App name to derive "
                "~/.bundle/<app>/<target> from)"
            )

        # d. Lakebase session tables — data deletion stays manual by design;
        # never drop tables, just say what to drop. (# ponytail)
        db_hint = (
            re.sub(r"[^a-z0-9_]", "_", resolved_app.lower()).strip("_")
            if resolved_app else "<app-slug>"
        )
        purge_notices.append(
            "not removed: Lakebase session tables (data deletion stays "
            "manual) — if the scaffold session store was used, run "
            "DROP TABLE apx_conversations, apx_conversation_items in "
            f"Lakebase database {db_hint!r} yourself."
        )

    # Build a summary of what will be deleted for the confirmation prompt.
    to_delete: list[str] = [f"  • UC registered model: {uc_name}"]
    if resolved_app:
        to_delete.append(f"  • Databricks App: {resolved_app} (including its owned native Runtime Store)")
    if experiment_label:
        to_delete.append(f"  • {experiment_label}")
    for capp in canary_apps:
        to_delete.append(f"  • Canary App: {capp} (including its owned native Runtime Store)")
    if bundle_path:
        to_delete.append(f"  • Bundle workspace files: {bundle_path}")
    if registry_ready:
        to_delete.append(
            f"  • Advertise-registry rows in {registry_table} + {tools_table} "
            f"(agent_id: {', '.join(victim_agent_ids)})"
        )

    for notice in purge_notices:
        _out(notice)

    # Dependents warning — deleting an agent that others route to is silent
    # breakage, so surface it (with row staleness) before asking to proceed.
    if dependents:
        seen: dict[tuple[str, str], float | None] = {}
        for dep in dependents:
            key = (str(dep["agent"] or "(unknown agent)"), str(dep["via"] or "(unknown reference)"))
            seen.setdefault(key, dep["updated_at"])
        n_agents = len({agent for agent, _ in seen})
        _out(
            f"Warning: {n_agents} other agent(s) reference this one — "
            "deleting it will break their routing:"
        )
        for (agent, via), updated_at in sorted(seen.items()):
            _out(
                f"  • {agent} (via {via}, last advertised "
                f"{_registry_row_age(updated_at)})"
            )

    if not assume_yes:
        _out("This will permanently delete:")
        for line in to_delete:
            _out(line)
        click.confirm("Proceed?", abort=True)

    errors: list[str] = []
    deleted: list[str] = []

    # Keep the App's identity and registry/model records available for retries
    # until its SDK-owned Runtime Store cleanup has succeeded.
    from ._agentbricks_deploy import cleanup_app_runtime

    app_victims = [(resolved_app, "app")] if resolved_app else []
    app_victims.extend((name, "canary_app") for name in canary_apps if name != resolved_app)
    for name, label in app_victims:
        try:
            if cleanup_app_runtime(ws, name):
                ws.apps.delete(name)
            deleted.append(f"{label}:{name}")
            _out(f"Deleted {label}: {name}")
        except Exception:
            message = f"App {name!r} teardown failed; remaining resources retained. Resolve App access or Runtime Store cleanup and retry."
            if as_json:
                click.echo(json.dumps({"ok": False, "deleted": deleted, "errors": [message]}))
                raise click.exceptions.Exit(1)
            raise click.ClickException(message) from None

    # 1. Delete the registered model (all versions).
    try:
        ws.registered_models.delete(uc_name)
        deleted.append(f"uc_model:{uc_name}")
        _out(f"Deleted UC model: {uc_name}")
    except Exception as exc:
        errors.append(f"UC model {uc_name!r}: {exc}")
        click.echo(f"Warning: could not delete UC model {uc_name!r}: {exc}", err=True)

    # 2. Remove the advertise-registry rows (best-effort, aggregated) so
    # discovery stops advertising the deleted agent (#446).
    if registry_ready:
        # registry_ready is only set once both tables resolved.
        assert registry_table is not None and tools_table is not None
        for victim_id in victim_agent_ids:
            try:
                remove_from_registry(
                    agent_id=victim_id,
                    registry_table=registry_table, tools_table=tools_table, ws=ws,
                )
                deleted.append(f"registry_rows:{victim_id}")
                _out(f"Removed advertise-registry rows for agent_id: {victim_id}")
            except Exception as exc:
                errors.append(f"registry rows {victim_id!r}: {exc}")
                click.echo(
                    f"Warning: could not remove registry rows for {victim_id!r}: {exc}",
                    err=True,
                )

    # 3. --purge extras (lists/ids are only populated when --purge was passed).
    if experiment_id:
        try:
            ws.experiments.delete_experiment(experiment_id)
            deleted.append(f"experiment:{experiment_id}")
            _out(f"Deleted MLflow experiment: {experiment_id}")
        except Exception as exc:
            errors.append(f"experiment {experiment_id!r}: {exc}")
            click.echo(
                f"Warning: could not delete experiment {experiment_id!r}: {exc}",
                err=True,
            )

    if bundle_path:
        try:
            ws.workspace.delete(bundle_path, recursive=True)
            deleted.append(f"bundle_files:{bundle_path}")
            _out(f"Deleted bundle workspace files: {bundle_path}")
        except Exception as exc:
            errors.append(f"bundle files {bundle_path!r}: {exc}")
            click.echo(
                f"Warning: could not delete bundle files {bundle_path!r}: {exc}",
                err=True,
            )

    if as_json:
        click.echo(json.dumps({"ok": not errors, "deleted": deleted, "errors": errors}))
        if errors:
            raise click.exceptions.Exit(1)
        return

    if errors:
        raise click.ClickException(
            f"{len(errors)} deletion(s) failed (see warnings above). "
            "Resources may need manual cleanup in the workspace UI."
        )


@uc.command("catalogs")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def list_catalogs_cmd(fmt: str, profile: str | None) -> None:
    """List Unity Catalog catalogs accessible in this workspace."""
    ws = _require_sdk(profile)
    catalogs = _ws_list_catalogs(ws)

    if fmt == "json":
        click.echo(json.dumps(catalogs))
        return

    if not catalogs:
        click.echo("No catalogs found.")
        click.echo("Check that Unity Catalog is enabled and you have USE CATALOG on at least one catalog.")
        click.echo("Run `apx-agent doctor` to verify workspace access.")
        return
    for name in catalogs:
        click.echo(name)


@uc.command("schemas")
@click.argument("catalog")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def list_schemas_cmd(catalog: str, fmt: str, profile: str | None) -> None:
    """List schemas in CATALOG."""
    ws = _require_sdk(profile)
    schemas = _ws_list_schemas(ws, catalog)

    if fmt == "json":
        click.echo(json.dumps(schemas))
        return

    if not schemas:
        click.echo(f"No schemas found in {catalog}.")
        click.echo(f"Check that you have USE SCHEMA on at least one schema in {catalog}.")
        return
    for name in schemas:
        click.echo(name)


@uc.command("tables")
@click.argument("catalog")
@click.argument("schema")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def list_tables_cmd(catalog: str, schema: str, fmt: str, profile: str | None) -> None:
    """List tables in CATALOG.SCHEMA."""
    ws = _require_sdk(profile)
    tables = _ws_list_tables(ws, catalog, schema)

    if fmt == "json":
        rows = [
            {
                "name": getattr(t, "name", None),
                "full_name": getattr(t, "full_name", None),
                "table_type": str(getattr(t, "table_type", "")),
                "comment": getattr(t, "comment", None),
            }
            for t in tables
        ]
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    if not tables:
        click.echo(f"No tables found in {catalog}.{schema}.")
        click.echo(f"Check that you have SELECT on at least one table in {catalog}.{schema}.")
        return
    click.echo(f"{'TABLE':<40}  {'TYPE':<16}  COMMENT")
    for t in tables:
        name = getattr(t, "name", "-") or "-"
        ttype = str(getattr(t, "table_type", "")).replace("TableType.", "") or "-"
        comment = (getattr(t, "comment", None) or "")[:60]
        click.echo(f"{name:<40}  {ttype:<16}  {comment}")


@uc.command("tools")
@click.argument("catalog")
@click.argument("schema")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def list_tools_cmd(catalog: str, schema: str, fmt: str, profile: str | None) -> None:
    """List UC functions in CATALOG.SCHEMA (available as agent tools).

    These are the functions ``apx-agent uc publish`` registers and that
    DataAgent / CoworkerAgent can call when ``include_functions=True``.
    """
    ws = _require_sdk(profile)
    fns = _ws_list_functions(ws, catalog, schema)

    if fmt == "json":
        rows = [
            {
                "name": getattr(f, "name", None),
                "full_name": getattr(f, "full_name", None),
                "comment": getattr(f, "comment", None),
            }
            for f in fns
        ]
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    if not fns:
        click.echo(f"No UC functions found in {catalog}.{schema}.")
        click.echo("Publish tools from your agent with:  apx-agent uc publish")
        return
    click.echo(f"{'FUNCTION':<50}  COMMENT")
    for f in fns:
        name = getattr(f, "name", "-") or "-"
        comment = (getattr(f, "comment", None) or "")[:70]
        click.echo(f"{name:<50}  {comment}")


# ---------------------------------------------------------------------------
# tools — discovery across every governed tool kind (#1431)
# ---------------------------------------------------------------------------


@main.group(cls=_ApxGroup)
def tools() -> None:
    """Discover governed tools: UC functions, UC MCP services and Genie spaces."""


@tools.command("list")
@click.option("--catalog", default=None,
              help="Only UC tools in this catalog (Genie spaces are workspace-level and always listed).")
@click.option("--schema", "schema_name", default=None,
              help="Only UC tools in this schema; requires --catalog.")
@click.option("--kind", "kinds",
              type=click.Choice(["function", "mcp_service", "genie_space"]),
              multiple=True,
              help="Restrict to these kinds (repeatable; default: all).")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def tools_list_cmd(
    catalog: str | None,
    schema_name: str | None,
    kinds: tuple[str, ...],
    fmt: str,
    profile: str | None,
) -> None:
    """List governed tools with the caller's grants.

    Extends ``uc tools`` (UC functions only) to every kind the Tool Registry
    governs through Unity Gateway (#1431): Unity Catalog functions, Unity
    Catalog MCP services and Genie spaces. Read-only; a kind that refuses or
    is unavailable is reported with a distinct status while the other kinds
    still list.
    """
    if schema_name is not None and catalog is None:
        raise click.ClickException("--schema requires --catalog.")
    from dataclasses import asdict  # noqa: PLC0415

    from ._tools_list import ALL_KINDS, list_tools  # noqa: PLC0415

    ws = _require_sdk(profile)
    listing = list_tools(ws, catalog=catalog, schema=schema_name, kinds=kinds or ALL_KINDS)

    if fmt == "json":
        payload = {
            "tools": [asdict(e) for e in listing.tools],
            "statuses": [asdict(s) for s in listing.statuses],
        }
        click.echo(json.dumps(payload, indent=2))
        return

    if not listing.tools:
        click.echo("No governed tools found.")
    else:
        click.echo(f"{'KIND':<14}  {'NAME':<60}  {'GRANTS':<24}  DESCRIPTION")
        for entry in listing.tools:
            name = entry.name if entry.space_id is None else f"{entry.name} ({entry.space_id})"
            grants = ",".join(entry.grants) or "-"
            click.echo(f"{entry.kind:<14}  {name:<60}  {grants:<24}  {entry.description or ''}")
    for status in listing.statuses:
        if status.status != "ok":
            click.echo(f"{status.status}: {status.kind} — {status.detail}")


# ---------------------------------------------------------------------------
# uc validate — check UC grants needed before deploy
# ---------------------------------------------------------------------------


@uc.command("validate")
@click.option("--catalog", required=True, help="Catalog to validate.")
@click.option("--schema", required=True, help="Schema to validate.")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def uc_validate_cmd(catalog: str, schema: str, fmt: str, profile: str | None) -> None:
    """Check Unity Catalog permissions required to deploy an agent.

    Verifies the current user has:

    \b
      • USE CATALOG on CATALOG
      • USE SCHEMA on CATALOG.SCHEMA
      • SELECT on at least one table in CATALOG.SCHEMA (DataAgent reads)
      • CREATE MODEL on CATALOG.SCHEMA (the Apps manifest registers a model version)

    Exits non-zero if any required permission appears to be missing.
    """
    ws = _require_sdk(profile)

    checks: list[dict[str, Any]] = []

    def _check(name: str, fn: Any) -> bool:
        try:
            result = fn()
            ok = bool(result)
            checks.append({"check": name, "status": "ok" if ok else "missing", "detail": None})
            return ok
        except Exception as exc:
            checks.append({"check": name, "status": "error", "detail": str(exc)})
            return False

    # USE CATALOG — enumerate catalogs and see if ours appears.
    # _ws_list_catalogs returns plain strings; ws.catalogs.list() returns objects.
    _check(
        f"USE CATALOG on {catalog}",
        lambda: catalog.lower() in [s.lower() for s in (_ws_list_catalogs(ws) or [])],
    )

    # USE SCHEMA — enumerate schemas.
    # _ws_list_schemas returns plain strings.
    _check(
        f"USE SCHEMA on {catalog}.{schema}",
        lambda: schema.lower() in [s.lower() for s in (_ws_list_schemas(ws, catalog) or [])],
    )

    # SELECT on at least one table — listing tables requires SELECT.
    _check(
        f"SELECT on tables in {catalog}.{schema}",
        lambda: len(_ws_list_tables(ws, catalog, schema)) > 0,
    )

    # CREATE MODEL — try to list registered models in this schema.
    _check(
        f"CREATE MODEL / USE SCHEMA for model registration in {catalog}.{schema}",
        lambda: ws.registered_models.list(catalog_name=catalog, schema_name=schema) is not None,
    )

    missing = [c for c in checks if c["status"] != "ok"]

    if fmt == "json":
        click.echo(json.dumps({
            "catalog": catalog,
            "schema": schema,
            "checks": checks,
            "all_ok": not missing,
        }, indent=2))
        if missing:
            raise SystemExit(1)
        return

    all_ok = not missing
    for c in checks:
        icon = "✓" if c["status"] == "ok" else ("✗" if c["status"] == "missing" else "!")
        line = f"  [{icon}] {c['check']}"
        if c["detail"]:
            line += f"  ({c['detail'][:80]})"
        click.echo(line)

    if all_ok:
        click.echo(f"\nAll checks passed — {catalog}.{schema} is ready for deploy.")
    else:
        click.echo(
            f"\n{len(missing)} check(s) failed. "
            "Grant the missing privileges or re-run with --profile to use a different account.",
            err=True,
        )
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# export-traces
# ---------------------------------------------------------------------------


@traces.command("export")
@click.option("--experiment", default=None,
              help="MLflow experiment. Falls back to experiment in [tool.apx].")
@click.option("--table", "target_table", required=True,
              help="Three-part UC name (catalog.schema.table) for the destination Delta table.")
@click.option("--hours", default=24, type=int, help="Lookback window in hours.")
@click.option("--warehouse-id", default=None, help="SQL warehouse for the Delta writes.")
@click.option("--max-traces", default=1000, type=int, help="Max traces per export run.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def export_traces_cmd(
    experiment: str | None,
    target_table: str,
    hours: int,
    warehouse_id: str | None,
    max_traces: int,
    profile: str | None,
) -> None:
    """Export MLflow traces to a Delta table for analytics."""
    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if not effective_experiment:
        raise click.UsageError(
            "Pass --experiment NAME or set experiment in [tool.apx] in pyproject.toml."
        )

    from apx_agent import export_traces

    ws, _ = _connect_workspace(profile)
    result = export_traces(
        experiment_name=effective_experiment,
        target_table=target_table,
        ws=ws,
        lookback_hours=hours,
        warehouse_id=warehouse_id,
        max_traces=max_traces,
    )
    click.echo(
        f"Exported {result.rows_written}/{result.traces_pulled} traces "
        f"to {result.target_table} (skipped {result.skipped})."
    )


# ---------------------------------------------------------------------------
# uc topology
# ---------------------------------------------------------------------------


@uc.command()
@click.option("--catalog", default=None, help="Restrict to a UC catalog.")
@click.option("--schema", default=None, help="Restrict to a UC schema (requires --catalog).")
@click.option(
    "--format", "fmt", type=click.Choice(["mermaid", "graphviz"]),
    default="mermaid", help="Output format. Default: mermaid.",
)
@click.option("--output", "output_file", default=None,
              type=click.Path(dir_okay=False),
              help="Write the rendered diagram to FILE instead of stdout.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
def topology(
    catalog: str | None,
    schema: str | None,
    fmt: str,
    output_file: str | None,
    profile: str | None,
) -> None:
    """Render the multi-agent endpoint graph from UC tags."""
    if schema and not catalog:
        raise click.UsageError("--schema requires --catalog.")

    from apx_agent import discover_topology, render_topology

    ws, _ = _connect_workspace(profile)
    topo = discover_topology(ws, catalog=catalog, schema=schema)

    if not topo.nodes:
        scope = ""
        if catalog:
            scope = f" in {catalog}" + (f".{schema}" if schema else "")
        click.echo(f"No apx-tagged agents found{scope}.")
        click.echo("Agents appear here after `apx-agent agents deploy` writes apx.agent.* UC tags.")
        click.echo("Deploy one with:  apx-agent agents deploy")
        return

    text = render_topology(topo, format=cast("Literal['mermaid', 'graphviz']", fmt))

    if output_file:
        with open(output_file, "w") as f:
            f.write(text + "\n")
        click.echo(f"Wrote {len(topo.nodes)} nodes, {len(topo.edges)} edges to {output_file}",
                   err=True)
    else:
        click.echo(text)


# ---------------------------------------------------------------------------
# eval-chain
# ---------------------------------------------------------------------------


@eval_group.command("chain")
@click.argument("evalset", type=click.Path(exists=True, dir_okay=False))
@click.option("--module", default="agent:agent", help="Agent module spec.")
@click.option("--model", required=True, help="LLM endpoint for the supervisor.")
@click.option(
    "--experiment", required=True,
    help="MLflow experiment to log into + read traces from for chain correlation.",
)
@click.option("--user-token", default=None,
              help="Optional OBO token for user-scoped eval.")
def eval_chain_cmd(
    evalset: str,
    module: str,
    model: str,
    experiment: str,
    user_token: str | None,
) -> None:
    """Inspect sub-agent trace coverage; use run --fixtures for typed step checks."""
    agent = _load_finalized_agent(module)

    # Load the evalset same way apx-agent eval does
    data: Any
    path = Path(evalset)
    try:
        if path.suffix.lower() == ".jsonl":
            data = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        elif path.suffix.lower() == ".json":
            data = json.loads(path.read_text())
        else:
            data = evalset
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Failed to parse evalset {evalset}: {e}") from e

    from apx_agent import evaluate_chain

    report = evaluate_chain(
        agent,
        model=model,
        evalset=data,
        experiment=experiment,
        user_token=user_token,
    )

    click.echo(f"# chain-eval cases: {len(report.cases)}")
    if not report.cases:
        click.echo("  No cases ran. Check that the evalset file contains at least one row with a 'request' field.")
        return
    for case in report.cases:
        subs = ", ".join(case.sub_agents_invoked) if case.sub_agents_invoked else "-"
        tools = ", ".join(case.tool_calls) if case.tool_calls else "-"
        click.echo(f"\n  request: {case.request!r}")
        click.echo(f"  duration_ms: {case.duration_ms or '-'}")
        click.echo(f"  sub_agents: {subs}")
        click.echo(f"  tools:      {tools}")
    if report.sub_agent_coverage:
        click.echo("\n# sub-agent coverage")
        for sub, count in sorted(
            report.sub_agent_coverage.items(), key=lambda kv: -kv[1],
        ):
            click.echo(f"  {sub}: {count}")


# ---------------------------------------------------------------------------
# eval report — compare eval runs across versions
# ---------------------------------------------------------------------------


@eval_group.command("report")
@click.option("--experiment", default=None,
              help="MLflow experiment name. Falls back to experiment in [tool.apx].")
@click.option("--versions", "n_versions", default=5, type=int,
              help="Number of most-recent eval runs to compare. Default 5.")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def eval_report_cmd(
    experiment: str | None,
    n_versions: int,
    fmt: str,
) -> None:
    """Compare eval metrics across the most-recent eval runs in an experiment.

    Prints a table of run ID, start time, and key metrics (pass_rate, avg_latency_ms,
    token_count) so you can spot regressions across versions at a glance.

    Metrics are read from mlflow.search_runs — they match what ``apx-agent eval run``
    logs via Mosaic AI Agent Evaluation (``response/llm_judged/correctness/ratio`` and
    similar) and standard mlflow.log_metric calls.
    """
    try:
        import mlflow
    except ImportError as e:
        raise click.ClickException(
            "apx-agent eval report requires mlflow. Install with: uv add 'apx-agent[eval]'"
        ) from e

    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if not effective_experiment:
        raise click.UsageError(
            "Pass --experiment NAME or set experiment in [tool.apx] in pyproject.toml."
        )

    try:
        exp = mlflow.get_experiment_by_name(effective_experiment)
    except Exception as e:
        raise click.ClickException(f"Could not find experiment {effective_experiment!r}: {e}") from e
    if exp is None:
        raise click.ClickException(f"Experiment {effective_experiment!r} not found.")

    # Candidate metric keys from Mosaic AI Agent Evaluation and apx-agent eval.
    _METRIC_CANDIDATES = [
        "response/llm_judged/correctness/ratio",
        "response/llm_judged/relevance/ratio",
        "response/llm_judged/safety/ratio",
        "pass_rate",
        "latency_ms",
        "avg_latency_ms",
    ]

    try:
        runs_df = mlflow.search_runs(  # type: ignore[attr-defined]
            experiment_ids=[exp.experiment_id],
            order_by=["start_time DESC"],
            max_results=n_versions,
        )
    except Exception as e:
        raise click.ClickException(f"mlflow.search_runs failed: {e}") from e

    # Normalise: search_runs returns a DataFrame or list depending on version.
    if hasattr(runs_df, "to_dict"):
        records: list[dict[str, Any]] = runs_df.to_dict(orient="records")  # type: ignore[union-attr]
    else:
        records = [
            {
                "run_id": getattr(r, "info", r).run_id if hasattr(r, "info") else r.get("run_id"),
                "start_time": getattr(r, "info", r).start_time if hasattr(r, "info") else r.get("start_time"),
                **{f"metrics.{k}": v for k, v in (getattr(getattr(r, "data", None), "metrics", None) or {}).items()},
            }
            for r in cast("list[Any]", runs_df or [])
        ]

    if not records:
        click.echo(f"No eval runs found in experiment {effective_experiment!r}.")
        click.echo("Run eval first:  apx-agent eval run EVALSET.jsonl --model <endpoint>")
        return

    rows: list[dict[str, Any]] = []
    for rec in records:
        run_id = rec.get("run_id") or "-"
        start_ts = rec.get("start_time")
        start_str = str(start_ts)[:19] if start_ts else "-"
        metrics: dict[str, Any] = {}
        for candidate in _METRIC_CANDIDATES:
            col = f"metrics.{candidate}"
            val = rec.get(col)
            if val is not None:
                metrics[candidate] = round(float(val), 4)
        rows.append({"run_id": run_id, "start_time": start_str, "metrics": metrics})

    if fmt == "json":
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    # Discover which metric columns are non-empty.
    present_metrics: list[str] = [
        m for m in _METRIC_CANDIDATES
        if any(r["metrics"].get(m) is not None for r in rows)
    ]

    header = f"{'RUN_ID':<32}  {'START_TIME':<20}"
    for m in present_metrics:
        short = m.split("/")[-1][:16]
        header += f"  {short:>16}"
    click.echo(f"# eval report: {effective_experiment} (last {len(rows)} runs)")
    click.echo(header)
    for r in rows:
        line = f"{r['run_id'][:32]:<32}  {r['start_time']:<20}"
        for m in present_metrics:
            v = r["metrics"].get(m)
            line += f"  {(str(round(v, 4)) if v is not None else '-'):>16}"
        click.echo(line)

    if not present_metrics:
        click.echo(
            "\n(No standard eval metrics found. "
            "Run apx-agent eval run ... to populate metrics.)"
        )


# ---------------------------------------------------------------------------
# canary — multi-version traffic split helpers
# ---------------------------------------------------------------------------


def _apps_deploy_prod_at_commit(
    *,
    cwd: Path,
    uc_name: str,
    prod_app_name: str,
    profile: str | None,
    prod_target: str,
    expected_sha: str,
    prev_prod_version: str | None,
    as_json: bool = False,
    log: Any,
) -> str | None:
    """Shared gate-don't-mutate prod deploy for ``promote`` and ``rollback``.

    Verifies the working tree is at ``expected_sha`` and clean (never checks
    out), deploys prod via the shared faithful path (readyz is the gate-OUT,
    register_uc mints a new prod manifest version tagged role=prod + the SHA),
    then points the ``@prod`` alias at the new version. Returns the new version,
    or None if it couldn't be resolved. Raises ``click.ClickException`` on a
    gate failure or a failed/unhealthy prod deploy (alias left untouched).

    ``as_json`` routes the nested deploy's stdout (its final app-URL echo) to
    stderr so the caller's ``--json`` contract — exactly one JSON object on
    stdout — holds (issue #417).
    """
    from apx_agent import get_latest_prod_version, set_prod_alias_version

    head = _git_head_sha(cwd)
    if head is None:
        raise click.ClickException(
            "cwd is not a git repo; cannot verify the commit before deploy."
        )
    if head != expected_sha:
        raise click.ClickException(
            f"Your working tree is at {head[:12]}, but the target commit is "
            f"{expected_sha[:12]}. To ship exactly it:\n"
            f"    git checkout {expected_sha}\n"
            "then re-run. (this never changes your working tree.)"
        )
    if _git_is_dirty(cwd):
        raise click.ClickException(
            "Working tree has uncommitted changes — prod would not ship exactly "
            f"{expected_sha[:12]}. Commit or stash them, then re-run."
        )

    try:
        with (contextlib.redirect_stdout(sys.stderr) if as_json
              else contextlib.nullcontext()):
            _deploy_apps_impl(
                cwd=cwd, module="agent:agent", profile=profile,
                bundle_target=prod_target, no_run=False, auto_update_yml=False,
                auto_build_wheel=True, auto_experiment=True, vars=(),
                json_output=False, readyz_gate=True, register_uc=True, uc_name=uc_name,
                app_name_override=prod_app_name,
                extra_version_tags={"apx.apps.role": "prod", "apx.apps.git_sha": expected_sha},
                log=log,
            )
    except Exception as e:
        hint = (
            f" Last good prod version was {prev_prod_version}; to recover: "
            "git checkout <its commit> && apx canary rollback --target apps "
            "--to-version <prev>." if prev_prod_version else ""
        )
        raise click.ClickException(
            f"prod deploy/readyz gate failed: {type(e).__name__}: {e}. The @prod "
            f"alias was NOT moved.{hint}"
        ) from e

    # Only consider prod-tagged versions, so a swallowed manifest registration
    # can never point @prod at the canary version (get_latest_apps_version took
    # the max over ALL roles). Compare against the prior prod version to avoid
    # claiming a move when no new prod manifest was actually registered.
    new_version = get_latest_prod_version(uc_name, profile=profile)
    if new_version and new_version != prev_prod_version:
        try:
            set_prod_alias_version(uc_name, new_version, profile=profile)
            log(f"# @prod → version {new_version}")
        except Exception as e:
            log(f"# warning: couldn't move @prod alias (non-fatal): {e}")
    elif new_version:
        log(
            f"# @prod unchanged at version {new_version} — no new prod manifest "
            f"registered this deploy (app is live, but not version-tracked)."
        )
    else:
        log(
            "# warning: no prod manifest version found — @prod not moved "
            "(app is live, but not version-tracked)."
        )
    return new_version


@main.group(cls=_ApxGroup)
def fleet() -> None:
    """Workspace-scoped bulk operations across many apx-agents.

    Select a set of agents (by --catalog/--schema scope, --name glob,
    --where tag predicates, or explicit --uc-name) and act on them in bulk.
    Mutating commands are dry-run by default; pass --apply to execute.
    """


@fleet.command("list")
@_fleet_select_options
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def fleet_list_cmd(
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    profile: str | None,
    fmt: str,
) -> None:
    """Resolve a selection and print the matching agents (read-only)."""
    if schema and not catalog:
        raise click.UsageError("--schema requires --catalog.")
    ws = _require_sdk(profile)
    agents_ = _fleet_resolve(
        ws, catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
    )
    if fmt == "json":
        click.echo(json.dumps([
            {"agent_name": a.name, "uc_name": a.uc_name, "model": a.model,
             "app_name": a.app_name, "labels": a.labels}
            for a in agents_
        ], indent=2, default=str))
        return
    if not agents_:
        click.echo("No agents matched the selection.")
        return
    click.echo(f"{'AGENT':<24}  {'UC NAME':<40}  {'APP':<22}  LABELS")
    for a in agents_:
        labels = ",".join(f"{k}={v}" for k, v in sorted(a.labels.items())) or "-"
        click.echo(f"{(a.name or '-'):<24}  {a.uc_name:<40}  "
                   f"{(a.app_name or '-'):<22}  {labels}")


def _render_fleet_summary(
    outcomes: list[_fleet.AgentOutcome],
    apply: bool,
    fmt: str,
    dry_run_note: str | None = None,
) -> None:
    """Shared fleet tail: render outcomes, print, exit non-zero on failure."""
    from apx_agent import _fleet

    render = _fleet.render_summary_json if fmt == "json" else _fleet.render_summary
    rendered = render(outcomes, apply=apply)
    click.echo(rendered.text)
    if dry_run_note and not apply and fmt != "json":
        click.echo(dry_run_note)
    if rendered.exit_code:
        raise SystemExit(rendered.exit_code)


def _run_fleet_action(
    profile: str | None,
    *,
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    apply: bool,
    fmt: str,
    action: Callable[[Any], _fleet.AgentOutcome],
    fail_fast: bool = False,
) -> None:
    """Shared fleet orchestration for the selection-based fleet commands.

    Validates --schema/--catalog, connects and resolves the selection, handles
    the empty selection, runs `action` per agent (any exception becomes a
    `failed` outcome, optionally stopping at the first with `fail_fast`), and
    renders the summary with its non-zero exit code.
    """
    from apx_agent import _fleet

    if schema and not catalog:
        raise click.UsageError("--schema requires --catalog.")
    ws = _require_sdk(profile)
    agents_ = _fleet_resolve(
        ws, catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
    )
    if not agents_:
        if fmt == "json":
            click.echo(_fleet.render_summary_json([], apply=apply).text)
            return
        click.echo("No agents matched the selection.")
        return

    outcomes: list[_fleet.AgentOutcome] = []
    for a in agents_:
        try:
            outcomes.append(action(a))
        except Exception as e:  # continue + report
            outcomes.append(_fleet.AgentOutcome(a.uc_name, "failed", str(e)))
            if fail_fast:
                break
    _render_fleet_summary(outcomes, apply=apply, fmt=fmt)


@fleet.command("tag")
@_fleet_select_options
@click.option("--set", "set_pairs", multiple=True,
              help="Label to set: key=value (repeatable). Writes apx.label.<key>.")
@click.option("--remove", "remove_keys", multiple=True,
              help="Label key to remove (repeatable).")
@click.option("--apply", is_flag=True, help="Execute. Without it, dry-run.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def fleet_tag_cmd(
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    profile: str | None,
    set_pairs: tuple[str, ...],
    remove_keys: tuple[str, ...],
    apply: bool,
    fmt: str,
) -> None:
    """Set or remove user labels (apx.label.*) across the selection."""
    from apx_agent import _fleet

    if schema and not catalog:
        raise click.UsageError("--schema requires --catalog.")
    if not set_pairs and not remove_keys:
        raise click.UsageError("Pass at least one --set or --remove.")
    try:
        sets = _fleet.parse_where(list(set_pairs))
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    # Reject reserved namespaces before touching the workspace.
    for key in list(sets) + list(remove_keys):
        if _fleet.is_reserved(key):
            raise click.UsageError(
                f"Refusing to modify reserved system tag '{key}'. "
                "fleet tag only writes user labels (apx.label.*)."
            )

    from mlflow.tracking import MlflowClient
    client = MlflowClient() if apply else None

    def _tag_one(a: Any) -> _fleet.AgentOutcome:
        changes = [f"+{_fleet.to_label_key(k)}={v}" for k, v in sets.items()]
        changes += [f"-{_fleet.to_label_key(k)}" for k in remove_keys]
        if apply:
            assert client is not None
            for k, v in sets.items():
                client.set_registered_model_tag(a.uc_name, _fleet.to_label_key(k), v)
            for k in remove_keys:
                client.delete_registered_model_tag(a.uc_name, _fleet.to_label_key(k))
        return _fleet.AgentOutcome(a.uc_name, "ok", " ".join(changes))

    _run_fleet_action(
        profile,
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
        apply=apply, fmt=fmt, action=_tag_one,
    )


@fleet.command("backfill")
@click.option("--uc-name", "uc_names", multiple=True, required=True,
              help="Registered-model name to backfill (repeatable, required).")
@click.option("--name", "agent_name", default=None,
              help="apx.agent.name to stamp. Defaults to the model name.")
@click.option("--app", "app_name", default=None,
              help="Workspace App name to stamp as apx.apps.app_name.")
@click.option("--apply", is_flag=True, help="Execute. Without it, dry-run.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks config profile.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def fleet_backfill_cmd(
    uc_names: tuple[str, ...],
    agent_name: str | None,
    app_name: str | None,
    apply: bool,
    profile: str | None,
    fmt: str,
) -> None:
    """Stamp missing identity/discovery tags onto agents that predate tagging.

    Partial by design: stamps apx.agent.name, apx.serving, and (with --app)
    apx.apps.app_name. It cannot reconstruct apx.agent.tools/resources/metadata.
    """
    from apx_agent import _fleet
    from apx_agent._apps_registry import tag_value, uc_safe_tag_key

    from mlflow.tracking import MlflowClient
    client = MlflowClient()

    outcomes: list[_fleet.AgentOutcome] = []
    for uc in uc_names:
        try:
            existing = {t.key: t.value
                        for t in (getattr(client.get_registered_model(uc), "tags", None) or [])}
            want = {
                _fleet.NAME_TAG: agent_name or uc.split(".")[-1],
                "apx.serving": "apps",
            }
            if app_name:
                want[_fleet.APP_NAME_TAG] = app_name
            missing = {
                k: v for k, v in want.items()
                if tag_value(existing, k) != v
            }
            if not missing:
                outcomes.append(_fleet.AgentOutcome(uc, "skipped", "already tagged"))
                continue
            if apply:
                for k, v in missing.items():
                    client.set_registered_model_tag(uc, uc_safe_tag_key(k), v)
            detail = "stamp " + ",".join(sorted(missing))
            outcomes.append(_fleet.AgentOutcome(uc, "ok", detail))
        except Exception as e:
            outcomes.append(_fleet.AgentOutcome(uc, "failed", str(e)))

    _render_fleet_summary(
        outcomes, apply=apply, fmt=fmt,
        dry_run_note="Note: backfill cannot reconstruct tools/resources/metadata.",
    )


def _do_fleet_repoint(
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    profile: str | None,
    apply: bool,
    fail_fast: bool,
    fmt: str = "text",
) -> None:
    """Shared by `fleet repoint` and the deprecated `fleet redeploy` alias."""
    from apx_agent import _apps_registry, _fleet

    def _repoint_one(a: Any) -> _fleet.AgentOutcome:
        latest = _apps_registry.get_latest_prod_version(a.uc_name)
        current = _apps_registry.get_prod_alias_version(a.uc_name)
        if latest is None:
            return _fleet.AgentOutcome(
                a.uc_name, "skipped",
                "no prod-tagged versions (never prod-deployed)")
        if latest == current:
            return _fleet.AgentOutcome(a.uc_name, "skipped", f"already @{latest}")
        if apply:
            _apps_registry.set_prod_alias_version(a.uc_name, latest)
        return _fleet.AgentOutcome(a.uc_name, "ok", f"{current or '-'} -> {latest}")

    _run_fleet_action(
        profile,
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
        apply=apply, fmt=fmt, action=_repoint_one, fail_fast=fail_fast,
    )


@fleet.command("repoint")
@_fleet_select_options
@click.option("--apply", is_flag=True, help="Execute. Without it, dry-run.")
@click.option("--fail-fast", is_flag=True, help="Stop at the first failure.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def fleet_repoint_cmd(
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    profile: str | None,
    apply: bool,
    fail_fast: bool,
    fmt: str,
) -> None:
    """Move each selected agent's @prod UC alias to its latest prod version.

    This moves a pointer, nothing more: no wheel build, no bundle deploy, no
    app restart. Fleet has no access to per-agent source checkouts, so it
    cannot rebuild — use `apx-agent agents deploy` from an agent's project for
    an actual redeploy.

    "Latest" means the highest version carrying a prod manifest tag — never a
    canary. Mirrors the single-agent prod-promote path (see
    _apps_registry.get_latest_prod_version). Applies only to apps-target
    agents with prod-tagged versions; agents never prod-deployed are
    reported as skipped with the reason.
    """
    _do_fleet_repoint(
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names, profile=profile,
        apply=apply, fail_fast=fail_fast, fmt=fmt,
    )


@fleet.command("redeploy", hidden=True)
@_fleet_select_options
@click.option("--apply", is_flag=True, help="Execute. Without it, dry-run.")
@click.option("--fail-fast", is_flag=True, help="Stop at the first failure.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text", help="Output format.")
def fleet_redeploy_cmd(
    catalog: str | None,
    schema: str | None,
    name_glob: str | None,
    where_exprs: tuple[str, ...],
    uc_names: tuple[str, ...],
    profile: str | None,
    apply: bool,
    fail_fast: bool,
    fmt: str,
) -> None:
    """DEPRECATED — renamed to ``fleet repoint``. This alias still works."""
    click.echo(
        "# `fleet redeploy` is renamed to `fleet repoint` — this only moves the "
        "@prod alias, it does not rebuild or redeploy.",
        err=True,
    )
    _do_fleet_repoint(
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names, profile=profile,
        apply=apply, fail_fast=fail_fast, fmt=fmt,
    )


# ---------------------------------------------------------------------------
# label — judge-alignment labeling sessions
# ---------------------------------------------------------------------------

@main.group(cls=_ApxGroup)
def label() -> None:
    """Judge-alignment: create SME labeling sessions and align judges."""


def _label_one_agent(profile: str | None, **selectors: Any) -> Any:
    """Resolve exactly one apx agent or raise a UsageError."""
    ws = _require_sdk(profile)
    agents = _fleet_resolve(ws, **selectors)
    if len(agents) != 1:
        raise click.UsageError(
            f"selector resolved {len(agents)} agents; narrow it so exactly one matches "
            f"(use --uc-name catalog.schema.model)."
        )
    return agents[0]


def _label_mlflow_setup(profile: str | None) -> None:
    """Point MLflow + the Databricks labeling client at the workspace.

    The label commands run client-side; without this MLflow defaults to a
    local ./mlruns store and never reaches the workspace. We pin the config
    profile (so the databricks-agents review-app client authenticates to the
    same workspace the --profile flag selects) and set the databricks
    tracking URI that the labeling APIs read from ambient context.
    """
    import mlflow

    if profile:
        os.environ["DATABRICKS_CONFIG_PROFILE"] = profile
    mlflow.set_tracking_uri("databricks")


def _resolve_label_agent(
    profile: str | None,
    *,
    agent_name: str | None,
    experiment: str | None,
    need_name: bool,
    **selectors: Any,
) -> Any:
    """Resolve the target agent for a label command.

    Two ways to target an agent:
    - **Fleet selector** (--uc-name / --catalog / ...): resolves exactly one
      UC-registered agent and reads its tags. Works for Model-Serving agents.
    - **Explicit** (no selector + --experiment, plus --agent-name for `start`):
      targets an agent directly without fleet discovery. Required for
      Apps-deployed agents, which have no fleet-discoverable UC registered
      model. Returns a lightweight stand-in carrying just name + empty tags.
    """
    has_selector = any([
        selectors.get("catalog"), selectors.get("schema"),
        selectors.get("name_glob"), selectors.get("where_exprs"),
        selectors.get("uc_names"),
    ])
    if has_selector:
        return _label_one_agent(profile, **selectors)
    # explicit-target path
    if not experiment:
        hint = " with --agent-name <name>" if need_name else ""
        raise click.UsageError(
            f"provide a fleet selector (e.g. --uc-name catalog.schema.model) or "
            f"target the agent directly with --experiment <id>{hint}. "
            f"(Apps-deployed agents have no fleet-discoverable UC model, so use "
            f"the explicit form.)"
        )
    if need_name and not agent_name:
        raise click.UsageError(
            "--experiment without a selector also needs --agent-name <name>."
        )
    from types import SimpleNamespace
    return SimpleNamespace(name=(agent_name or ""), tags={})


@label.command("start")
@_fleet_select_options
@click.option("--judge", "judge_name", required=True, help="Registered judge (scorer) name.")
@click.option("--scale", default=None, help="Numeric judge scale, MIN-MAX (e.g. 1-5).")
@click.option("--options", "options_csv", default=None, help="Categorical judge options, comma-separated.")
@click.option("--experiment", "experiment", default=None, help="MLflow experiment id (overrides the agent tag; required when targeting an agent without a fleet selector).")
@click.option("--agent-name", "agent_name", default=None, help="Target an agent by name without a fleet selector (with --experiment). Use for Apps-deployed agents that aren't fleet-discoverable.")
@click.option("--assignee", "assignees", multiple=True, help="SME email (repeatable). Defaults to you.")
@click.option("--filter", "filter_string", default=None, help="MLflow trace filter_string.")
@click.option("--limit", default=None, type=int, help="Max traces to include.")
@click.option("--endpoint", default=None, help="Serving endpoint for the Review App agent.")
@click.option("--no-review-agent", "attach_agent", flag_value=False, default=True,
              help="Do not attach the agent to the Review App.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
def label_start_cmd(
    catalog: str | None, schema: str | None, name_glob: str | None,
    where_exprs: tuple[str, ...], uc_names: tuple[str, ...],
    profile: str | None,
    judge_name: str, scale: str | None, options_csv: str | None,
    experiment: str | None, agent_name: str | None,
    assignees: tuple[str, ...], filter_string: str | None,
    limit: int | None, endpoint: str | None, attach_agent: bool,
    fmt: str,
) -> None:
    """Create an SME labeling session for a deployed agent's judge."""
    from datetime import datetime, timezone
    from apx_agent import _labeling

    _label_mlflow_setup(profile)
    agent = _resolve_label_agent(
        profile, agent_name=agent_name, experiment=experiment, need_name=True,
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
    )
    try:
        eid = _labeling.resolve_experiment_id(explicit=experiment, agent_tags=agent.tags)
        result = _labeling.start_session(
            experiment_id=eid, agent_name=agent.name, judge_name=judge_name,
            scale=scale, options=(options_csv.split(",") if options_csv else None),
            assignees=list(assignees) or [],
            filter_string=filter_string, limit=limit, endpoint=endpoint,
            attach_agent=attach_agent, now=datetime.now(timezone.utc),
        )
    except _labeling.LabelingError as e:
        raise click.ClickException(str(e)) from e

    if fmt == "json":
        import json as _json
        click.echo(_json.dumps(result.__dict__))
    else:
        click.echo(f"Labeling session: {result.session_url}")
        click.echo(f"  run-id:  {result.run_id}   (pass to `label align --run`)")
        click.echo(f"  traces:  {result.trace_count}   schema/judge: {result.schema_name}")


@label.command("align")
@_fleet_select_options
@click.option("--judge", "judge_name", required=True, help="Registered judge (scorer) name.")
@click.option("--run", "run_id", required=True, help="Run id printed by `label start`.")
@click.option("--experiment", "experiment", default=None, help="MLflow experiment id (overrides the agent tag; pass it with no fleet selector to target an Apps-deployed agent directly).")
@click.option("--reflection-model", default="databricks:/databricks-claude-sonnet-4-6",
              help="Model used by MemAlign to distill guidelines.")
@click.option("--embedding-model", default="databricks:/databricks-gte-large-en",
              help="Embedding model for MemAlign retrieval.")
@click.option("--retrieval-k", default=5, type=int, help="Examples retrieved per evaluation.")
@click.option("--new-version", default=None, help="Register the aligned judge under a new name (preserve the original).")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
def label_align_cmd(
    catalog: str | None, schema: str | None, name_glob: str | None,
    where_exprs: tuple[str, ...], uc_names: tuple[str, ...],
    profile: str | None,
    judge_name: str, run_id: str, experiment: str | None,
    reflection_model: str, embedding_model: str, retrieval_k: int,
    new_version: str | None, fmt: str,
) -> None:
    """Align the judge from a finished labeling run (requires apx-agent[align])."""
    from apx_agent import _labeling

    _label_mlflow_setup(profile)
    agent = _resolve_label_agent(
        profile, agent_name=None, experiment=experiment, need_name=False,
        catalog=catalog, schema=schema, name_glob=name_glob,
        where_exprs=where_exprs, uc_names=uc_names,
    )
    try:
        eid = _labeling.resolve_experiment_id(explicit=experiment, agent_tags=agent.tags)
        result = _labeling.align_judge(
            experiment_id=eid, judge_name=judge_name, run_id=run_id,
            reflection_model=reflection_model, embedding_model=embedding_model,
            retrieval_k=retrieval_k, new_version=new_version,
        )
    except _labeling.LabelingError as e:
        raise click.ClickException(str(e)) from e

    if fmt == "json":
        import json as _json
        click.echo(_json.dumps(result.__dict__))
    else:
        click.echo(f"Aligned judge registered as: {result.registered_as}")
        for i, g in enumerate(result.guidelines, 1):
            click.echo(f"  {i}. {g}")


@main.group(cls=_ApxGroup)
def releases() -> None:
    """Native App deployment history and same-App packaged-source rollback.

    For Bundle UC manifest history/rebuilds, use ``canary history/rollback``.
    Cross-App promotion and immutable installed-runtime restore are unsupported.
    """


@releases.command("history")
@click.option("--app-name", required=True, help="Existing Databricks App name.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True, help="Emit one JSON result object.")
def releases_history(app_name: str, profile: str | None, as_json: bool) -> None:
    """List native deployment IDs, active identity, state, and snapshot paths.

    Reads platform metadata, not the Bundle UC ledger. Does not expose env values.
    """
    from databricks.sdk import WorkspaceClient
    from apx_agent._app_releases import list_app_releases

    with _json_cli_errors(as_json):
        try:
            workspace = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
            result = list_app_releases(workspace, app_name)
        except Exception:
            raise click.ClickException(
                "Could not read native App release history. Check authentication, "
                "App access, and native deployment status securely."
            ) from None
        if as_json:
            click.echo(json.dumps({"ok": True, **result}))
            return
        click.echo(f"# Native App releases: {result['app_name']}")
        click.echo(f"Active deployment: {result['active_deployment_id'] or '(none)'}")
        if not result["deployments"]:
            click.echo("No native App deployments recorded.")
        for deployment in result["deployments"]:
            click.echo(
                f"  {deployment['deployment_id']}  state={deployment['state'] or '?'}  "
                f"mode={deployment['mode'] or '?'}  active={deployment['active']}"
            )
            click.echo(f"    snapshot={deployment['snapshot_source_code_path'] or '(unavailable)'}")
        click.echo(
            "Platform metadata is not proof of runtime health. Snapshot rollback "
            "restores packaged source, not immutable installed dependencies."
        )


@releases.command("rollback")
@click.option("--app-name", required=True, help="Existing App to restore (same-App only).")
@click.option("--deployment-id", required=True, help="Exact successful SNAPSHOT deployment ID.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True, help="Emit one JSON result object.")
def releases_rollback(
    app_name: str, deployment_id: str, profile: str | None, as_json: bool,
) -> None:
    """Deploy an exact recorded packaged-source snapshot into the same App.

    This command authorizes deployment. Current App governance remains in effect;
    dependencies may reinstall. Cross-App promotion is unsupported.
    """
    from databricks.sdk import WorkspaceClient
    from apx_agent._app_releases import restore_app_release

    with _json_cli_errors(as_json):
        try:
            workspace = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
            result = restore_app_release(workspace, app_name, deployment_id)
        except Exception:
            raise click.ClickException(
                "Native App snapshot rollback failed or could not be verified active. "
                "Check authentication, App access, and native deployment status "
                "securely before retrying. Requires a successful same-App SNAPSHOT "
                "with a stable packaged-source path and no pending deployment."
            ) from None
        if as_json:
            click.echo(json.dumps({"ok": True, **result}))
            return
        click.echo(
            f"Restored App {result['app_name']} from deployment "
            f"{result['restored_from_deployment_id']}."
        )
        click.echo(f"Active deployment: {result['deployment_id']}")
        click.echo(f"  state={result['state']}  snapshot={result['snapshot_source_code_path']}")
        click.echo("Packaged source restored; installed runtime/dependencies are not immutable.")


@main.group(cls=_ApxGroup)
def canary() -> None:
    """Bundle Apps canary helpers and recorded UC manifest release ledger.

    Requires a responses_agent Bundle project. For native App snapshot history
    and same-App rollback, use ``releases history/rollback``.
    """


@canary.command("status")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("canary status"),
              default="apps",
              help="Deploy target. See docs/apps-canary-hotswap-design.md.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure).")
def canary_status(deploy_target: str, profile: str | None, as_json: bool) -> None:
    """Show recorded UC @prod/latest-canary versions and commits.

    This ledger does not probe the live App runtime or health.
    """
    with _json_cli_errors(as_json):
        _canary_status_impl(deploy_target=deploy_target, profile=profile, as_json=as_json)


def _canary_status_impl(*, deploy_target: str, profile: str | None, as_json: bool) -> None:
    """Body of ``canary status`` — see the command docstring."""

    # --target apps — read the UC ledger: which version is @prod, which is the
    # latest canary, and the commit each shipped.
    from apx_agent import (
        find_latest_canary_version,
        get_prod_alias_version,
        get_version_git_sha,
    )

    cwd = Path.cwd()
    doc = _read_databricks_yml(cwd)
    _, base_app_name = _resolve_app_name(doc)
    config = _read_apx_agent_config()
    uc_name = _resolve_apps_uc_name(config, base_app_name)
    if uc_name is None:
        raise click.UsageError(
            "status --target apps needs a UC model name; set "
            "registered_model in [tool.apx.deploy] (or a non-placeholder "
            "catalog + schema)."
        )

    if not as_json:
        click.echo(f"# canary status (apps): {uc_name}")
    prod_v = get_prod_alias_version(uc_name, profile=profile)
    prod_sha = get_version_git_sha(uc_name, prod_v, profile=profile) if prod_v else None
    canary = find_latest_canary_version(uc_name, profile=profile)

    if as_json:
        click.echo(json.dumps({
            "ok": True,
            "target": "apps",
            "uc_name": uc_name,
            "prod_version": prod_v,
            "prod_git_sha": prod_sha,
            "canary_version": canary.version if canary else None,
            "canary_git_sha": canary.git_sha if canary else None,
        }))
        return

    if prod_v:
        click.echo(f"  @prod  → version {prod_v}  (commit {(prod_sha or '?')[:12]})")
    else:
        click.echo("  @prod  → (unset — nothing promoted yet)")

    if canary:
        click.echo(
            f"  canary → version {canary.version}  "
            f"(commit {(canary.git_sha or '?')[:12]})"
        )
        if canary.git_sha and canary.git_sha != prod_sha:
            click.echo(f"           promote ships {canary.git_sha[:12]} to prod")
    else:
        click.echo("  canary → (none deployed)")


@canary.command("history")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit one JSON object (ok:false + error on failure).")
def canary_history(profile: str | None, as_json: bool) -> None:
    """Browse recorded Apps release metadata in Unity Catalog.

    This ledger is not proof of the live App's runtime or health.
    """
    from apx_agent._apps_registry import list_apps_releases

    with _json_cli_errors(as_json):
        doc = _read_databricks_yml(Path.cwd())
        _, base_app_name = _resolve_app_name(doc)
        uc_name = _resolve_apps_uc_name(_read_apx_agent_config(), base_app_name)
        if uc_name is None:
            raise click.UsageError(
                "history needs a UC model name; set registered_model in "
                "[tool.apx.deploy] (or a non-placeholder catalog + schema)."
            )
        try:
            releases = list_apps_releases(uc_name, profile=profile)
        except Exception as e:
            raise click.ClickException(f"Failed to read Apps release history: {e}") from e
        caveat = (
            "Recorded UC Apps ledger metadata, not proof of the live App's "
            "runtime or health. Promote/rollback rebuild from a recorded commit; "
            "they do not restore an immutable executable."
        )
        if as_json:
            click.echo(json.dumps({
                "ok": True, "target": "apps", "uc_name": uc_name,
                "releases": releases, "caveat": caveat,
            }))
            return
        click.echo(f"# Apps release history: {uc_name}")
        click.echo(caveat)
        if not releases:
            click.echo("No Apps releases recorded.")
            return
        for release in releases:
            aliases = ", ".join(f"@{alias}" for alias in release["aliases"]) or "-"
            click.echo(
                f"  version {release['version']}  {release['app_name'] or '?'}  "
                f"role={release['role'] or '?'}  aliases={aliases}"
            )
            click.echo(
                f"    commit={release['git_sha'] or '?'}  "
                f"target={release['bundle_target'] or '?'}  "
                f"dirty={release['git_dirty'] or '?'}  "
                f"lock_sha256={release['lock_sha256'] or '?'}"
            )


@canary.command("deploy")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("canary deploy"),
              default="apps",
              help="Deploy target: 'apps' writes a canary DAB target and deploys a "
                   "second App. See docs/apps-canary-hotswap-design.md.")
@click.option("--canary-version", default=None,
              help="Version label for the canary App (apps target only). "
                   "Sanitized into the DAB target name canary-<sanitized>.")
@click.option("--profile", default=None, help="Databricks CLI profile (apps target only).")
@click.option("--base-target", default="prod",
              help="Base DAB target to inherit from (apps target only). Default 'prod'.")
# Shared
@click.option("--traffic", "traffic_pct", default=10, type=int,
              help="Recorded as a hint only: Apps has no platform-level "
                   "traffic split. Default 10.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure; progress → stderr).")
def canary_deploy(deploy_target: str, traffic_pct: int, canary_version: str | None, profile: str | None, base_target: str, as_json: bool) -> None:
    """Add a new model version (or App) as a canary."""
    with _json_cli_errors(as_json):
        _canary_deploy_impl(deploy_target=deploy_target, traffic_pct=traffic_pct, canary_version=canary_version, profile=profile, base_target=base_target, as_json=as_json)


def _canary_deploy_impl(*, deploy_target: str, traffic_pct: int, canary_version: str | None, profile: str | None, base_target: str, as_json: bool) -> None:
    """Body of ``canary deploy`` — see the command docstring."""

    # --target apps
    if not canary_version:
        raise click.UsageError("--canary-version is required for --target apps.")
    # Flag hygiene (issue #413): Apps has no platform-level traffic split —
    # the value is recorded as a hint only, it routes nothing.
    if (click.get_current_context().get_parameter_source("traffic_pct")
            == click.core.ParameterSource.COMMANDLINE):
        click.echo(
            "# WARNING: --traffic is a recorded hint only for --target apps — "
            "Databricks Apps has no platform-level traffic split; clients hit "
            "whichever App URL they call.",
            err=True,
        )
    from apx_agent import deploy_canary_app

    cwd = Path.cwd()
    doc = _read_databricks_yml(cwd)
    bundle_key, base_app_name = _resolve_app_name(doc)

    def log(msg: str) -> None:
        click.echo(msg, err=True)

    # P1 provenance: capture the commit the canary is deployed from so its UC
    # manifest records it (apx.apps.git_sha). promote verifies prod ships the
    # same commit. Best-effort — None when cwd isn't a git repo.
    git_sha = _git_head_sha(cwd)
    if git_sha:
        log(f"# provenance: canary git SHA {git_sha[:12]}")
    else:
        log("# provenance: no git SHA captured (cwd not a git repo) — "
            "promote won't be able to verify the soaked commit")

    def _deploy_fn(*, bundle_target: str, app_name_override: str,
                   extra_version_tags: dict[str, str]) -> None:
        # Under --json the nested deploy's stdout (its final app-URL echo)
        # routes to stderr so stdout stays a single JSON object (issue #417).
        with (contextlib.redirect_stdout(sys.stderr) if as_json
              else contextlib.nullcontext()):
            _deploy_apps_impl(
                cwd=cwd,
                module="agent:agent",
                profile=profile,
                bundle_target=bundle_target,
                no_run=False,
                auto_update_yml=False,
                auto_build_wheel=True,
                auto_experiment=True,
                vars=(),
                json_output=False,
                readyz_gate=True,
                register_uc=True,
                uc_name=None,
                app_name_override=app_name_override,
                extra_version_tags=extra_version_tags,
                log=log,
            )

    cfg = deploy_canary_app(
        cwd=cwd,
        bundle_key=bundle_key,
        base_app_name=base_app_name,
        canary_version=canary_version,
        traffic_hint=traffic_pct,
        deploy_fn=_deploy_fn,
        base_target=base_target,
        git_sha=git_sha,
    )
    if as_json:
        click.echo(json.dumps({
            "ok": True,
            "target": "apps",
            "canary_app_name": cfg.canary_app_name,
            "prod_app_name": cfg.prod_app_name,
            "bundle_target": cfg.bundle_target,
            "canary_version": cfg.canary_version,
            "git_sha": git_sha,
        }))
        return
    click.echo(f"Canary App deployed: {cfg.canary_app_name}")
    click.echo(f"  prod App:   {cfg.prod_app_name}")
    click.echo("  soak via the full deploy path (validate->build->readyz->UC).")
    return


@canary.command("promote")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("canary promote"),
              default="apps",
              help="Deploy target. See docs/apps-canary-hotswap-design.md.")
@click.option("--canary-version", default=None,
              help="Canary version to promote (apps target only).")
@click.option("--profile", default=None, help="Databricks CLI profile (apps target only).")
@click.option("--prod-target", default="prod",
              help="Prod DAB target name (apps target only). Default 'prod'.")
@click.option("--keep-canary", is_flag=True,
              help="Don't tear down the canary App after promote (apps target only).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure; progress → stderr).")
def canary_promote(deploy_target: str, canary_version: str | None, profile: str | None, prod_target: str, keep_canary: bool, as_json: bool) -> None:
    """Re-deploy prod off the canary tree."""
    with _json_cli_errors(as_json):
        _canary_promote_impl(deploy_target=deploy_target, canary_version=canary_version, profile=profile, prod_target=prod_target, keep_canary=keep_canary, as_json=as_json)


def _canary_promote_impl(*, deploy_target: str, canary_version: str | None, profile: str | None, prod_target: str, keep_canary: bool, as_json: bool) -> None:
    """Body of ``canary promote`` — see the command docstring."""

    # --target apps — gate-don't-mutate promote (see
    # docs/engine-scope/apps-canary-hotswap-design.md, Section 3a).
    if not canary_version:
        raise click.UsageError(
            "--canary-version is required for --target apps (the deploy-time "
            "label, used to tear down the canary App after promote)."
        )
    from apx_agent import canary_app_name, find_latest_canary_version, get_prod_alias_version
    from apx_agent._canary_apps import _teardown_canary

    cwd = Path.cwd()
    doc = _read_databricks_yml(cwd)
    _, base_app_name = _resolve_app_name(doc)
    config = _read_apx_agent_config()
    uc_name = _resolve_apps_uc_name(config, base_app_name)
    if uc_name is None:
        raise click.UsageError(
            "promote needs the canary's UC manifest, but no UC model name "
            "resolves. Set registered_model in [tool.apx.deploy] (or a "
            "non-placeholder catalog + schema)."
        )

    # 1. Resolve the manifest of the App the requested label names, so promote
    #    ships THAT canary's commit — not whichever canary happens to be newest
    #    (a concurrent canary would otherwise be promoted and torn down under a
    #    different label).
    requested_app_name = canary_app_name(base_app_name, canary_version)
    canary = find_latest_canary_version(
        uc_name, app_name=requested_app_name, profile=profile,
    )
    if canary is None:
        raise click.ClickException(
            f"No canary manifest found for App {requested_app_name} under "
            f"{uc_name}. Deploy that canary first: apx canary deploy "
            f"--target apps --canary-version {canary_version}."
        )
    if not canary.git_sha:
        raise click.ClickException(
            "The canary has no recorded git SHA (deployed from a non-git tree), "
            "so promote can't verify prod ships the soaked commit. Re-deploy the "
            "canary from a git checkout."
        )

    # 2-5. Gate-IN (verify HEAD == soaked SHA + clean) → deploy prod via the
    #      shared faithful path (readyz gate-OUT + register_uc) → move @prod.
    def log(msg: str) -> None:
        click.echo(msg, err=True)

    prev_prod_version = get_prod_alias_version(uc_name, profile=profile)
    new_version = _apps_deploy_prod_at_commit(
        cwd=cwd, uc_name=uc_name, prod_app_name=base_app_name, profile=profile,
        prod_target=prod_target, expected_sha=canary.git_sha,
        prev_prod_version=prev_prod_version, as_json=as_json, log=log,
    )

    # 6. Teardown the canary (unless --keep-canary).
    removed = False
    if not keep_canary:
        try:
            removed = _teardown_canary(
                cwd=cwd, canary_version=canary_version,
                run_cmd=_run_databricks_cmd, profile=profile,
                base_app_name=base_app_name,
            )
        except Exception as e:
            click.echo(f"# warning: canary teardown failed (non-fatal): {e}", err=True)

    if as_json:
        click.echo(json.dumps({
            "ok": True,
            "target": "apps",
            "uc_name": uc_name,
            "app_name": base_app_name,
            "git_sha": canary.git_sha,
            "canary_version": canary_version,
            "prod_version": new_version,
            "previous_prod_version": prev_prod_version,
            "canary_removed": removed,
        }))
        return
    click.echo(f"Promoted canary (commit {canary.git_sha[:12]}) → prod App {base_app_name}.")
    click.echo(f"  canary target removed: {removed}")


@canary.command("rollback")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("canary rollback"),
              default="apps",
              help="Deploy target. See docs/apps-canary-hotswap-design.md.")
@click.option("--to-version", "to_version", default=None,
              help="UC manifest version to restore prod to (apps target only). "
                   "Its recorded apx.apps.git_sha is the commit prod will ship.")
@click.option("--profile", default=None, help="Databricks CLI profile (apps target only).")
@click.option("--prod-target", default="prod",
              help="Prod DAB target name (apps target only). Default 'prod'.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit a single JSON result object on stdout "
                   "(ok:false + error on failure; progress → stderr).")
def canary_rollback(deploy_target: str, to_version: str | None, profile: str | None, prod_target: str, as_json: bool) -> None:
    """Roll back to a prior version. Gate-don't-mutate for apps (verifies your
    tree is at the target version's commit before re-deploying prod)."""
    with _json_cli_errors(as_json):
        _canary_rollback_impl(deploy_target=deploy_target, to_version=to_version, profile=profile, prod_target=prod_target, as_json=as_json)


def _canary_rollback_impl(*, deploy_target: str, to_version: str | None, profile: str | None, prod_target: str, as_json: bool) -> None:
    """Body of ``canary rollback`` — see the command docstring."""

    # --target apps — gate-don't-mutate rollback: re-deploy prod from the commit
    # a recorded UC version shipped. Same safety as promote; no canary involved.
    if not to_version:
        raise click.UsageError(
            "--to-version is required for --target apps. Pass the UC manifest "
            "version to restore prod to (see `apx canary status --target apps` "
            "or the model's versions in Unity Catalog)."
        )
    from apx_agent import get_prod_alias_version, get_version_git_sha

    cwd = Path.cwd()
    doc = _read_databricks_yml(cwd)
    _, base_app_name = _resolve_app_name(doc)
    config = _read_apx_agent_config()
    uc_name = _resolve_apps_uc_name(config, base_app_name)
    if uc_name is None:
        raise click.UsageError(
            "rollback needs the UC manifest, but no UC model name resolves. "
            "Set registered_model in [tool.apx.deploy] (or a non-placeholder "
            "catalog + schema)."
        )

    target_sha = get_version_git_sha(uc_name, to_version, profile=profile)
    if not target_sha:
        raise click.ClickException(
            f"Version {to_version} of {uc_name} has no recorded apx.apps.git_sha, "
            "so rollback can't verify the commit. Pick a version deployed with "
            "provenance (P1+)."
        )

    def log(msg: str) -> None:
        click.echo(msg, err=True)

    prev_prod_version = get_prod_alias_version(uc_name, profile=profile)
    new_version = _apps_deploy_prod_at_commit(
        cwd=cwd, uc_name=uc_name, prod_app_name=base_app_name, profile=profile,
        prod_target=prod_target, expected_sha=target_sha,
        prev_prod_version=prev_prod_version, as_json=as_json, log=log,
    )
    if as_json:
        click.echo(json.dumps({
            "ok": True,
            "target": "apps",
            "uc_name": uc_name,
            "app_name": base_app_name,
            "to_version": to_version,
            "git_sha": target_sha,
            "prod_version": new_version,
            "previous_prod_version": prev_prod_version,
        }))
        return
    click.echo(
        f"Rolled back prod App {base_app_name} to the commit of version "
        f"{to_version} (commit {target_sha[:12]})."
    )


@canary.command("analyze")
@click.option("--target", "deploy_target",
              type=click.Choice(["model-serving", "apps"]),
              callback=_reject_model_serving("canary analyze"),
              default="apps",
              help="Deploy target. See docs/apps-canary-hotswap-design.md.")
@click.option("--canary-version", default=None,
              help="Canary version to compare against prod (apps target only). "
                   "Used to derive the canary App name.")
@click.option("--experiment", default=None,
              help="MLflow experiment to read traces from. Falls back to "
                   "experiment in [tool.apx] in pyproject.toml.")
@click.option("--hours", default=24, type=int, help="Lookback window. Default 24h.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def canary_analyze(
    deploy_target: str,
    canary_version: str | None,
    experiment: str | None,
    hours: int,
    profile: str | None,
    fmt: str,
) -> None:
    """Per-version requests / errors / latency from MLflow traces."""
    effective_experiment = experiment or _read_apx_agent_config().get("experiment")
    if not effective_experiment:
        raise click.UsageError(
            "Pass --experiment NAME or set experiment in [tool.apx] in pyproject.toml."
        )

    # --target apps
    if not canary_version:
        raise click.UsageError("--canary-version is required for --target apps.")
    from apx_agent import analyze_canary_app, canary_app_name

    cwd = Path.cwd()
    doc = _read_databricks_yml(cwd)
    _, base_app_name = _resolve_app_name(doc)
    canary_full_name = canary_app_name(base_app_name, canary_version)

    apps_report = analyze_canary_app(
        prod_app_name=base_app_name,
        canary_app_name=canary_full_name,
        experiment=effective_experiment,
        lookback_hours=hours,
    )

    if fmt == "json":
        click.echo(json.dumps({
            "prod_app_name": apps_report.prod_app_name,
            "canary_app_name": apps_report.canary_app_name,
            "lookback_hours": apps_report.lookback_hours,
            "apps": [
                {
                    "app_name": a.app_name,
                    "requests": a.requests,
                    "errors": a.errors,
                    "error_rate": a.error_rate,
                    "latency_p50_ms": a.latency_p50_ms,
                    "latency_p95_ms": a.latency_p95_ms,
                    "latency_avg_ms": a.latency_avg_ms,
                }
                for a in apps_report.apps
            ],
        }, indent=2, default=str))
        return

    click.echo(
        f"# canary analysis (apps): prod={apps_report.prod_app_name} "
        f"canary={apps_report.canary_app_name} "
        f"(last {apps_report.lookback_hours}h)"
    )
    total_requests = sum(a.requests for a in apps_report.apps)
    if total_requests == 0:
        click.echo(
            "No traces matched either App. Either no traffic in the window "
            "or the `apx.git_sha` / `apx.app.name` tags aren't on emitted "
            "traces (version tags require a #404+ re-deploy) — "
            "fall back to `databricks apps logs <name>` for unstructured logs."
        )
        return
    click.echo(f"{'APP / VERSION':<40}  {'REQUESTS':>9}  {'ERRORS':>7}  "
               f"{'ERR %':>6}  {'P50 ms':>7}  {'P95 ms':>7}  {'AVG ms':>7}")
    for a in apps_report.apps:
        err_pct = f"{a.error_rate * 100:.1f}" if a.requests else "-"
        avg = f"{a.latency_avg_ms:.0f}" if a.latency_avg_ms is not None else "-"
        p50 = str(a.latency_p50_ms) if a.latency_p50_ms is not None else "-"
        p95 = str(a.latency_p95_ms) if a.latency_p95_ms is not None else "-"
        click.echo(f"{a.app_name:<40}  {a.requests:>9}  {a.errors:>7}  "
                   f"{err_pct:>6}  {p50:>7}  {p95:>7}  {avg:>7}")
    best_latency = apps_report.best_by_latency()
    best_errors = apps_report.best_by_error_rate()
    if best_latency is not None:
        click.echo(f"\nBest P95 latency: {best_latency.app_name} ({best_latency.latency_p95_ms} ms)")
    if best_errors is not None:
        click.echo(f"Best error rate: {best_errors.app_name} ({best_errors.error_rate * 100:.2f}%)")


# ---------------------------------------------------------------------------
# governance — read-side compliance posture inspection
# ---------------------------------------------------------------------------


_ENV_VIOLATIONS_TABLE = "APX_GOVERNANCE_VIOLATIONS_TABLE"
_ENV_MCP_URL = "APX_GOVERNANCE_MCP_URL"
_ENV_STATUS_TOOL = "APX_GOVERNANCE_STATUS_TOOL"
_DEFAULT_STATUS_TOOL = "get_agent_compliance"


@main.group(cls=_ApxGroup)
def governance() -> None:
    """Inspect governance-monitoring compliance posture from the CLI.

    Reads the UC violations table and Guardrails MCP tools without
    needing to load the agent. Configure once via env vars:

      APX_GOVERNANCE_VIOLATIONS_TABLE=catalog.schema.runtime_violations
      APX_GOVERNANCE_MCP_URL=https://guardrails.example.com/mcp
      APX_GOVERNANCE_MCP_TOOL_NAME=evaluate_operation
      APX_GOVERNANCE_STATUS_TOOL=get_agent_compliance
    """


@governance.command("violations")
@click.option("--table", "violations_table", default=None,
              help=f"Three-part UC name of the governance violations table. "
                   f"Falls back to ${_ENV_VIOLATIONS_TABLE}.")
@click.option("--agent", "agent_name", default=None,
              help="Filter to violations for this agent_name.")
@click.option("--hours", default=24, type=int, help="Lookback window. Default 24h.")
@click.option("--limit", default=50, type=int, help="Max rows. Default 50.")
@click.option("--warehouse-id", default=None, help="SQL warehouse for the read.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile (~/.databrickscfg).")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def governance_violations(
    violations_table: str | None,
    agent_name: str | None,
    hours: int,
    limit: int,
    warehouse_id: str | None,
    profile: str | None,
    fmt: str,
) -> None:
    """Recent reject / redact decisions reported by GovernanceGuard."""
    import os

    table = violations_table or os.environ.get(_ENV_VIOLATIONS_TABLE)
    if not table:
        raise click.UsageError(
            f"Pass --table catalog.schema.table or set {_ENV_VIOLATIONS_TABLE}."
        )
    import re

    parts = table.split(".")
    if len(parts) != 3 or not all(re.fullmatch(r"[A-Za-z0-9_]+", p) for p in parts):
        raise click.UsageError(
            "--table must be a three-part UC name (catalog.schema.table) "
            f"of bare identifiers [A-Za-z0-9_]; got {table!r}"
        )
    # Backtick-quote each identifier part so it can never break out of the
    # FROM clause even though the parts are already allowlist-validated.
    quoted_table = ".".join(f"`{p}`" for p in parts)

    from apx_agent import run_sql

    where_parts: list[str] = [
        f"ts > CURRENT_TIMESTAMP - INTERVAL {hours} HOUR",
    ]
    if agent_name:
        from ._sql import sql_escape
        where_parts.append(f"agent_name = '{sql_escape(agent_name)}'")
    sql = (
        f"SELECT ts, agent_name, operation, action, reason, "
        f"  policy_id, domain, context, metadata "
        f"FROM {quoted_table} "
        f"WHERE {' AND '.join(where_parts)} "
        f"ORDER BY ts DESC "
        f"LIMIT {limit}"
    )

    ws, _ = _connect_workspace(profile)
    try:
        rows = run_sql(ws, sql, warehouse_id=warehouse_id)
    except Exception as e:
        raise click.ClickException(f"Failed to read violations: {e}") from e

    if fmt == "json":
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    click.echo(f"# violations on {table} (last {hours}h"
               + (f", agent={agent_name}" if agent_name else "")
               + f", limit {limit})")
    if not rows:
        click.echo("No violations matched.")
        return
    click.echo(f"{'TS':<24}  {'AGENT':<20}  {'OP':<14}  "
               f"{'ACTION':<8}  {'POLICY':<24}  REASON")
    for r in rows:
        ts = str(r.get("ts") or "")[:23]
        click.echo(
            f"{ts:<24}  "
            f"{(r.get('agent_name') or '-'):<20}  "
            f"{(r.get('operation') or '-'):<14}  "
            f"{(r.get('action') or '-'):<8}  "
            f"{(r.get('policy_id') or '-'):<24}  "
            f"{(r.get('reason') or '-')}"
        )


@governance.command("status")
@click.option("--agent", "agent_name", required=True,
              help="Agent name / id to query posture for (passed as agent_id).")
@click.option("--mcp-url", default=None,
              help=f"Guardrails MCP endpoint URL. Falls back to ${_ENV_MCP_URL}.")
@click.option("--mcp-tool", "mcp_tool_name", default=None,
              help=(
                  f"Posture MCP tool to invoke. Falls back to ${_ENV_STATUS_TOOL}, "
                  f"then {_DEFAULT_STATUS_TOOL}."
              ))
@click.option("--timeout", "timeout_seconds", default=5.0, type=float,
              help="MCP call timeout. Default 5s.")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]),
    default="text", help="Output format.",
)
def governance_status(
    agent_name: str,
    mcp_url: str | None,
    mcp_tool_name: str | None,
    timeout_seconds: float,
    fmt: str,
) -> None:
    """Query Guardrails MCP for the agent's compliance posture.

    Calls ``get_agent_compliance`` by default (not ``evaluate_operation``).
    Point ``APX_GOVERNANCE_MCP_URL`` at the Guardrails MCP URL.
    """
    import os

    url = mcp_url or os.environ.get(_ENV_MCP_URL)
    tool_name = (
        mcp_tool_name
        or os.environ.get(_ENV_STATUS_TOOL)
        or _DEFAULT_STATUS_TOOL
    )
    if not url:
        raise click.UsageError(
            f"Pass --mcp-url or set {_ENV_MCP_URL}."
        )

    from apx_agent import call_mcp_tool

    try:
        payload = call_mcp_tool(
            url,
            tool_name,
            {"agent_id": agent_name},
            timeout_seconds=timeout_seconds,
        )
    except Exception as e:
        raise click.ClickException(f"Governance status MCP call failed: {e}") from e

    if fmt == "json":
        click.echo(json.dumps(payload, indent=2, default=str))
        return

    click.echo(f"# governance status for agent={agent_name} via {tool_name}")
    for key in (
        "agent_id", "risk_level", "checks_passed", "checks_denied",
        "checks_warned", "tables_accessed", "actions_logged", "session_start",
    ):
        if key in payload:
            value = payload[key]
            if isinstance(value, (list, dict)):
                value = json.dumps(value, default=str)
            click.echo(f"  {key + ':':<18} {value}")
    extras = {k: v for k, v in payload.items() if k not in {
        "agent_id", "risk_level", "checks_passed", "checks_denied",
        "checks_warned", "tables_accessed", "actions_logged", "session_start",
    }}
    if extras:
        click.echo(f"  {'extras:':<18} {json.dumps(extras, default=str)}")


# ---------------------------------------------------------------------------
# memory / examples — store CRUD + recall from the CLI
# ---------------------------------------------------------------------------
#
# Both subcommand groups (`apx-agent memory ...` and `apx-agent examples ...`) operate
# against a user-supplied store. The store comes from one of two places:
#
#   1. --store-module MODULE:VAR              (explicit flag)
#   2. memory_store in [tool.apx] /         (pyproject fallback)
#      example_store in [tool.apx]
#
# The referenced variable must be an importable :class:`MemoryStore` or
# :class:`ExampleStore` instance. The CLI is store-shape-agnostic — anything
# that conforms to the protocol works (InMemory, Lakebase, custom).
#
# JSON is the default output format; pass --format text for a markdown-style
# rendering useful at a terminal.


def _load_store(
    module_spec: str | None,
    *,
    store_kind: str,  # "memory" or "example", used for the pyproject key
) -> Any:
    """Load a MemoryStore / ExampleStore instance from MODULE:VAR.

    Resolution order:
      1. ``module_spec`` argument (the --store-module flag value).
      2. ``{store_kind}_store`` in ``[tool.apx]``.

    Raises ``click.UsageError`` if no spec is configured anywhere, and
    ``click.ClickException`` on a load failure.
    """
    spec = module_spec
    if not spec:
        cfg_key = f"{store_kind}_store"
        spec = _read_apx_agent_config().get(cfg_key)
    if not spec:
        raise click.UsageError(
            f"Pass --store-module MODULE:VAR or set "
            f"{store_kind}_store in [tool.apx]. "
            f"The variable must be a {store_kind.title()}Store instance."
        )

    module_path, variable = _parse_module_spec(spec)
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_path)
    except ImportError as e:
        raise click.ClickException(
            f"Failed to import store module {module_path!r}: {e}. "
            f"Make sure the module is on PYTHONPATH or in the current directory."
        ) from e
    if not hasattr(module, variable):
        raise click.ClickException(
            f"Module {module_path!r} has no attribute {variable!r}."
        )
    return getattr(module, variable)


def _parse_tags(tags_csv: str | None) -> tuple[str, ...] | None:
    """Parse a comma-separated tag list. Empty / None -> None.

    Whitespace around individual tags is trimmed; empty segments are
    dropped. Returns ``None`` (the any-tag wildcard) when nothing parses.
    """
    if not tags_csv:
        return None
    parts = tuple(t.strip() for t in tags_csv.split(",") if t.strip())
    return parts or None


def _memory_to_dict(m: Any) -> dict[str, Any]:
    """Render a :class:`Memory` to a JSON-safe dict (drops the embedding)."""
    return {
        "id": m.id,
        "principal_id": m.principal_id,
        "namespace": m.namespace,
        "content": m.content,
        "tags": list(m.tags),
        "importance": m.importance,
        "metadata": dict(m.metadata),
        "created_at": m.created_at,
        "updated_at": m.updated_at,
    }


def _example_to_dict(e: Any) -> dict[str, Any]:
    """Render an :class:`Example` to a JSON-safe dict (drops the embedding)."""
    return {
        "id": e.id,
        "agent_id": e.agent_id,
        "intent": e.intent,
        "input": e.input,
        "output": e.output,
        "score": e.score,
        "tags": list(e.tags),
        "metadata": dict(e.metadata),
        "created_at": e.created_at,
        "updated_at": e.updated_at,
    }


def _emit(payload: Any, fmt: str, *, text_fn: Any = None) -> None:
    """Emit ``payload`` as JSON or as text (via the provided ``text_fn``)."""
    if fmt == "json":
        click.echo(json.dumps(payload, indent=2, default=str))
        return
    if text_fn is None:
        # No bespoke text renderer; fall through to JSON-ish.
        click.echo(json.dumps(payload, indent=2, default=str))
        return
    text_fn(payload)


# --- memory group ----------------------------------------------------------


@main.group(cls=_ApxGroup)
def memory() -> None:
    """Operate on a MemoryStore — recall, remember, forget, list.

    Configure the store via ``--store-module MODULE:VAR`` on each command,
    or set ``memory_store = "module:variable"`` in [tool.apx] (``pyproject.toml``) to share one default across calls.

    The referenced variable must be an instance of
    :class:`apx_agent.MemoryStore` — typically
    :class:`apx_agent.InMemoryMemoryStore` for local dev or
    :class:`apx_agent.LakebaseMemoryStore` for shared deployments.
    """


@memory.command("provision")
@click.option("--store", "store_name", required=True,
              help="Workspace memory store display name, e.g. agent-memory.")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile.")
@click.option("--description", default="apx-agent managed agent memory",
              help="Description recorded on the memory store.")
@click.option("--grant-service-principal", "grant_service_principals", multiple=True,
              help="Agent service principal application ID to grant WRITE. Repeat to share "
                   "the store with several agents.")
def memory_provision_cmd(
    store_name: str,
    profile: str | None,
    description: str,
    grant_service_principals: tuple[str, ...],
) -> None:
    """Create a workspace-scoped Databricks Managed Agent Memory store.

    Run once (per store) before deploying an agent configured with
    ``memory='managed'`` or ``memory={"type": "managed", ...}`` on the agent. The
    served app principal cannot create the store itself, so this is an
    admin / deploy-time step. Idempotent — safe to re-run.
    """
    from databricks.sdk import WorkspaceClient  # noqa: PLC0415

    from ._memory_managed import provision_managed_memory  # noqa: PLC0415

    ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    click.echo(provision_managed_memory(
        ws, store_name, description=description, grant_service_principals=grant_service_principals,
    ))


@memory.command("recall")
@click.option("--principal-id", required=True, help="Scopes recall to one principal.")
@click.option("--query", required=True, help="Natural-language query.")
@click.option("--namespace", default=None, help="Optional namespace filter.")
@click.option("--tags", "tags_csv", default=None,
              help="Comma-separated tag list (any-of filter).")
@click.option("-k", "top_k", default=5, type=int, help="Top-k. Default 5.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at a MemoryStore instance. "
                   "Falls back to memory_store in [tool.apx].")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def memory_recall_cmd(
    principal_id: str,
    query: str,
    namespace: str | None,
    tags_csv: str | None,
    top_k: int,
    store_module: str | None,
    fmt: str,
) -> None:
    """Recall top-k memories matching QUERY for PRINCIPAL_ID."""
    from ._memory import RecallOptions

    store = _load_store(store_module, store_kind="memory")
    results = store.recall(
        RecallOptions(
            principal_id=principal_id,
            query=query,
            namespace=namespace,
            tags=_parse_tags(tags_csv),
            k=top_k,
        )
    )
    payload = [
        {"score": r.score, "memory": _memory_to_dict(r.memory)}
        for r in results
    ]

    def _text(rows: list[dict[str, Any]]) -> None:
        if not rows:
            click.echo(f"# memory recall for principal={principal_id!r}: no hits.")
            click.echo(f"  Check memories exist:  apx-agent memory list --principal-id {principal_id!r}")
            return
        click.echo(f"# memory recall for principal={principal_id!r} (top {len(rows)})")
        for r in rows:
            mem = r["memory"]
            click.echo(f"- [{r['score']:.3f}] ({mem['id']}) {mem['content']}")

    _emit(payload, fmt, text_fn=_text)


@memory.command("remember")
@click.option("--principal-id", required=True, help="Scopes the memory to a principal.")
@click.option("--content", required=True, help="The memory text to remember.")
@click.option("--namespace", default=None, help="Optional namespace (defaults to 'default').")
@click.option("--tags", "tags_csv", default=None,
              help="Comma-separated tag list.")
@click.option("--importance", default=0.5, type=float,
              help="Importance 0..1. Default 0.5.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at a MemoryStore instance.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def memory_remember_cmd(
    principal_id: str,
    content: str,
    namespace: str | None,
    tags_csv: str | None,
    importance: float,
    store_module: str | None,
    fmt: str,
) -> None:
    """Insert a memory into the store."""
    store = _load_store(store_module, store_kind="memory")
    payload_in: dict[str, Any] = {
        "principal_id": principal_id,
        "content": content,
        "importance": importance,
    }
    if namespace:
        payload_in["namespace"] = namespace
    tags = _parse_tags(tags_csv)
    if tags is not None:
        payload_in["tags"] = list(tags)

    materialized = store.add(payload_in)
    payload = _memory_to_dict(materialized)

    def _text(_: dict[str, Any]) -> None:
        click.echo(f"# remembered  id={materialized.id}")

    _emit(payload, fmt, text_fn=_text)


@memory.command("forget")
@click.option("--id", "memory_id", required=True, help="Memory id to delete.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at a MemoryStore instance.")
def memory_forget_cmd(memory_id: str, store_module: str | None) -> None:
    """Delete a memory by id. Exits non-zero if no row matched."""
    store = _load_store(store_module, store_kind="memory")
    ok = store.delete(memory_id)
    if not ok:
        raise click.ClickException(
            f"No memory with id {memory_id!r}. "
            "Run `apx-agent memory list` to see available IDs."
        )
    click.echo(json.dumps({"deleted": memory_id}))


@memory.command("list")
@click.option("--principal-id", required=True, help="Scopes the listing to one principal.")
@click.option("--namespace", default=None, help="Optional namespace filter.")
@click.option("--tags", "tags_csv", default=None, help="Comma-separated tag list.")
@click.option("--limit", default=100, type=int, help="Max rows. Default 100.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at a MemoryStore instance.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def memory_list_cmd(
    principal_id: str,
    namespace: str | None,
    tags_csv: str | None,
    limit: int,
    store_module: str | None,
    fmt: str,
) -> None:
    """List memories for PRINCIPAL_ID."""
    from ._memory import MemoryFilter

    store = _load_store(store_module, store_kind="memory")
    rows = store.list(
        MemoryFilter(
            principal_id=principal_id,
            namespace=namespace,
            tags=_parse_tags(tags_csv),
            limit=limit,
        )
    )
    payload = [_memory_to_dict(m) for m in rows]

    def _text(rows: list[dict[str, Any]]) -> None:
        if not rows:
            click.echo(f"# memory list for principal={principal_id!r}: empty.")
            click.echo(f"  Add one with:  apx-agent memory remember --principal-id {principal_id!r} --content '...'")
            return
        click.echo(f"# memory list for principal={principal_id!r} ({len(rows)} rows)")
        for m in rows:
            click.echo(f"- ({m['id']}) ns={m['namespace']} tags={m['tags']} "
                       f"importance={m['importance']:.2f}  {m['content']}")

    _emit(payload, fmt, text_fn=_text)


@memory.command("export")
@click.option("--principal-id", required=True, help="Export memories for this principal.")
@click.option("--output", "output_file", required=True,
              help="Destination path for the JSONL file. Use '-' to write to stdout.")
@click.option("--namespace", default=None, help="Optional namespace filter.")
@click.option("--tags", "tags_csv", default=None, help="Comma-separated tag filter.")
@click.option("--limit", default=10000, type=int,
              help="Max memories to export. Default 10000.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at a MemoryStore instance. "
                   "Falls back to memory_store in [tool.apx].")
def memory_export_cmd(
    principal_id: str,
    output_file: str,
    namespace: str | None,
    tags_csv: str | None,
    limit: int,
    store_module: str | None,
) -> None:
    """Export memories for PRINCIPAL_ID to a JSONL file (one JSON object per line).

    Use ``--output -`` to stream to stdout. The export includes all fields
    returned by ``memory list`` — id, content, namespace, tags, importance,
    metadata, and timestamps. Embeddings are excluded.

    Example — export to file then import into a new store:

    \b
      apx-agent memory export --principal-id alice --output alice.jsonl
    """
    from ._memory import MemoryFilter

    store = _load_store(store_module, store_kind="memory")
    rows = store.list(
        MemoryFilter(
            principal_id=principal_id,
            namespace=namespace,
            tags=_parse_tags(tags_csv),
            limit=limit,
        )
    )
    lines = [json.dumps(_memory_to_dict(m), default=str) for m in rows]

    if output_file == "-":
        for line in lines:
            click.echo(line)
    else:
        Path(output_file).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        click.echo(f"Exported {len(lines)} memories to {output_file}.")


# --- examples group --------------------------------------------------------


@main.group(cls=_ApxGroup)
def examples() -> None:
    """Operate on an ExampleStore — find, save, remove, list.

    Configure the store via ``--store-module MODULE:VAR`` on each command,
    or set ``example_store = "module:variable"`` in [tool.apx] (``pyproject.toml``) to share one default across calls.

    The referenced variable must be an instance of
    :class:`apx_agent.ExampleStore` — typically
    :class:`apx_agent.InMemoryExampleStore` for local dev or
    :class:`apx_agent.LakebaseExampleStore` for shared deployments.
    """


@examples.command("find")
@click.option("--agent-id", required=True, help="Scopes the search to one agent.")
@click.option("--query", required=True, help="Natural-language query.")
@click.option("--intent", default=None, help="Optional intent filter.")
@click.option("--tags", "tags_csv", default=None, help="Comma-separated tag list.")
@click.option("-k", "top_k", default=5, type=int, help="Top-k. Default 5.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at an ExampleStore instance.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def examples_find_cmd(
    agent_id: str,
    query: str,
    intent: str | None,
    tags_csv: str | None,
    top_k: int,
    store_module: str | None,
    fmt: str,
) -> None:
    """Find top-k similar examples for QUERY."""
    from ._example import FindSimilarOptions

    store = _load_store(store_module, store_kind="example")
    results = store.find_similar(
        FindSimilarOptions(
            agent_id=agent_id,
            query=query,
            intent=intent,
            tags=_parse_tags(tags_csv),
            k=top_k,
        )
    )
    payload = [
        {"score": r.score, "example": _example_to_dict(r.example)}
        for r in results
    ]

    def _text(rows: list[dict[str, Any]]) -> None:
        if not rows:
            click.echo(f"# examples find for agent={agent_id!r}: no hits.")
            click.echo(f"  Check examples exist:  apx-agent examples list --agent-id {agent_id!r}")
            return
        click.echo(f"# examples find for agent={agent_id!r} (top {len(rows)})")
        for r in rows:
            ex = r["example"]
            click.echo(f"- [{r['score']:.3f}] ({ex['id']}) intent={ex['intent']}")
            click.echo(f"    in:  {ex['input']}")
            click.echo(f"    out: {ex['output']}")

    _emit(payload, fmt, text_fn=_text)


@examples.command("save")
@click.option("--agent-id", required=True, help="Scopes the example to an agent.")
@click.option("--input", "ex_input", required=True, help="The example input.")
@click.option("--output", "ex_output", required=True, help="The example output.")
@click.option("--intent", default=None, help="Optional intent bucket.")
@click.option("--score", default=None, type=float, help="Optional 0..1 quality score.")
@click.option("--tags", "tags_csv", default=None, help="Comma-separated tag list.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at an ExampleStore instance.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def examples_save_cmd(
    agent_id: str,
    ex_input: str,
    ex_output: str,
    intent: str | None,
    score: float | None,
    tags_csv: str | None,
    store_module: str | None,
    fmt: str,
) -> None:
    """Insert an example into the store."""
    store = _load_store(store_module, store_kind="example")
    payload_in: dict[str, Any] = {
        "agent_id": agent_id,
        "input": ex_input,
        "output": ex_output,
    }
    if intent:
        payload_in["intent"] = intent
    if score is not None:
        payload_in["score"] = score
    tags = _parse_tags(tags_csv)
    if tags is not None:
        payload_in["tags"] = list(tags)

    materialized = store.add(payload_in)
    payload = _example_to_dict(materialized)

    def _text(_: dict[str, Any]) -> None:
        click.echo(f"# saved  id={materialized.id}")

    _emit(payload, fmt, text_fn=_text)


@examples.command("remove")
@click.option("--id", "example_id", required=True, help="Example id to delete.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at an ExampleStore instance.")
def examples_remove_cmd(example_id: str, store_module: str | None) -> None:
    """Delete an example by id. Exits non-zero if no row matched."""
    store = _load_store(store_module, store_kind="example")
    ok = store.delete(example_id)
    if not ok:
        raise click.ClickException(
            f"No example with id {example_id!r}. "
            "Run `apx-agent examples list` to see available IDs."
        )
    click.echo(json.dumps({"deleted": example_id}))


@examples.command("list")
@click.option("--agent-id", required=True, help="Scopes the listing to one agent.")
@click.option("--intent", default=None, help="Optional intent filter.")
@click.option("--tags", "tags_csv", default=None, help="Comma-separated tag list.")
@click.option("--limit", default=100, type=int, help="Max rows. Default 100.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at an ExampleStore instance.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]),
              default="json", help="Output format. Default: json.")
def examples_list_cmd(
    agent_id: str,
    intent: str | None,
    tags_csv: str | None,
    limit: int,
    store_module: str | None,
    fmt: str,
) -> None:
    """List examples for AGENT_ID."""
    from ._example import ExampleFilter

    store = _load_store(store_module, store_kind="example")
    rows = store.list(
        ExampleFilter(
            agent_id=agent_id,
            intent=intent,
            tags=_parse_tags(tags_csv),
            limit=limit,
        )
    )
    payload = [_example_to_dict(e) for e in rows]

    def _text(rows: list[dict[str, Any]]) -> None:
        if not rows:
            click.echo(f"# examples list for agent={agent_id!r}: empty.")
            click.echo(f"  Add one with:  apx-agent examples save --agent-id {agent_id!r} --input '...' --output '...'")
            return
        click.echo(f"# examples list for agent={agent_id!r} ({len(rows)} rows)")
        for ex in rows:
            score = f"{ex['score']:.2f}" if ex["score"] is not None else "-"
            click.echo(f"- ({ex['id']}) intent={ex['intent']} score={score} "
                       f"tags={ex['tags']}")
            click.echo(f"    in:  {ex['input']}")
            click.echo(f"    out: {ex['output']}")

    _emit(payload, fmt, text_fn=_text)


@examples.command("import")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option("--agent-id", required=True, help="Agent ID to assign to each imported example.")
@click.option("--store-module", "store_module", default=None,
              help="MODULE:VAR pointing at an ExampleStore instance. "
                   "Falls back to example_store in [tool.apx].")
@click.option("--dry-run", is_flag=True, default=False,
              help="Parse and count rows without writing to the store.")
@click.option(
    "--format", "fmt", type=click.Choice(["json", "text"]),
    default="text", help="Output format. Default: text.",
)
def examples_import_cmd(
    file: str,
    agent_id: str,
    store_module: str | None,
    dry_run: bool,
    fmt: str,
) -> None:
    """Bulk-load examples from a CSV or JSONL file into the ExampleStore.

    FILE may be:

    \b
      • A .jsonl file — one JSON object per line with keys: input, output,
        and optionally: intent, score, tags (list), metadata (dict).
      • A .csv file — column headers must include ``input`` and ``output``;
        optional columns: ``intent``, ``score``, ``tags`` (comma-separated).

    All rows are assigned to AGENT_ID. Existing examples are not replaced.
    Use --dry-run to validate the file without writing.
    """
    import csv as _csv

    path = Path(file)
    suffix = path.suffix.lower()

    raw_rows: list[dict[str, Any]] = []
    if suffix == ".jsonl":
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                raw_rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise click.ClickException(f"Line {i}: invalid JSON — {exc}") from exc
    elif suffix == ".csv":
        with path.open(newline="", encoding="utf-8") as fh:
            reader = _csv.DictReader(fh)
            for i, row in enumerate(reader, 2):
                raw_rows.append(dict(row))
    else:
        raise click.UsageError(
            f"Unsupported file type: {suffix!r}. Pass a .jsonl or .csv file."
        )

    if not raw_rows:
        click.echo("No rows found in the file. Nothing to import.")
        return

    # Validate required fields.
    for i, row in enumerate(raw_rows, 1):
        if "input" not in row or "output" not in row:
            raise click.ClickException(
                f"Row {i} is missing required field(s): "
                f"{'input' if 'input' not in row else 'output'}. "
                f"Found fields: {list(row.keys())}"
            )

    if dry_run:
        click.echo(f"dry-run: {len(raw_rows)} row(s) would be imported for agent={agent_id!r}.")
        return

    store = _load_store(store_module, store_kind="example")
    imported = 0
    for row in raw_rows:
        payload_in: dict[str, Any] = {
            "agent_id": agent_id,
            "input": row["input"],
            "output": row["output"],
        }
        if row.get("intent"):
            payload_in["intent"] = row["intent"]
        if row.get("score") not in (None, ""):
            try:
                payload_in["score"] = float(row["score"])
            except (ValueError, TypeError):
                pass
        # CSV tags may be a comma-separated string; JSONL may be a list.
        raw_tags = row.get("tags")
        if isinstance(raw_tags, str) and raw_tags.strip():
            payload_in["tags"] = [t.strip() for t in raw_tags.split(",") if t.strip()]
        elif isinstance(raw_tags, list):
            payload_in["tags"] = raw_tags
        if isinstance(row.get("metadata"), dict):
            payload_in["metadata"] = row["metadata"]
        store.add(payload_in)
        imported += 1

    if fmt == "json":
        click.echo(json.dumps({"imported": imported, "agent_id": agent_id}))
    else:
        click.echo(f"Imported {imported} example(s) for agent={agent_id!r}.")


@memory.command("purge")
@click.option("--profile", default=None, envvar="DATABRICKS_CONFIG_PROFILE",
              help="Databricks CLI profile.")
def memory_purge_cmd(profile: str | None) -> None:
    """Delete memories past the agent's declared memory.retention (Lakebase).

    Runs the same delete pass an app runs at start, so retention can be
    enforced on a schedule (e.g. a Databricks job) without a restart. Prints
    the number of rows deleted. A failed delete exits non-zero.
    """
    from databricks.sdk import WorkspaceClient  # noqa: PLC0415

    from ._memory_wiring import _build_memory_store  # noqa: PLC0415

    config = _effective_config(Path.cwd())  # memory= is declared on the agent (3d)
    memory = None if config is None else config.memory
    if memory is None or memory.retention is None:
        raise click.ClickException(
            "No memory retention declared. Set retention in the agent's memory= setting "
            "(type='lakebase'), e.g. retention={'default_days': 90}."
        )
    ws = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
    store = _build_memory_store(memory, ws)
    if store is None:
        raise click.ClickException(f"Lakebase memory host {memory.host!r} is not set — cannot reach the memory table.")
    deleted = store.purge_expired(memory.retention)
    click.echo(json.dumps({"deleted": deleted, "table": store.table_name}))


# ---------------------------------------------------------------------------
# Navigation UX — local scaffolding, inspection, and one-line papercut notes.
# These commands stay local (no network) unless they explicitly resolve a
# workspace through ``_require_sdk`` / ``_connect_workspace``.
# ---------------------------------------------------------------------------

# Default chat model, in preference order (#955): UC model services first, the
# legacy name as fallback. Workspaces differ, so `agents scaffold --profile`
# writes the first one the workspace serves; without a profile, the first one.
_DEFAULT_MODEL_CANDIDATES: tuple[str, ...] = (
    "system.ai.claude-sonnet-4-6",
    "databricks-claude-sonnet-4-6",
)
_AGENT_MODEL_SHORTLIST: tuple[str, ...] = (
    *_DEFAULT_MODEL_CANDIDATES,
    "system.ai.claude-opus-4-7",
    "databricks-gpt-5-4",
    "databricks-gemini-3-1-pro",
)


def _probe_model(ws: Any, name: str) -> str:
    """One-token request on the agent's AI Gateway route: ``served`` or the refusal."""
    import httpx

    try:
        resp = httpx.post(
            f"{ws.config.host.rstrip('/')}/ai-gateway/mlflow/v1/chat/completions",
            headers=ws.config.authenticate(), timeout=20,
            json={"model": name, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1},
        )
    except httpx.HTTPError as exc:
        return f"unreachable ({type(exc).__name__})"
    if resp.status_code == 200:
        return "served"
    try:
        code = resp.json().get("error_code")
    except ValueError:
        code = None
    return f"{resp.status_code} {code}" if code else str(resp.status_code)


def _pick_default_model(profile: str | None) -> str:
    """The first default candidate the workspace serves; the first candidate otherwise."""
    try:
        ws = _make_scaffold_workspace_client(profile)
    except Exception:
        return _DEFAULT_MODEL_CANDIDATES[0]
    return next((name for name in _DEFAULT_MODEL_CANDIDATES if _probe_model(ws, name) == "served"),
                _DEFAULT_MODEL_CANDIDATES[0])

_AGENT_WHY_NOTES: dict[str, str] = {
    "create-supervisor": "needs --name (supervisor display name)",
    "create-team": "needs --name (team name)",
    "create-workstream": "needs --team-id and --title",
    "add": "needs --app or --endpoint",
    "team-goal": "needs --team and --goal",
    "bootstrap-domain-expert": "needs --catalog and --schema",
    "spawn": "needs a YAML file/dir argument and --team",
}


def _agent_yaml_search_roots(cwd: Path | None = None) -> list[Path]:
    """Roots ``agents deploy`` searches when no file is given: cwd, then ``agents/``."""
    root = cwd or Path.cwd()
    return [root, root / "agents"]


def _collect_agent_yaml_files(file: str | None, *, cwd: Path | None = None) -> list[Path]:
    """Resolve agent YAML files the way ``agents deploy`` does, without exiting.

    A file path is checked as itself. A directory (or the default roots) is
    walked for ``*.yaml`` / ``*.yml``. Missing defaults yield an empty list so
    callers can print their own message and stay exit 0.
    """
    patterns = ("*.yaml", "*.yml")
    if file is not None:
        path = Path(file)
        if path.is_file():
            return [path]
        if path.is_dir():
            found: list[Path] = []
            for pattern in patterns:
                found.extend(sorted(path.rglob(pattern)))
            return found
        raise click.ClickException(f"agent YAML path not found: {file}")
    found = []
    for root in _agent_yaml_search_roots(cwd):
        if not root.is_dir():
            continue
        for pattern in patterns:
            found.extend(sorted(p for p in root.glob(pattern) if p.is_file()))
    # Stable, de-duplicated.
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in found:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


def _load_agent_yaml_nodes(path: Path) -> list[dict[str, Any]]:
    """Parse one agent YAML file into node dicts.

    Uses the package's AST walker when the file is Python, and otherwise
    treats a top-level mapping (or a list of mappings) as agent nodes. The
    result is the same shape ``_parse_agent_nodes`` callers expect: a list of
    dicts that may carry ``name``, ``instructions``, ``model``, and ``tools``.
    """
    text = path.read_text()
    if path.suffix == ".py":
        from ._ui_edit import _parse_agent_nodes

        return list(_parse_agent_nodes(text))
    import yaml

    loaded = yaml.safe_load(text)
    if loaded is None:
        return []
    if isinstance(loaded, list):
        return [node for node in loaded if isinstance(node, dict)]
    if isinstance(loaded, dict):
        return [loaded]
    raise click.ClickException(
        f"{path}: expected a YAML mapping or list of mappings, got {type(loaded).__name__}"
    )


def _is_agent_node(node: dict[str, Any]) -> bool:
    """An agent node names itself and declares instructions, a model, or tools."""
    return "name" in node and (
        "instructions" in node or "model" in node or "tools" in node
    )


def _agent_node_warnings(node: dict[str, Any]) -> list[str]:
    """Read-only doctor warnings for one agent node. Never raises."""
    warnings: list[str] = []
    if not node.get("model"):
        warnings.append("missing model")
    tools = node.get("tools")
    if tools is not None and not isinstance(tools, list):
        warnings.append("tools is not a list")
    elif isinstance(tools, list):
        for entry in tools:
            if isinstance(entry, dict) and "uc_function" not in entry and "name" not in entry:
                warnings.append("tool entry has no uc_function or name")
    instructions = node.get("instructions")
    if instructions is None or not str(instructions).strip():
        warnings.append("empty instructions")
    return warnings


def _init_agent_yaml(name: str | None) -> str:
    agent_name = name or "my_agent"
    return (
        f"name: {agent_name}\n"
        'description: "TODO: describe what this agent does"\n'
        "model: databricks-claude-sonnet-4-5\n"
        "instructions: |\n"
        "  You are a helpful assistant. TODO: replace these instructions.\n"
        "tools: []\n"
    )


@agents.command("init")
@click.option("--dir", "output_dir", default=".", show_default=True)
@click.option("--name", default=None, help="Default agent name in the scaffolded file.")
def agents_init(output_dir: str, name: str | None) -> None:
    """Write a minimal agent.yaml skeleton. Refuses to overwrite an existing one."""
    dest = Path(output_dir)
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / "agent.yaml"
    if path.exists():
        raise click.ClickException(
            f"agent.yaml already exists at {path} — refusing to overwrite"
        )
    path.write_text(_init_agent_yaml(name))
    click.echo(str(path))


@agents.command("doctor")
@click.option("--file", "file", default=None,
              help="Agent YAML file or directory (default: search . and agents/).")
def agents_doctor(file: str | None) -> None:
    """Read-only local checks on agent YAML. Warnings never fail the command."""
    files = _collect_agent_yaml_files(file)
    if not files:
        roots = ", ".join(str(p) for p in _agent_yaml_search_roots()) if file is None else file
        click.echo(f"no agent YAML files found in {roots}")
        click.echo("agents doctor: 0 file(s), 0 warning(s)")
        return
    warning_count = 0
    for path in files:
        try:
            nodes = [n for n in _load_agent_yaml_nodes(path) if _is_agent_node(n)]
        except click.ClickException as exc:
            click.echo(f"warn {path}: {exc}")
            warning_count += 1
            continue
        if not nodes:
            click.echo(f"warn {path}: no agent node found")
            warning_count += 1
            continue
        for node in nodes:
            found = _agent_node_warnings(node)
            warning_count += len(found)
            label = node.get("name") or path.name
            if not found:
                click.echo(f"ok {label}")
                continue
            for warning in found:
                click.echo(f"warn {label}: {warning}")
    click.echo(f"agents doctor: {len(files)} file(s), {warning_count} warning(s)")


@agents.command("show")
@click.argument("name")
def agents_show(name: str) -> None:
    """Show one deployed agent or serving endpoint by name."""
    ws = _require_sdk(None)
    endpoint = None
    try:
        endpoint = ws.serving_endpoints.get(name)
    except Exception:
        listed = list(ws.serving_endpoints.list())
        endpoint = next((ep for ep in listed if getattr(ep, "name", None) == name), None)
    config = getattr(endpoint, "config", None) if endpoint is not None else None
    description = getattr(endpoint, "description", None) or getattr(config, "description", None)
    if endpoint is None:
        # Registered-model fallback: ``agents list`` discovers agents here.
        try:
            models = list(ws.registered_models.list())
        except Exception as exc:
            raise click.ClickException(f"no agent or endpoint named {name!r}") from exc
        match = next((m for m in models if getattr(m, "name", None) == name), None)
        if match is None:
            raise click.ClickException(f"no agent or endpoint named {name!r}")
        click.echo(f"name: {getattr(match, 'name', name)}")
        click.echo("kind: registered-model")
        if getattr(match, "comment", None):
            click.echo(f"description: {match.comment}")
        return
    click.echo(f"name: {getattr(endpoint, 'name', name)}")
    click.echo("kind: endpoint")
    click.echo(f"endpoint: {getattr(endpoint, 'name', name)}")
    if description:
        click.echo(f"description: {description}")


@agents.command("models")
@click.option("--profile", default=None,
              help="Probe each model on this workspace's AI Gateway (one-token request each).")
def agents_models(profile: str | None) -> None:
    """Print the chat-model shortlist and the default; --profile shows what is served."""
    ws = _make_scaffold_workspace_client(profile) if profile else None
    for model in _AGENT_MODEL_SHORTLIST:
        marker = " (default)" if model == _DEFAULT_MODEL_CANDIDATES[0] else ""
        status = f"  {_probe_model(ws, model)}" if ws is not None else ""
        click.echo(f"{model}{status}{marker}")
    click.echo("override per agent with `model:` or per deploy with --model")


@agents.command("playground")
@click.argument("file", required=False, default=None)
def agents_playground(file: str | None) -> None:
    """Print an agent's instructions locally. Never calls the network.

    Interactive terminals get a stub prompt loop (``exit`` / ``quit`` to leave).
    Non-interactive runs print the instructions only.
    """
    files = [Path(file)] if file else _collect_agent_yaml_files(None)
    if file and not Path(file).is_file():
        raise click.ClickException(f"agent YAML file not found: {file}")
    if not files:
        roots = ", ".join(str(p) for p in _agent_yaml_search_roots())
        click.echo(f"no agent YAML files found in {roots}")
        return
    node = None
    for path in files:
        for candidate in _load_agent_yaml_nodes(path):
            if "name" in candidate and "instructions" in candidate:
                node = candidate
                break
        if node is not None:
            break
    if node is None:
        raise click.ClickException("no agent node with name and instructions found")
    click.echo(f"playground: {node['name']} (local, no deploy)")
    click.echo(str(node.get("instructions") or ""))
    if not _stdio_is_interactive():
        click.echo("non-interactive: printing instructions only")
        return
    while True:
        try:
            line = input("you> ")
        except EOFError:
            break
        if line.strip().lower() in {"exit", "quit"}:
            break
        click.echo(f"(local stub) you said: {line}")


@agents.command("test")
@click.argument("file", type=click.Path(exists=True))
@click.option("--prompt", default="ping", show_default=True)
def agents_test(file: str, prompt: str) -> None:
    """Static local validation of an agent YAML file. No network and no deploy.

    ``--prompt`` is accepted so callers can name the check they care about;
    the command never sends it anywhere.
    """
    del prompt  # local validation only — the prompt is not executed
    nodes = [n for n in _load_agent_yaml_nodes(Path(file)) if _is_agent_node(n)]
    if not nodes:
        raise click.ClickException(f"no agent node found in {file}")
    failed = False
    for node in nodes:
        reasons: list[str] = []
        if not node.get("name"):
            reasons.append("name missing")
        instructions = node.get("instructions")
        if instructions is None or not str(instructions).strip():
            reasons.append("instructions missing")
        if not node.get("model"):
            reasons.append("model missing")
        if not isinstance(node.get("tools"), list):
            reasons.append("tools is not a list")
        label = node.get("name") or "(unnamed)"
        if reasons:
            failed = True
            click.echo(f"fail {label}: {', '.join(reasons)}")
        else:
            click.echo(f"ok {label}")
    if failed:
        raise click.ClickException("agents test: one or more checks failed")
    click.echo("agents test: all checks passed")


@agents.command("why", hidden=True)
@click.argument("action", required=False, default=None)
def agents_why(action: str | None) -> None:
    """One-line explanation of a required-flag papercut. Hidden from --help."""
    if action is None:
        for key in sorted(_AGENT_WHY_NOTES):
            click.echo(f"{key}: {_AGENT_WHY_NOTES[key]}")
        return
    note = _AGENT_WHY_NOTES.get(action)
    if note is None:
        known = ", ".join(sorted(_AGENT_WHY_NOTES))
        raise click.ClickException(f"no note for {action!r}; try one of: {known}")
    click.echo(note)


@main.group(name="mcp", cls=_ApxGroup)
def mcp() -> None:
    """Local MCP client checks. No workspace calls."""


@mcp.command("doctor")
def mcp_doctor() -> None:
    """Check local MCP prerequisites. No network."""
    warnings = 0
    uvx = shutil.which("uvx")
    if uvx is None:
        warnings += 1
        click.echo("warn uvx not on PATH (needed for `mcp setup`)")
    else:
        click.echo(f"ok uvx on PATH: {uvx}")
    if os.environ.get("DATABRICKS_HOST"):
        click.echo("ok DATABRICKS_HOST is set")
    else:
        warnings += 1
        click.echo("warn DATABRICKS_HOST is not set")
    click.echo(f"mcp doctor: {warnings} warning(s)")








@main.group(name="resources", cls=_ApxGroup)
def resources() -> None:
    """Inspect declared resources (Genie spaces, dashboards, tables, jobs)."""


@resources.command("list")
@click.option("--file", "file", required=True, type=click.Path(exists=True))
def resources_list(file: str) -> None:
    """Print resources declared in an agent YAML file. Local only."""
    rows: list[tuple[str, str]] = []
    for node in _load_agent_yaml_nodes(Path(file)):
        tools = node.get("tools")
        if isinstance(tools, list):
            for entry in tools:
                if isinstance(entry, dict) and entry.get("uc_function"):
                    rows.append(("uc_function", str(entry["uc_function"])))
        for key in ("genie_spaces", "dashboards"):
            values = node.get(key)
            if isinstance(values, list):
                for value in values:
                    rows.append((key, str(value)))
    if not rows:
        click.echo("no resources declared")
        return
    for kind, value in rows:
        click.echo(f"{kind}\t{value}")


def _genie_resolve(space: str, *, profile: str | None = None) -> dict[str, str]:
    """Resolve a Genie space by name or id via the SDK. Returns ``{id, title}``."""
    ws = _require_sdk(profile)
    listing = getattr(ws, "genie", None)
    if listing is None or not hasattr(listing, "list_spaces"):
        raise click.ClickException("this workspace client cannot list Genie spaces")
    for item in listing.list_spaces():
        space_id = str(getattr(item, "space_id", None) or getattr(item, "id", "") or "")
        title = str(getattr(item, "title", None) or getattr(item, "display_name", None) or space_id)
        if space in {space_id, title}:
            return {"id": space_id, "title": title}
    raise click.ClickException(f"no Genie space named {space!r}")


@resources.command("genie")
@click.argument("space")
def resources_genie(space: str) -> None:
    """Resolve a Genie space by name or id and print its id."""
    try:
        resolved = _genie_resolve(space)
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"genie space {resolved['title']!r} id={resolved['id']}")


@resources.command("genie-sweep")
@click.argument("space_id")
@click.option("--older-than-hours", type=float, default=24.0, show_default=True,
              help="Only conversations created longer ago than this.")
@click.option("--all-users", is_flag=True, default=False,
              help="Include every user's conversations (needs CAN MANAGE on the space).")
@click.option("--dry-run", is_flag=True, default=False,
              help="List the stale conversations without deleting them.")
@click.option("--profile", default=None, help="Databricks config profile.")
def resources_genie_sweep(
    space_id: str, older_than_hours: float, all_users: bool, dry_run: bool, profile: str | None,
) -> None:
    """Delete stale Genie conversations in SPACE_ID (e.g. left by genie_tool follow-ups)."""
    from .genie import sweep_genie_conversations

    try:
        stale = sweep_genie_conversations(
            _require_sdk(profile), space_id, older_than_s=older_than_hours * 3600,
            include_all=all_users, dry_run=dry_run,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    verb = "would delete" if dry_run else "deleted"
    for conversation_id in stale:
        click.echo(conversation_id)
    click.echo(f"{verb} {len(stale)} conversation(s) older than {older_than_hours:g}h")


@resources.command("genie-grants")
@click.option("--apply", "do_apply", is_flag=True, default=False,
              help="Run the printed GRANT statements as the invoking user.")
@click.option("--profile", default=None, help="Databricks config profile.")
def resources_genie_grants(do_apply: bool, profile: str | None) -> None:
    """Print the table/volume GRANTs a Genie-using agent's runtime identity needs.

    Dry-run by default: prints the same findings and statements as
    `apx-agent doctor --online`. `--apply` runs the statements as the
    invoking user and reports each statement's result (#1315).
    """
    from . import _genie_access  # noqa: PLC0415

    cwd = Path.cwd()
    if not (cwd / "pyproject.toml").exists():
        raise click.ClickException("not in an apx project (no pyproject.toml)")
    ws = _require_sdk(profile)
    try:
        loaded = _genie_access.load_project_plan(cwd, ws)
    except Exception as exc:
        raise click.ClickException(f"Could not inspect the agent's Genie resources: {exc}") from exc
    rows = _genie_access.check_genie_access(
        cwd, online=True, auth_ok=True, ws=ws,
        user_specs=loaded.plan.user_resources, service_specs=loaded.plan.service_resources,
        app_name=loaded.cfg.name if loaded.cfg is not None else None, agent=loaded.agent)
    for row in rows:
        click.echo(f"{_GLYPH[row.status]} {row.name}: {row.detail}")
        if row.fix and row.status in (_doctor_mod.Status.FAIL, _doctor_mod.Status.WARN):
            click.echo(f"    Fix: {row.fix}")
    grant_plan = _genie_access.last_grant_plan()
    if grant_plan is None or not grant_plan.statements:
        click.echo("no missing table or volume grants")
        return
    click.echo("missing table/volume grants:")
    for statement in grant_plan.statements:
        click.echo(f"  {statement}")
    if not do_apply:
        click.echo("dry run: pass --apply to run these statements as the invoking user")
        return
    for outcome in _genie_access.apply_grant_plan(ws, grant_plan):
        click.echo(f"  {outcome.detail}: {outcome.statement}" if outcome.ok
                   else f"  FAILED: {outcome.statement} — {outcome.detail}")


from ._genie_space_as_code import genie_space as _genie_space_group  # noqa: E402

resources.add_command(_genie_space_group)


@main.command("dashboard-open")
@click.argument("dashboard_id")
def dashboard_open(dashboard_id: str) -> None:
    """Print the workspace URL for a dashboard id. No network call."""
    _ws, cfg = _connect_workspace(None)
    host = getattr(cfg, "host", None)
    if not host:
        raise click.ClickException("workspace host is not configured")
    click.echo(f"{host}/dashboardsv3/{dashboard_id}")


# ---------------------------------------------------------------------------
# sandbox — single-owner hosting in a Databricks Sandbox (#1418)
# ---------------------------------------------------------------------------


@main.group(cls=_ApxGroup)
def sandbox() -> None:
    """Host this agent in a Databricks Sandbox: single-owner dev/eval loops."""


def _sandbox_client(profile: str | None) -> Any:
    from databricks.sdk import WorkspaceClient

    from ._sandbox_host import SdkSandboxClient

    return SdkSandboxClient(WorkspaceClient(profile=profile) if profile else WorkspaceClient())


def _sandbox_project(spec: str | None) -> Path:
    project = Path(spec).resolve() if spec else Path.cwd()
    if not project.is_dir():
        raise click.ClickException(f"project directory not found: {project}")
    return project


def _sandbox_up_options(f: Any) -> Any:
    options = [
        click.option("--port", default=14800, type=int, show_default=True,
                     help="Sandbox port the server binds (10000-65535; 10101/18767/19090 reserved)."),
        click.option("--env", "env_pairs", multiple=True, metavar="KEY[=VALUE]",
                     help="Server env var. KEY=VALUE sets it; bare KEY passes the local value "
                          "through. Repeatable. Reaches the sandbox as process env only, never on disk."),
        click.option("--experiment", default=None,
                     help="MLflow experiment for traces (tracking URI databricks)."),
        click.option("--trace-uc", "trace_uc", default=None, metavar="CATALOG.SCHEMA.TABLE_PREFIX",
                     help="Bind the experiment to a Unity Catalog trace destination."),
        click.option("--warehouse-id", default=None,
                     help="SQL warehouse for UC trace storage (required with --trace-uc)."),
        click.option("--inactivity-timeout", "inactivity_minutes", type=int, default=None,
                     metavar="MINUTES", help="Idle auto-stop timeout for a new sandbox."),
        click.option("--apx-version", default=None,
                     help="apx-agent version installed in the sandbox. Default: the local release."),
        click.option("--profile", default=None, help="Databricks CLI profile for the workspace."),
    ]
    for option in reversed(options):
        f = option(f)
    return f


def _sandbox_up_kwargs(sh: Any, port: int, env_pairs: tuple[str, ...], experiment: str | None,
                       trace_uc: str | None, warehouse_id: str | None,
                       inactivity_minutes: int | None, apx_version: str | None) -> dict[str, Any]:
    return {
        "port": port, "env_pairs": env_pairs, "experiment": experiment,
        "uc": sh.parse_uc_destination(trace_uc) if trace_uc is not None else None,
        "warehouse_id": warehouse_id, "inactivity_minutes": inactivity_minutes,
        "apx_version": apx_version,
    }


def _record_sandbox_preview(
    action: str, *, project: Path, sandbox_name: str, version: str | None,
    profile: str | None, skip: bool, strict: bool,
) -> None:
    """Best-effort agent-registry write for the sandbox lifecycle (#1437).

    ``up`` upserts the preview row (sandbox name, version, 24h TTL), ``down``
    retires it and ``status`` refreshes ``last_seen`` on the live row. The
    registry is advisory here: failures warn and never break the sandbox
    lifecycle, unless ``strict``; ``skip`` (``--no-registry``) turns the write
    off entirely.
    """
    if skip:
        return
    from . import _publish

    try:
        ws, _ = _connect_workspace(profile)
        cfg = _read_apx_agent_config(project / "pyproject.toml")
        table = _cli_registry_tables(ws, cfg, None, None).agents
        if action == "up":
            _publish.register_sandbox_preview(
                name=project.name, sandbox_name=sandbox_name, version=version,
                registry_table=table, ws=ws)
        elif action == "down":
            _publish.retire_sandbox_preview(
                sandbox_name=sandbox_name, registry_table=table, ws=ws)
        else:  # status
            _publish.touch_sandbox_preview(
                sandbox_name=sandbox_name, registry_table=table, ws=ws)
    except Exception as e:
        if strict:
            raise click.ClickException(f"agent registry {action} failed: {e}") from e
        click.echo(f"warning: agent registry {action} failed: {e}", err=True)


def _sandbox_registry_options(f: Any) -> Any:
    options = [
        click.option("--no-registry", "no_registry", is_flag=True,
                     help="Skip the agent-registry write for this command."),
        click.option("--strict-registry", "strict_registry", is_flag=True,
                     help="Fail the command when the registry write fails "
                          "(default: warn and continue)."),
    ]
    for option in reversed(options):
        f = option(f)
    return f


@sandbox.command("up")
@click.argument("spec", default=None, required=False, metavar="PROJECT")
@_sandbox_up_options
@_sandbox_registry_options
def sandbox_up(spec: str | None, port: int, env_pairs: tuple[str, ...], experiment: str | None,
               trace_uc: str | None, warehouse_id: str | None, inactivity_minutes: int | None,
               apx_version: str | None, profile: str | None,
               no_registry: bool, strict_registry: bool) -> None:
    """Launch the agent project into a sandbox: create or reuse, install, serve."""
    from . import _sandbox_host as sh

    project = _sandbox_project(spec)
    result = sh.up(
        project, client=_sandbox_client(profile),
        **_sandbox_up_kwargs(sh, port, env_pairs, experiment, trace_uc,
                             warehouse_id, inactivity_minutes, apx_version))
    _record_sandbox_preview(
        "up", project=project, sandbox_name=result.sandbox.name,
        version=result.apx_version, profile=profile,
        skip=no_registry, strict=strict_registry)
    verb = "created" if result.created else "reused"
    click.echo(f"sandbox {result.sandbox.name} {verb}; uploaded {result.uploaded_files} project files; "
               f"server ready on sandbox port {result.remote_port}")
    for skipped in result.skipped_secrets:
        click.echo(f"  not uploaded (secret file; use --env instead): {skipped}", err=True)
    if result.experiment is not None:
        click.echo(f"traces: {result.experiment}")
    click.echo(f"reach it (owner-only): apx sandbox forward{f' {spec}' if spec else ''}")


@sandbox.command("status")
@click.argument("spec", default=None, required=False, metavar="PROJECT")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace.")
@_sandbox_registry_options
def sandbox_status(spec: str | None, profile: str | None,
                   no_registry: bool, strict_registry: bool) -> None:
    """Show the recorded sandbox, its age against the 24h cap, and readiness."""
    from . import _sandbox_host as sh

    project = _sandbox_project(spec)
    result = sh.status(project, client=_sandbox_client(profile))
    if result is None:
        click.echo("no sandbox recorded for this project; run `apx sandbox up`")
        return
    if result.info is None:
        click.echo(f"sandbox {result.state.sandbox_name} is gone; `up` relaunches, `down` clears state")
        return
    if result.info.running:
        _record_sandbox_preview(
            "status", project=project, sandbox_name=result.state.sandbox_name,
            version=None, profile=profile, skip=no_registry, strict=strict_registry)
    age = ""
    if result.age is not None:
        hours = result.age.days * 24 + result.age.seconds // 3600
        minutes = result.age.seconds % 3600 // 60
        age = f", age {hours}h{minutes:02d}m"
    click.echo(f"sandbox {result.info.name}: {result.info.state}{age}, "
               f"server {'ready' if result.ready else 'not ready'} on port {result.state.remote_port}")
    if result.state.experiment is not None:
        click.echo(f"traces: {result.state.experiment}")
    remaining = result.cap_remaining
    if remaining is not None and remaining < sh.RUN_CAP - sh.REUSE_LIMIT:
        click.echo(f"warning: {remaining} left before the 24h cap; "
                   "run `apx sandbox restart` to move to a fresh sandbox", err=True)


@sandbox.command("restart")
@click.argument("spec", default=None, required=False, metavar="PROJECT")
@_sandbox_up_options
def sandbox_restart(spec: str | None, port: int, env_pairs: tuple[str, ...], experiment: str | None,
                    trace_uc: str | None, warehouse_id: str | None, inactivity_minutes: int | None,
                    apx_version: str | None, profile: str | None) -> None:
    """Re-launch the server; near the 24h cap, move to a fresh sandbox first."""
    from . import _sandbox_host as sh

    result = sh.restart(
        _sandbox_project(spec), client=_sandbox_client(profile),
        **_sandbox_up_kwargs(sh, port, env_pairs, experiment, trace_uc,
                             warehouse_id, inactivity_minutes, apx_version))
    verb = "fresh sandbox" if result.created else "relaunched"
    click.echo(f"{verb} {result.sandbox.name}; server ready on sandbox port {result.remote_port}")


@sandbox.command("down")
@click.argument("spec", default=None, required=False, metavar="PROJECT")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace.")
@_sandbox_registry_options
def sandbox_down(spec: str | None, profile: str | None,
                 no_registry: bool, strict_registry: bool) -> None:
    """Delete the launcher-created sandbox and local state. Never deletes anything else."""
    from . import _sandbox_host as sh

    project = _sandbox_project(spec)
    deleted = sh.down(project, client=_sandbox_client(profile))
    if deleted is None:
        click.echo("nothing recorded for this project")
    else:
        _record_sandbox_preview(
            "down", project=project, sandbox_name=deleted, version=None,
            profile=profile, skip=no_registry, strict=strict_registry)
        click.echo(f"deleted sandbox {deleted} and cleared local state")


@sandbox.command("forward")
@click.argument("spec", default=None, required=False, metavar="PROJECT")
@click.option("--local-port", type=int, default=0,
              help="Loopback port to listen on. Default: the SDK picks a free one.")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace.")
def sandbox_forward(spec: str | None, local_port: int, profile: str | None) -> None:
    """Forward the sandbox server to 127.0.0.1 (owner-only). Blocks until Ctrl-C."""
    from . import _sandbox_host as sh

    project = _sandbox_project(spec)
    state = sh.load_state(project)
    if state is None:
        raise click.ClickException("no sandbox recorded for this project; run `apx sandbox up` first")
    handle = _sandbox_client(profile).forward(state.sandbox_name, state.remote_port, local_port=local_port)
    click.echo(f"{handle.url} -> sandbox port {state.remote_port} (owner-only tunnel; Ctrl-C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        handle.close()


@main.group(cls=_ApxGroup)
def migrate() -> None:
    """Migrate Agent Bricks Supervisor Agents and Knowledge Assistants to apx-agent projects."""


@migrate.command("export-supervisor")
@click.argument("supervisor_agent_id")
@click.option("--profile", default=None,
              help="Databricks CLI profile to read the definition with.")
@click.option("--output", "-o", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Where to write the export JSON (default: supervisor-<id>.export.json).")
def migrate_export_supervisor(supervisor_agent_id: str, profile: str | None, output: Path | None) -> None:
    """Export a Supervisor Agent definition as normalized JSON (read-only) (#1514).

    Makes GET calls only: the Supervisor Agent, its tools, its routing
    examples and the knowledge sources of any Knowledge Assistant it uses.
    The export is the input to later `migrate` steps and carries a
    `format_version` field. Part of epic #1513.
    """
    from databricks.sdk.errors import NotFound

    from .migrate._supervisor import export_supervisor, supervisor_id

    ws = _require_sdk(profile)
    sid = supervisor_id(supervisor_agent_id)
    try:
        export = export_supervisor(ws.api_client, sid)
    except NotFound as exc:
        raise click.ClickException(
            f"Supervisor Agent {sid} not found — check the id and --profile.") from exc
    path = output if output is not None else Path(f"supervisor-{sid}.export.json")
    path.write_text(json.dumps(export, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    unreadable = sum(1 for entry in export["knowledge_assistant_sources"].values() if "error" in entry)
    click.echo(
        f"wrote {path}: {len(export['tools'])} tools, {len(export['examples'])} examples"
        f", {len(export['knowledge_assistant_sources'])} knowledge assistant(s)"
        + (f", {unreadable} with unreadable sources" if unreadable else ""))

@migrate.command("export-ka")
@click.option("--ka", "ka_ref", default=None,
              help="Knowledge Assistant id, resource name (knowledge-assistants/<id>), or display name.")
@click.option("--supervisor", "supervisor_ref", default=None,
              help="Supervisor Agent id, resource name, or display name: export the Knowledge Assistant tool attached to it.")
@click.option("--tool", "tool_id", default=None,
              help="With --supervisor: the supervisor tool id, when several Knowledge Assistant tools exist.")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write the JSON export to this path (default: stdout).")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace.")
def migrate_export_ka(ka_ref: str | None, supervisor_ref: str | None, tool_id: str | None,
                      output: Path | None, profile: str | None) -> None:
    """Export a Knowledge Assistant's definition as normalized JSON (read-only).

    Captures the description, instructions, examples and knowledge sources of a
    standalone Knowledge Assistant (--ka) or of one attached to a Supervisor
    Agent (--supervisor, optionally --tool). Every knowledge source is
    classified as files (a UC volume), index, or file_table. Only GET calls are
    made; the source agent is never modified.
    """
    if (ka_ref is None) == (supervisor_ref is None):
        raise click.UsageError("pass exactly one of --ka or --supervisor")
    from .migrate import export_knowledge_assistant

    ws = _require_sdk(profile)
    try:
        export = export_knowledge_assistant(ws, ka=ka_ref, supervisor=supervisor_ref, tool_id=tool_id)
    except (ValueError, LookupError) as exc:
        raise click.ClickException(str(exc)) from exc
    payload = json.dumps(export, indent=2) + "\n"
    if output is None:
        click.echo(payload, nl=False)
        return
    output.write_text(payload)
    click.echo(f"Wrote {output}")


@migrate.command("ka-to-genie")
@click.option("--ka", "ka_ref", default=None,
              help="Standalone Knowledge Assistant id, resource name (knowledge-assistants/<id>), or display name.")
@click.option("--supervisor", "supervisor_ref", default=None,
              help="Supervisor Agent id, resource name, or display name: migrate the Knowledge Assistant tool attached to it.")
@click.option("--tool", "tool_id", default=None,
              help="With --supervisor: the supervisor tool id, when several Knowledge Assistant tools exist.")
@click.option("--from", "from_file", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Plan from a saved `migrate export-ka` JSON file instead of reading the workspace.")
@click.option("--warehouse", default=None,
              help="SQL warehouse id for the Genie Agent (required when the Knowledge Assistant has files sources).")
@click.option("--create", is_flag=True, default=False,
              help="Create the Genie Agent. Without it the command is a dry run: nothing is created.")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write the plan JSON to this path (default: stdout).")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace.")
def migrate_ka_to_genie(ka_ref: str | None, supervisor_ref: str | None, tool_id: str | None,
                        from_file: Path | None, warehouse: str | None, create: bool,
                        output: Path | None, profile: str | None) -> None:
    """Plan (dry run) or create the Genie Agent that replaces a Knowledge Assistant.

    A files-based (volume) Knowledge Assistant becomes one Genie Agent over
    the same volumes, called in Agent mode; an index-backed one becomes a
    Vector Search tool. The plan carries grounding rules for each tool so
    answers stay tied to the documents, and reports managed-volume limits and
    sources nothing can be generated for. The source agent is only read; the
    Genie Agent is created only with --create (a space already titled this is
    updated, never deleted).
    """
    from ._genie_space_as_code import GenieSpaceConfigError
    from ._genie_space_as_code import plan as plan_space
    from ._genie_space_as_code import push as push_space
    from .migrate import export_knowledge_assistant
    from .migrate.ka_tools import genie_space_config, plan_document_tools

    if from_file is not None:
        if ka_ref is not None or supervisor_ref is not None or tool_id is not None:
            raise click.UsageError("pass either --from or --ka/--supervisor, not both")
        try:
            export = json.loads(from_file.read_text())
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"cannot read {from_file}: {exc}") from exc
        if not isinstance(export, dict) or "knowledge_sources" not in export:
            raise click.ClickException(f"{from_file} is not a `migrate export-ka` JSON export")
    else:
        if (ka_ref is None) == (supervisor_ref is None):
            raise click.UsageError("pass exactly one of --ka or --supervisor")

    ws = _require_sdk(profile)
    if from_file is None:
        try:
            export = export_knowledge_assistant(ws, ka=ka_ref, supervisor=supervisor_ref, tool_id=tool_id)
        except (ValueError, LookupError) as exc:
            raise click.ClickException(str(exc)) from exc

    tool_plan = plan_document_tools(export, warehouse_id=warehouse)
    result: dict[str, Any] = {
        "knowledge_assistant": {"name": export.get("name"), "display_name": export.get("display_name")},
        "genie_space": tool_plan["genie_space"],
        "vector_search_tools": tool_plan["vector_search_tools"],
        "blockers": tool_plan["blockers"],
    }
    if tool_plan["genie_space"] is not None and warehouse is None:
        raise click.UsageError(
            "--warehouse is required: the Knowledge Assistant has files sources "
            "and a Genie Agent needs a SQL warehouse"
        )
    try:
        config = genie_space_config(tool_plan)
    except GenieSpaceConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    if config is not None:
        try:
            outcome = push_space(ws, config) if create else plan_space(ws, config)
        except GenieSpaceConfigError as exc:
            if not create:
                result["blockers"].append(str(exc))
            else:
                raise click.ClickException(str(exc)) from exc
        else:
            result["genie_action"] = outcome.action
            if outcome.space_id:
                result["space_id"] = outcome.space_id
            if outcome.matched_by:
                result["matched_by"] = outcome.matched_by
    elif create:
        click.echo("no Genie Agent to create: the Knowledge Assistant has no files sources", err=True)

    payload = json.dumps(result, indent=2) + "\n"
    if output is None:
        click.echo(payload, nl=False)
    else:
        output.write_text(payload)
        click.echo(f"Wrote {output}")
    if not create and config is not None:
        click.echo("dry run: nothing was created; pass --create to create the Genie Agent", err=True)


@migrate.command("plan")
@click.argument("export", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--warehouse", default=None,
              help="SQL warehouse id for the Genie Agent generated over Knowledge Assistant files sources.")
@click.option("--output-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Directory for mapping.json, mapping.md and instructions.md (default: the current directory).")
def migrate_plan(export: Path, warehouse: str | None, output_dir: Path | None) -> None:
    """Plan the tool mapping from a saved migrate export (offline) (#1516).

    Reads the normalized JSON written by `migrate export-supervisor` or
    `migrate export-ka` and maps every source tool to an apx-agent or Agent
    Bricks binding, rewriting the instructions to the new tool ids and
    emitting the generated Knowledge Assistant document tools with their
    grounding rules. Writes mapping.json, mapping.md and instructions.md.
    Makes no API calls. Exits 2 with a blocker list when any tool type needs
    a human decision (external MCP connections, apps, tables, dashboards).
    """
    from .migrate.plan import PLAN_FORMAT_VERSION, plan_migrate, render_mapping_md

    try:
        parsed = json.loads(export.read_text())
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"cannot read {export}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise click.ClickException(f"{export} is not a `migrate export` JSON object")
    try:
        plan = plan_migrate(parsed, warehouse_id=warehouse)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    out_dir = output_dir if output_dir is not None else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {
        "mapping.json": json.dumps(plan, indent=2, sort_keys=True) + "\n",
        "mapping.md": render_mapping_md(plan),
        "instructions.md": plan["agent"]["instructions"],
    }
    for name, content in written.items():
        (out_dir / name).write_text(content, encoding="utf-8")
    click.echo(
        f"wrote {out_dir}/mapping.json, mapping.md, instructions.md: "
        f"{len(plan['tools'])} tool(s) mapped, plan format {PLAN_FORMAT_VERSION}"
    )
    if plan["blockers"]:
        click.echo(f"\n{len(plan['blockers'])} blocker(s) need a human decision:", err=True)
        for blocker in plan["blockers"]:
            click.echo(f"  - `{blocker['source_tool_id']}` ({blocker['source_tool_type']}): "
                       f"{blocker['reason']}", err=True)
        sys.exit(2)


@migrate.command("apply")
@click.argument("mapping", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--project", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Target apx-agent project directory (default: the current directory).")
def migrate_apply(mapping: Path, project: Path | None) -> None:
    """Apply a reviewed migrate plan to an apx-agent project (#1518).

    Reads mapping.json (written by `migrate plan`, plan format 1) and writes
    it into an existing apx scaffold: the rewritten instructions, the
    generated Knowledge Assistant document tools and the turn limit go into
    agent.py, the platform bindings into agent.toml [[tools]], and the
    generated Genie Agent into genie-spaces/<name>.json, ready for
    `apx-agent genie-space push`. Refuses a plan with unresolved blockers.
    Idempotent: a rerun with the same plan changes nothing, and TOML
    formatting outside the values being set is preserved. Offline: apply
    makes no API calls and writes only the target project.
    """
    from .migrate.apply import apply_plan

    try:
        parsed = json.loads(mapping.read_text())
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"cannot read {mapping}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise click.ClickException(f"{mapping} is not a `migrate plan` mapping.json object")
    target = project if project is not None else Path.cwd()
    try:
        outcome = apply_plan(parsed, target)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    for change in outcome.changes:
        click.echo(f"applied: {change}")
    for note in outcome.pending:
        click.echo(f"pending: {note}")
    if not outcome.changes and not outcome.pending:
        click.echo(f"{target}: already matches the plan; nothing to do")
    elif outcome.pending:
        click.echo(
            f"\n{len(outcome.pending)} pending step(s) above; resolve them and rerun "
            "`migrate apply`. Verify with `apx-agent doctor` in the project.",
            err=True,
        )


@migrate.command("check")
@click.argument("project", type=click.Path(file_okay=False, path_type=Path), default=Path("."), required=False)
@click.option("--plan", "plan_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="The plan to check against (default: <project>/mapping.json).")
@click.option("--parity", "parity_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Optional parity results JSON from the comparison step.")
def migrate_check(project: Path, plan_path: Path | None, parity_path: Path | None) -> None:
    """Run static acceptance checks on a migrated project (offline) (#1519).

    Reads the plan (mapping.json from `migrate plan`) and the project's
    agent.toml, agent.py and pyproject.toml: every planned tool is bound, the
    instructions use the new tool ids (not the old source names), the user API
    scopes are declared and the runtime version pin is present. Unmapped tools
    fail unless they were explicitly accepted in
    <project>/migrate-accepted.json. Reads only — the project is never
    modified and no API calls are made. Exits 1 on failure; items that need a
    human look are WARN.
    """
    from ._doctor import Status
    from .migrate.check import check_migrated_project

    findings = check_migrated_project(project.resolve(), plan_path, parity_path=parity_path)
    for check in findings:
        click.echo(f"{check.status.value:<5}{check.name}: {check.detail}")
        if check.fix:
            click.echo(f"      fix: {check.fix}")
    counts = {status: sum(1 for c in findings if c.status is status)
              for status in (Status.OK, Status.WARN, Status.FAIL)}
    click.echo(f"\nmigrate check: {counts[Status.OK]} ok, {counts[Status.WARN]} warn, {counts[Status.FAIL]} fail")
    if counts[Status.FAIL]:
        sys.exit(1)


@migrate.command("preflight")
@click.argument("supervisor")
@click.option("--model", default="databricks-claude-sonnet-4-6", show_default=True,
              help="Chat model the migrated agent will declare; preflight checks its Unity Gateway service.")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Prompt path (default: migrate-preflight-prompt.md in the current directory).")
def migrate_preflight(supervisor: str, model: str, output: Path | None) -> None:
    """Read-only preflight for migrating a Supervisor Agent (#1522).

    SUPERVISOR is the supervisor's bare id or its full supervisor-agents/{id}
    name. Checks auth, access to the supervisor and each of its tools, and the
    Apps, warehouse and model prerequisites; each check prints its status and,
    on a failure, how to fix it. When everything passes, a filled-in
    coding-agent prompt is written. Nothing in the workspace is modified.
    """
    from .migrate.preflight import PROMPT_FILENAME, run_preflight

    try:
        report = run_preflight(supervisor, model=model, output=output or Path(PROMPT_FILENAME))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    for check in report.checks:
        click.echo(f"{check.status.value:<5}{check.name}: {check.detail}")
        if check.fix:
            click.echo(f"      fix: {check.fix}")
    if not report.ok:
        sys.exit(1)
    click.echo(f"\nwrote {report.prompt_path}")


@migrate.command("parity")
@click.argument("dataset", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--supervisor", "supervisor_id", required=True,
              help="Source Supervisor Agent ID to compare against (read-only).")
@click.option("--current-url", required=True,
              help="Migrated apx-agent app or local dev server base URL (its /invocations endpoint).")
@click.option("--token", default=None, help="Databricks bearer token for --current-url.")
@click.option("--profile", default=None, help="Databricks CLI profile for the workspace client.")
def migrate_parity(dataset: Path, supervisor_id: str, current_url: str,
                   token: str | None, profile: str | None) -> None:
    """Compare a source Supervisor Agent with the migrated agent (read-only) (#1520).

    Alias of `handoff compare --parity`: sends each case's turns to both
    targets and reports per-route pass rate and latency, the regressed /
    fixed / both-fail counts and a per-case diff. Only the supervisor's
    serving endpoint is invoked; nothing on the source is modified.
    """
    from . import _handoff_compare
    from ._eval_datasets import eval_rows_from_file
    from .migrate.parity import echo_parity_report, run_parity_compare

    ws = _require_sdk(profile)
    try:
        report = run_parity_compare(
            ws, eval_rows_from_file(dataset), supervisor_id=supervisor_id,
            dataset=str(dataset), current_url=current_url, token=token,
        )
    except _handoff_compare.HandoffCompareError as exc:
        raise click.ClickException(str(exc)) from exc
    except RuntimeError as exc:  # token resolution failure
        raise click.ClickException(str(exc)) from exc
    echo_parity_report(report)


# Names the navigation tests import. ``main`` is the real Click root.
cli = main
_w = _require_sdk
_resolve_workspace = _connect_workspace
_is_interactive = _stdio_is_interactive


if __name__ == "__main__":
    main()
