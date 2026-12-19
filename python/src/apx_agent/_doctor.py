"""Environment diagnostics for the apx CLI.

The *facts* layer behind `apx-agent doctor` and the inline preflights in cli.py.
Each `check_*` function inspects one thing and returns a `Check`. cli.py owns
presentation; this module owns what's wrong and how to fix it. References to
cli helpers (`_detect_target`, `_databrickscfg_profiles`) are lazy imports so
this module has no import-time dependency on cli (cli imports this module).
"""

from __future__ import annotations

import enum
import importlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from ._models import AgentConfig, QueryIdentityConfig, TenantSqlConfig

if TYPE_CHECKING:
    from ._agents import BaseAgent
    from ._resources import ServiceBinding

MIN_PYTHON = (3, 11)

_INDEX_ENV_VARS = ("UV_INDEX_URL", "UV_DEFAULT_INDEX", "PIP_INDEX_URL")

# The only hosts a public-PyPI uv.lock resolves packages from. Anything else
# in an index (`registry = ...`) or package-download (`url = ...`) entry is a
# mirror `cli._sanitize_uv_lock` has no rewrite rule for (#416).
_PUBLIC_PYPI_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
_LOCK_URL_RE = re.compile(r'(?:registry|url) = "https://([^/"]+)')
_PYPI_PROXY_HOST_RE = re.compile(
    r"pypi-proxy\.[A-Za-z0-9-]+\.databricks\.com"
)


def _is_nonpublic_index(value: str | None) -> bool:
    if not value:
        return False
    return urlparse(value).hostname not in _PUBLIC_PYPI_HOSTS


def nonpublic_lock_hosts(lock_text: str) -> list[str]:
    """Index/download hosts in a uv.lock that are not public PyPI, sorted.

    Only ``registry = "https://..."`` and ``url = "https://..."`` entries are
    scanned — git sources (``git = "https://..."``) are not package indexes and
    stay out of scope. Shared by ``cli._warn_unknown_lock_mirrors`` and
    ``check_pypi_index``.
    """
    return sorted(
        {h for h in _LOCK_URL_RE.findall(lock_text) if h not in _PUBLIC_PYPI_HOSTS}
    )


class Status(enum.Enum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class Check:
    """One diagnostic result. `fix` is a copy-pasteable next step or None."""

    name: str
    status: Status
    detail: str
    fix: str | None = None


# ---------------------------------------------------------------------------
# Sub-agent reachability probe (issue #445)
#
# Lives here — not in _ui_probe — so the operate path (doctor, `agents
# status`, /readyz) shares one probe without importing the dev-UI modules.
# Mirrors _ui_probe._check_sub_agent: GET each declared sub-agent's
# /.well-known/agent.json, concurrently, with a short per-request timeout.
# ---------------------------------------------------------------------------

_SUB_AGENT_PROBE_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class SubAgentProbe:
    """Reachability of one declared sub-agent URL."""

    url: str  # as declared in config (may be a $VAR / ${VAR} env ref)
    reachable: bool
    name: str | None = None  # agent-card name when reachable
    error: str | None = None  # short reason when unreachable

    def as_dict(self) -> dict[str, str | bool]:
        """JSON shape shared by `agents status --json` and /readyz."""
        payload: dict[str, str | bool] = {"url": self.url, "reachable": self.reachable}
        if self.name is not None:
            payload["name"] = self.name
        if self.error is not None:
            payload["error"] = self.error
        return payload


def probe_sub_agents(
    sub_agents: list[str],
    *,
    timeout_s: float = _SUB_AGENT_PROBE_TIMEOUT_S,
    auth_headers: dict[str, str] | None = None,
) -> list[SubAgentProbe]:
    """Fetch each declared sub-agent's ``/.well-known/agent.json`` card.

    ``$VAR`` / ``${VAR}`` refs resolve the same way the runtime wiring does;
    an unset ref reports as unreachable rather than raising. URLs are probed
    concurrently with a short per-request timeout, so total wall time is
    roughly one ``timeout_s`` — callers (doctor, ``agents status``,
    ``/readyz``) stay snappy.
    """
    import asyncio

    import httpx

    from ._env import resolve_env_var

    async def _probe_one(client: httpx.AsyncClient, raw: str) -> SubAgentProbe:
        url = resolve_env_var(raw)
        if not url:
            return SubAgentProbe(
                url=raw,
                reachable=False,
                error="env ref resolved to empty — variable unset",
            )
        card_url = f"{url.rstrip('/')}/.well-known/agent.json"
        try:
            resp = await client.get(card_url, headers=auth_headers)
        except Exception as exc:
            return SubAgentProbe(url=raw, reachable=False, error=str(exc)[:160])
        if resp.status_code != 200:
            return SubAgentProbe(
                url=raw, reachable=False, error=f"HTTP {resp.status_code} from {card_url}"
            )
        try:
            card = resp.json()
        except Exception:
            card = None
        card_name = card.get("name") if isinstance(card, dict) else None
        return SubAgentProbe(
            url=raw,
            reachable=True,
            name=card_name if isinstance(card_name, str) else "",
        )

    async def _gather() -> list[SubAgentProbe]:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            return list(
                await asyncio.gather(*[_probe_one(client, raw) for raw in sub_agents])
            )

    return asyncio.run(_gather())


def run_checks(cwd: Path, *, online: bool, durable: bool = False) -> list[tuple[str, list[Check]]]:
    """Run all checks, grouped and ordered for presentation.

    `online=True` adds the live workspace round-trip; it is skipped when auth
    can't even be resolved (nothing to live-test).
    """
    from ._doctor_durable import one_import_per_run

    with one_import_per_run():
        return _run_checks(cwd, online=online, durable=durable)


def _run_checks(cwd: Path, *, online: bool, durable: bool) -> list[tuple[str, list[Check]]]:
    environment = [
        check_python_version(),
        check_apx_install(),
        check_uv(),
        check_pypi_index(cwd),
        check_databricks_cli(),
        check_uvicorn(),
    ]
    auth = check_databricks_auth()
    authentication = [auth]
    federation = check_apps_m2m_federation()
    if federation is not None:
        authentication.append(federation)
    if online:
        authentication.append(
            check_databricks_workspace(auth_ok=auth.status is Status.OK)
        )
        model_check = check_model_endpoint(cwd, auth_ok=auth.status is Status.OK)
        if model_check is not None:
            authentication.append(model_check)
        guardrails_check = check_gateway_guardrails(cwd, auth_ok=auth.status is Status.OK)
        if guardrails_check is not None:
            authentication.append(guardrails_check)
        apps_check = check_apps_enabled(auth_ok=auth.status is Status.OK)
        if apps_check is not None:
            authentication.append(apps_check)
    project = [
        check_project_layout(cwd),
        check_target(cwd),
        check_extras(cwd),
        check_databricks_yml(cwd),
    ]
    from ._inspection import _load_agent_config

    agent: BaseAgent | None = None
    try:
        agent_config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    except (ValueError, OSError) as exc:
        project.append(Check("Agent prerequisites", Status.FAIL, type(exc).__name__, "Fix the agent configuration."))
    else:
        agent_rows: list[Check] = []
        if agent_config is None or agent_config.target == "durable_agent_server":
            from contextlib import chdir  # noqa: PLC0415

            from .cli import _detect_module_spec, _load_finalized_agent  # noqa: PLC0415

            try:
                with chdir(cwd):
                    loaded = _load_finalized_agent(_detect_module_spec(cwd) or "agent:agent")
            except Exception as exc:  # reported, not raised: doctor keeps going
                agent_rows = [Check("agent.toml", Status.SKIP, f"agent not importable: {type(exc).__name__}: {exc}")]
            else:
                from ._settings import resolve_settings  # noqa: PLC0415

                agent = loaded
                # Check what deploy checks (_merged_config): the static agent.py read sees only literals (#1049).
                agent_config = resolve_settings(loaded, agent_config)
                agent_rows = _agent_toml_rows(cwd, loaded, agent_config)
        project.extend(check_agent_prerequisites(agent_config, online=online and auth.status is Status.OK,
                                                 session_store=_doctor_session_store(cwd, agent, agent_config)))
        image_check = check_agent_image(cwd, agent_config)
        if image_check is not None:
            project.append(image_check)
        project.extend(check_space_prerequisites(cwd, agent_config, online=online and auth.status is Status.OK, agent=agent))
        project.extend(agent_rows)
        from ._app_state import check_app_constants  # noqa: PLC0415

        app_constants = check_app_constants(agent, agent_config, cwd / "agent.py")
        if app_constants is not None:
            project.append(app_constants)
        identity_check = check_query_identity(agent_config)
        if identity_check is not None:
            project.append(identity_check)
        tenant_check = check_tenant_sql(agent, agent_config)
        if tenant_check is not None:
            project.append(tenant_check)
        tenant_grants = check_tenant_sql_grants(agent_config, auth_ok=auth.status is Status.OK, online=online)
        if tenant_grants is not None:
            project.append(tenant_grants)
    memory_check = check_memory_backend(cwd, auth_ok=auth.status is Status.OK)
    if memory_check is not None:
        project.append(memory_check)
    retention_check = check_memory_retention(cwd)
    if retention_check is not None:
        project.append(retention_check)
    pipeline_check = check_memory_pipeline(cwd, auth_ok=online and auth.status is Status.OK)
    if pipeline_check is not None:
        project.append(pipeline_check)
    lakebase_check = check_lakebase_deprecated(cwd)
    if lakebase_check is not None:
        project.append(lakebase_check)
    preview_lakebase_check = check_preview_lakebase(
        cwd, auth_ok=auth.status is Status.OK, online=online,
    )
    if preview_lakebase_check is not None:
        project.append(preview_lakebase_check)
    abac_check = check_abac_compute_floor(cwd, auth_ok=auth.status is Status.OK)
    if abac_check is not None:
        project.append(abac_check)
    uc_check = check_uc_data_source(cwd, auth_ok=auth.status is Status.OK)
    if uc_check is not None:
        project.append(uc_check)
    trace_grants_check = check_trace_table_grants(cwd, auth_ok=auth.status is Status.OK, online=online)
    if trace_grants_check is not None:
        project.append(trace_grants_check)
    gateway_tracing_check = check_gateway_tracing(
        cwd, auth_ok=auth.status is Status.OK, online=online
    )
    if gateway_tracing_check is not None:
        project.append(gateway_tracing_check)
    mlflow_tracing_check = check_mlflow_tracing_config(cwd)
    if mlflow_tracing_check is not None:
        project.append(mlflow_tracing_check)
    provenance_check = check_deploy_provenance(
        cwd, auth_ok=auth.status is Status.OK
    )
    if provenance_check is not None:
        project.append(provenance_check)
    project.extend(check_declared_tools(cwd, auth_ok=auth.status is Status.OK, online=online))
    from ._prompt_pins import check_prompt_grants, check_prompt_pins

    # The loaded agent's declared template values (#1350); None when the agent
    # did not load — template rows then warn "unverified" instead of failing.
    project.extend(check_prompt_pins(
        cwd, online=online, auth_ok=auth.status is Status.OK,
        prompt_variables=agent._prompt_variables if agent is not None else None,
    ))
    project.extend(check_prompt_grants(cwd, online=online, auth_ok=auth.status is Status.OK))
    sub_agents_check = check_sub_agents(cwd)
    if sub_agents_check is not None:
        project.append(sub_agents_check)
    a2a_trust_check = check_a2a_trust(cwd)
    if a2a_trust_check is not None:
        project.append(a2a_trust_check)
    groups = [
        ("Environment", environment),
        ("Authentication", authentication),
        ("Project", project),
    ]
    if durable:
        from ._doctor_durable import check_durable_readiness

        groups.append(("Durable readiness", check_durable_readiness(cwd)))
    return groups


def _doctor_session_store(cwd: Path, agent: BaseAgent | None, config: AgentConfig | None) -> str | None:
    """The bound store to probe; none when the agent or agent.toml can't say (their rows report why)."""
    if agent is None or config is None:
        return None
    from ._agent_toml import project_session_store  # noqa: PLC0415

    try:
        return project_session_store(cwd, agent, config)
    except (ImportError, ValueError):  # the agent.toml rows report this binding failure
        return None


def _agent_toml_rows(cwd: Path, agent: BaseAgent, config: AgentConfig | None) -> list[Check]:
    """agent.toml findings, with the plan compiled the way deploy does."""
    from . import _apps_authorization  # noqa: PLC0415

    try:
        from ._agent_toml import check_agent_toml  # noqa: PLC0415

        model = config.model if config is not None else AgentConfig.model_fields["model"].default
        identity = config.identity if config is not None else None
        plan = _apps_authorization.compile_authorization_plan(
            agent, model=model, agent_identity=identity)
        return check_agent_toml(cwd, agent, plan, config)
    except ImportError as exc:
        return [Check("agent.toml", Status.SKIP, f"needs the apx-agent[agentbricks] extra: {exc}",
                      "Install apx-agent[agentbricks] to check agent.toml.")]
    except ValueError as exc:
        return [Check("agent.toml", Status.FAIL, str(exc))]


def check_query_identity(config: AgentConfig | None) -> Check | None:
    """query_identity= (#1448): report the identity path; flag a claim path with no trusted callers."""
    qi = config.query_identity if config is not None else None
    if qi is None:
        return None
    label = "Identity"
    if qi.trusted_callers:
        claim_source = f"field {qi.claim_field!r}" + (
            f" or header {qi.claim_header!r}" if qi.claim_header else "")
        return Check(
            label, Status.OK,
            "per request: a trusted caller naming an external user or tenant → app service principal "
            f"+ custom identity claim ({claim_source}, warehouse {qi.warehouse_id}); "
            "a Databricks user → that user; anything else → app service principal",
        )
    dead = [name for name, value in (
        ("warehouse_id", qi.warehouse_id),
        ("claim_header", qi.claim_header),
        ("claim_field", qi.claim_field if qi.claim_field != "tenant_id" else None),
        ("claim_pattern", qi.claim_pattern if qi.claim_pattern != QueryIdentityConfig.model_fields["claim_pattern"].default else None),
        ("views", qi.views or None),
        ("base_tables", qi.base_tables or None),
    ) if value is not None]
    if dead:
        return Check(
            label, Status.FAIL,
            f"query_identity declares {', '.join(dead)} but trusted_callers is empty — no caller can "
            "name an external user or tenant, so the custom-claim path never runs",
            "Add the upstream callers to trusted_callers, or drop the claim settings.",
        )
    return Check(
        label, Status.OK,
        "per request: a Databricks user → that user; anything else → app service principal "
        "(no claim path declared)",
    )


def check_tenant_sql(agent: BaseAgent | None, config: AgentConfig | None) -> Check | None:
    """Tenant mode: every tool must be able to run with per-tenant credentials."""
    cfg = config.tenant_sql if config is not None else None
    if cfg is None:
        return None
    if agent is None:
        return Check("Tenant SQL", Status.SKIP, "agent not importable; tools not checked")
    from ._tenant_sql import tenant_tool_problems  # noqa: PLC0415

    problems = tenant_tool_problems(agent, cfg)
    if problems:
        return Check("Tenant SQL", Status.FAIL, "; ".join(problems),
                     "Use sql_tool(tenant=True) / Dependencies.TenantSql, or mark a tool tenant_safe.")
    return Check("Tenant SQL", Status.OK, f"all tools run with per-tenant credentials on warehouse {cfg.warehouse_id}")


_READ_PRIVILEGES = frozenset({"SELECT", "ALL_PRIVILEGES"})
# Warehouse permission levels that include CAN USE.
_WAREHOUSE_USE_LEVELS = frozenset({"CAN_USE", "CAN_MONITOR", "CAN_MANAGE", "IS_OWNER"})


def _read_grants(ws: Any, name: str, principal: str) -> list[str]:
    """Each read privilege ``principal`` holds on ``name``, with where it is granted.

    Effective privileges include those inherited from the schema and catalog, so a
    catalog- or schema-level ``SELECT`` covers the table just as a table grant does."""
    response = ws.grants.get_effective("TABLE", name, principal=principal)
    found: list[str] = []
    for assignment in response.privilege_assignments or []:
        for privilege in assignment.privileges or []:
            if privilege.privilege is not None and privilege.privilege.value in _READ_PRIVILEGES:
                origin = privilege.inherited_from_name
                where = f"{privilege.inherited_from_type.value.lower()} {origin}" if origin else "the table"
                found.append(f"{privilege.privilege.value} (granted on {where})")
    return found


def _can_use_warehouse(ws: Any, warehouse_id: str, principal: str) -> bool:
    """True when the warehouse ACL gives ``principal`` (or the ``users`` group) CAN USE or more."""
    acl = ws.warehouses.get_permissions(warehouse_id).access_control_list or []
    for entry in acl:
        if principal not in (entry.user_name, entry.group_name, entry.service_principal_name) and entry.group_name != "users":
            continue
        if any(p.permission_level is not None and p.permission_level.value in _WAREHOUSE_USE_LEVELS
               for p in entry.all_permissions or []):
            return True
    return False


def _tenant_grant_check(app_name: str, cfg: TenantSqlConfig, ws: Any) -> Check:
    from databricks.sdk.errors import NotFound, PermissionDenied  # noqa: PLC0415

    label = "Tenant SQL grants"
    try:
        sp_id = ws.apps.get(app_name).service_principal_client_id
    except NotFound:
        sp_id = None
    principals = ([("app SP", sp_id)] if sp_id else []) + (
        [("tenant principal", cfg.tenant_principal)] if cfg.tenant_principal else [])
    if not principals:
        return Check(label, Status.SKIP, f"{app_name!r} has no service principal yet and no tenant_principal is declared",
                     "Deploy the app, or set tenant_sql.tenant_principal, then re-run doctor --online.")
    over: list[str] = []
    missing: list[str] = []
    unverified: list[str] = []

    def read(name: str, principal: str) -> list[str] | None:
        try:
            return _read_grants(ws, name, principal)
        except PermissionDenied:
            unverified.append(name)
        except NotFound:
            missing.append(f"{name} not found")
        return None

    for table in cfg.base_tables:
        for who, principal in principals:
            over.extend(f"{who} {principal} holds {held} on base table {table}" for held in read(table, principal) or [])
    if cfg.tenant_principal:
        for view in cfg.views:
            held = read(view, cfg.tenant_principal)
            if held is not None and not held:
                missing.append(f"tenant principal lacks SELECT on view {view}")
        try:
            if not _can_use_warehouse(ws, cfg.warehouse_id, cfg.tenant_principal):
                missing.append(f"tenant principal has no CAN USE on warehouse {cfg.warehouse_id}")
        except PermissionDenied:
            unverified.append(f"warehouse {cfg.warehouse_id}")
    unverified = sorted(set(unverified))
    if over:
        return Check(label, Status.FAIL, "; ".join(over) + " — SQL run as that identity bypasses row-level filtering",
                     "Revoke SELECT / ALL PRIVILEGES on the base tables (or the schema or catalog that holds them) "
                     "from that principal; grant SELECT on the tenant-filtered views instead.")
    if missing or unverified:
        parts = missing + ([f"could not list grants on {', '.join(unverified)} (grants unverified)"] if unverified else [])
        fix = ("Doctor reads grants as the identity running it, not as the app or a tenant. "
               "Run it as an owner or a user with MANAGE on these objects, or check with SHOW GRANTS."
               if unverified else
               "Grant the tenant principal SELECT on each view and CAN USE on the warehouse; check the names.")
        return Check(label, Status.WARN, "; ".join(parts), fix)
    checked = ", ".join(f"{who} {principal}" for who, principal in principals)
    return Check(label, Status.OK,
                 f"no read grant on {len(cfg.base_tables)} base table(s) for {checked}"
                 + (f"; tenant principal can read {len(cfg.views)} view(s) and use the warehouse" if cfg.tenant_principal else ""))


def check_tenant_sql_grants(config: AgentConfig | None, *, auth_ok: bool, online: bool) -> Check | None:
    """Tenant mode: flag read grants on base tables that would bypass row-level filtering."""
    if config is None or config.tenant_sql is None:
        return None
    cfg = config.tenant_sql
    label = "Tenant SQL grants"
    if not cfg.base_tables and not cfg.views:
        return Check(label, Status.SKIP, "no tenant_sql.views or base_tables declared; grants not checked",
                     "List the tenant-filtered views and their base tables in tenant_sql to check grants.")
    if not auth_ok or not online:
        reason = "fix Databricks auth first" if not auth_ok else "run doctor --online to verify grants"
        return Check(label, Status.SKIP, f"skipped — {reason}")
    from ._defaults import _make_workspace_client  # noqa: PLC0415

    try:
        ws = _make_workspace_client()
    except Exception as exc:
        return Check(label, Status.SKIP, f"workspace client unavailable ({str(exc)[:120]})")
    try:
        return _tenant_grant_check(config.name, cfg, ws)
    except Exception as exc:  # reported, not raised: doctor keeps going
        return Check(label, Status.WARN, f"could not verify tenant grants ({str(exc)[:120]})",
                     "Doctor reads grants as the identity running it; confirm it can read the app and these objects.")


def check_python_version() -> Check:
    major, minor, micro = sys.version_info[:3]
    version = f"{major}.{minor}.{micro}"
    if (major, minor) >= MIN_PYTHON:
        return Check("Python", Status.OK, version, None)
    return Check(
        "Python",
        Status.FAIL,
        f"{version} — apx-agent requires Python >= "
        f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        f"Install Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ "
        "(e.g. `uv python install 3.12`) and recreate the venv.",
    )


def check_apx_install() -> Check:
    try:
        version = importlib.metadata.version("apx-agent")
        return Check("apx-agent install", Status.OK, f"version {version}", None)
    except importlib.metadata.PackageNotFoundError:
        return Check(
            "apx-agent install", Status.OK, "dev (editable install)", None
        )


def check_uv() -> Check:
    if shutil.which("uv"):
        return Check("uv", Status.OK, "found", None)
    return Check(
        "uv",
        Status.WARN,
        "not found — used by `uv sync` and the scaffold dev loop",
        "Install uv: curl -LsSf https://astral.sh/uv/install.sh | sh",
    )


def check_pypi_index(cwd: Path) -> Check:
    """Flag non-public package hosts in uv.lock or an index env var.

    A `uv.lock` pinned to a recognized organization proxy fails ``uv sync``
    for external users and deployed Apps (the blocking case) — FAIL, and
    ``apx-agent agents deploy`` sanitizes it. Any *other* non-public registry/download
    host may be reachable for the target environment, so it is a WARN. A
    non-public index environment variable is also a WARN: local proxy access
    is valid, but the committed lock must remain portable.
    """
    lock = cwd / "uv.lock"
    try:
        if lock.exists():
            lock_text = lock.read_text()
            lock_hosts = nonpublic_lock_hosts(lock_text)
            if any(_PYPI_PROXY_HOST_RE.fullmatch(host) for host in lock_hosts):
                return Check(
                    "PyPI index",
                    Status.FAIL,
                    "uv.lock pins packages to a recognized internal proxy — "
                    "the endpoint is intentionally omitted; it is unreachable for "
                    "external users and "
                    "deployed Apps, so `uv sync`/deploy will fail off the corp network",
                    "Use the organization-approved proxy only for local resolution "
                    "and keep the committed uv.lock on public PyPI (`apx-agent agents deploy` "
                    "also sanitizes recognized mirrors before bundling).",
                )
            if lock_hosts:
                return Check(
                    "PyPI index",
                    Status.WARN,
                    "uv.lock resolves packages from non-public host(s): "
                    f"{', '.join(lock_hosts)} — a deployed container's `uv sync` "
                    "will fail unless it can reach them, and `apx-agent agents deploy` "
                    "only rewrites recognized mirrors",
                    "Re-point the lock at public PyPI: unset any custom index "
                    "env vars, then `uv lock` to re-resolve.",
                )
    except OSError:
        pass

    nonpublic_env = next(
        (
            variable for variable in _INDEX_ENV_VARS
            if _is_nonpublic_index(os.environ.get(variable))
        ),
        None,
    )
    if nonpublic_env:
        return Check(
            "PyPI index",
            Status.WARN,
            f"{nonpublic_env} points at a non-public package index — valid for "
            "local access, but committed uv.lock files must remain on public PyPI",
            f"Use {nonpublic_env} only for local resolution; do not commit its "
            "endpoint in pyproject.toml or uv.lock.",
        )

    return Check("PyPI index", Status.OK, "public PyPI", None)


def check_databricks_cli() -> Check:
    path = shutil.which("databricks")
    if not path:
        return Check(
            "Databricks CLI",
            Status.WARN,
            "not found — needed for `apx-agent agents deploy`",
            "brew install databricks/tap/databricks  "
            "(or see docs.databricks.com/dev-tools/cli)",
        )
    try:
        out = subprocess.run(
            ["databricks", "--version"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        detail = (out.stdout or out.stderr or "found").strip().splitlines()[0]
    except (subprocess.SubprocessError, OSError):
        detail = "found"
    return Check("Databricks CLI", Status.OK, detail, None)


def check_uvicorn() -> Check:
    try:
        importlib.import_module("uvicorn")
        return Check("uvicorn", Status.OK, "installed", None)
    except ImportError:
        return Check(
            "uvicorn",
            Status.WARN,
            "not importable — required by `apx-agent agents run`",
            "uv add 'uvicorn[standard]'",
        )


def check_databricks_auth() -> Check:
    """Confirm a Databricks Config can be constructed (offline, no API call)."""
    try:
        from databricks.sdk.core import Config  # noqa: F401
    except Exception as e:  # SDK missing in a minimal install
        return Check(
            "Databricks auth",
            Status.FAIL,
            f"databricks-sdk not importable: {e}",
            "uv add databricks-sdk  (normally pulled in by apx-agent)",
        )

    from apx_agent.cli import _databrickscfg_profiles

    env_profile = os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if os.environ.get("DATABRICKS_HOST") and (
        os.environ.get("DATABRICKS_TOKEN")
        or os.environ.get("DATABRICKS_CLIENT_ID")
    ):
        return Check("Databricks auth", Status.OK, "credentials resolved from env", None)
    profiles = _databrickscfg_profiles()
    if env_profile:
        if not profiles or env_profile in profiles:
            return Check(
                "Databricks auth",
                Status.OK,
                f"credentials resolved from profile {env_profile}",
                None,
            )
        return Check(
            "Databricks auth",
            Status.FAIL,
            f"profile {env_profile!r} is not in ~/.databrickscfg",
            f"Pick a profile: DATABRICKS_CONFIG_PROFILE=<name> apx-agent ...  "
            f"(configured: {', '.join(profiles)})",
        )
    if len(profiles) == 1:
        return Check(
            "Databricks auth",
            Status.OK,
            f"credentials resolved from profile {profiles[0]}",
            None,
        )
    if profiles:
        return Check(
            "Databricks auth",
            Status.FAIL,
            "credentials unresolved — profile unset or ambiguous",
            "Pick a profile: DATABRICKS_CONFIG_PROFILE=<name> apx-agent ...  "
            f"(configured: {', '.join(profiles)})",
        )
    return Check(
        "Databricks auth",
        Status.FAIL,
        "no profiles in ~/.databrickscfg",
        "databricks auth login --host "
        "https://<your-workspace>.cloud.databricks.com  "
        "(or `databricks configure --token`)",
    )


def check_databricks_workspace(*, auth_ok: bool) -> Check:
    """Live round-trip: confirm the resolved token authenticates (online)."""
    if not auth_ok:
        return Check(
            "Workspace reachable",
            Status.SKIP,
            "skipped — fix Databricks auth first",
            None,
        )
    try:
        from databricks.sdk import WorkspaceClient

        client = WorkspaceClient()
        me = client.current_user.me()
        host = getattr(getattr(client, "config", None), "host", "") or "workspace"
        user = getattr(me, "user_name", None) or getattr(me, "userName", "user")
        return Check(
            "Workspace reachable", Status.OK, f"{user} @ {host}", None
        )
    except Exception as e:
        msg = str(e)
        lower = msg.lower()
        if "401" in msg or "invalid" in lower or "expired" in lower:
            return Check(
                "Workspace reachable",
                Status.FAIL,
                f"token rejected ({msg})",
                "Your token is expired or invalid — re-run "
                "`databricks auth login --host https://<workspace>...`",
            )
        if "403" in msg or "permission" in lower or "denied" in lower:
            return Check(
                "Workspace reachable",
                Status.FAIL,
                f"permission denied ({msg})",
                "Authenticated, but the principal lacks workspace access — "
                "confirm you targeted the right workspace.",
            )
        return Check(
            "Workspace reachable",
            Status.FAIL,
            f"could not reach workspace ({msg})",
            "Check the workspace host URL, your network/VPN, and TLS.",
        )


def _ai_gateway_model_service_name(model: str) -> str | None:
    """Resource name for ``GET /api/2.1/unity-catalog/{name}``, or None.

    That API requires ``model-services/{catalog}.{schema}.{id}``. A three-part
    UC name maps directly. A ``databricks-*`` foundation endpoint is the
    ``system.ai.<id>`` service ``get_llm`` sends.
    """
    from ._llm import model_service_name

    if model.startswith("model-services/"):
        return model
    service = model_service_name(model)
    return f"model-services/{service}" if service else None


def check_model_service(service: str, ws: Any, label: str | None = None) -> Check:
    """Look up one Unity Gateway model service and explain why it is unusable (#1267).

    A missing service, a missing ``EXECUTE`` grant and an unavailable Unity
    Gateway each get their own message rather than a generic serving-endpoint
    error. The lookup runs as the checking identity; the App service principal
    gets ``EXECUTE`` from the ``MODEL_SERVICE`` Apps resource at deploy.
    """
    from ._llm import explain_model_service_error

    label = label or f"Model service ({service})"
    try:
        found = ws.api_client.do("GET", f"/api/2.1/unity-catalog/model-services/{service}")
    except Exception as exc:
        detail = explain_model_service_error(service, exc)
        # An unclassified error (network, auth) is not proof the service is unusable.
        status = Status.WARN if detail.startswith(f"Model service {service} query failed") else Status.FAIL
        return Check(label, status, detail,
                     "Name an existing Unity Gateway model service in agent.py (`model=` or "
                     "foundation_model_tool). Apps model-service resources are Public Preview; "
                     f"deploy declares uc_securable {service} (MODEL_SERVICE, EXECUTE) for the "
                     "App service principal.")
    if not (isinstance(found, dict) and found.get("name")):
        return Check(label, Status.WARN, "model service lookup returned no name",
                     "Confirm the model service under Unity Gateway.")
    return Check(label, Status.OK, "model service exists and is reachable", None)


def _declared_settings(cwd: Path) -> "dict[str, Any] | Check":
    """Doctor's view of the agent settings declared in agent.py (3b-2, 3d), from an isolated
    import and only when the TOML is valid (the agent-config check reports an invalid one).
    A FAIL check if agent.py won't import."""
    from ._doctor_durable import effective_config_isolated
    from ._inspection import _load_agent_config

    settings: dict[str, Any] = {}
    try:
        _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    except Exception:  # noqa: BLE001 — an invalid TOML config is the agent-config check's to report
        return settings
    try:
        config = effective_config_isolated(cwd)
    except Exception as exc:  # noqa: BLE001 — doctor reports, never raises, on a broken agent.py
        return Check("Agent import", Status.FAIL, f"could not import agent.py: {type(exc).__name__}: {exc}",
                     "Fix the error in agent.py, then re-run apx-agent doctor.")
    for key in ("model", "service_policies"):
        if key not in settings and config is not None and key in config.model_fields_set:
            value = getattr(config, key)
            settings[key] = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    return settings


def check_model_endpoint(cwd: Path, *, auth_ok: bool) -> Check | None:
    """Verify the configured chat model is reachable through UC AI Gateway.

    Only runs when inside an apx project (reads `model` from pyproject.toml)
    and auth is available. Returns None when there's nothing to check.

    Looks the model up with ``GET /api/2.1/unity-catalog/{name}``. Newer SDK
    versions expose that as ``WorkspaceClient.ai_gateway.get_model_service``;
    this process pins a release that does not, so the call goes through
    ``api_client`` instead of an attribute the type stubs do not have. Does
    not call ``serving_endpoints.get``: the chat LLM is not a Model Serving
    endpoint.
    """
    if not auth_ok:
        return None
    if not _is_apx_project(cwd):
        return None
    settings = _declared_settings(cwd)
    if isinstance(settings, Check):
        return settings
    model: str | None = settings.get("model")
    if not model:
        return None
    label = f"Model service ({model})"
    service_name = _ai_gateway_model_service_name(model)
    if service_name is None:
        return Check(
            label, Status.WARN,
            f"chat model {model!r} is not a model-service name "
            "(expected catalog.schema.id); UC AI Gateway is still the client",
            "get_llm rewrites a databricks-* foundation endpoint to "
            "system.ai.<id> and sends any other name unchanged. This name is "
            "neither a model service nor that endpoint form.",
        )
    try:
        from databricks.sdk import WorkspaceClient
        ws = WorkspaceClient()
    except Exception as e:
        return Check(label, Status.WARN, f"could not verify model service ({e})",
                     "Model-service lookup failed — check auth and workspace access.")
    return check_model_service(service_name.removeprefix("model-services/"), ws, label)


def check_gateway_guardrails(cwd: Path, *, auth_ok: bool) -> Check | None:
    """Abstain: name the services whose guardrail policies need a UI check.

    External service policies are attached in the Unity Gateway UI. Rechecked
    2026-11-23: the external-policies page (updated 2026-11-18) says REST and
    Terraform attachment are unavailable; ``databricks-sdk`` 0.170.0
    ``ModelService`` has no policy field and ``ai_gateway`` has no
    service-policy method; Terraform ``databricks_ai_gateway_model_service``
    (registry page published 2026-11-23) manages routing only. Serving-endpoint
    ``AiGatewayGuardrails`` do not govern the Unity Catalog AI Gateway chat
    call. A runtime ``DENY`` or ``ASK`` is enforced by the gateway and is not
    visible here. Reporting OK would be a false pass, so this check WARNs,
    lists the bound model service plus every declared ``service_policies``
    attachment target, and calls no API.

    Returns None (nothing to check) unless: an apx project, auth is available,
    a ``model`` is declared, and the target is ``apps``. Never FAILs.
    """
    if not auth_ok or not _is_apx_project(cwd):
        return None
    settings = _declared_settings(cwd)
    if isinstance(settings, Check):
        return None  # an import failure is reported once, by check_model_endpoint
    model: str | None = settings.get("model")
    if not model:
        return None

    from apx_agent.cli import _detect_target
    if _detect_target(cwd).target != "apps":
        return None

    services = [_ai_gateway_model_service_name(model) or model]
    for attachment in settings.get("service_policies", {}).get("attachments", []):
        # Malformed entries are reported by the agent-config check.
        if "target_type" not in attachment or "target" not in attachment:
            continue
        target = f"{attachment['target_type']}:{attachment['target']}"
        if target not in services:
            services.append(target)

    return Check(
        f"AI Gateway guardrails ({model})", Status.WARN,
        "external service policy attachment is UI-only and is not readable "
        "through any API; serving-endpoint guardrails do not apply to the "
        "Unity Catalog AI Gateway chat call. DENY and ASK are enforced by "
        "the gateway at runtime and are not visible here. Unverified: "
        + ", ".join(services),
        "Attach each policy in the Unity Gateway UI: open AI Gateway, select "
        "the service, open Policies, and choose New policy with Guardrail "
        "type External. Set the phase and Log or Enforce. An ASK holds an "
        "MCP tool call for approval and blocks a model call, because a model "
        "service cannot pause. This check abstains rather than reporting a "
        "guardrail it cannot read back. See "
        "docs/safety/unity-gateway-external-guardrails.md.",
    )


def _data_source_from_agent_py(cwd: Path) -> "tuple[str, str] | None":
    """Read (catalog, schema) from a top-level ``agent.py`` data-agent call.

    Looks for ``DataAgent("cat", "sch", ...)`` / ``CoworkerAgent("cat", "sch", ...)``
    and returns the first two string args (positional or ``catalog=``/``schema=``).
    AST-based and best-effort — returns None if agent.py is absent or unparseable.
    """
    import ast

    agent_py = cwd / "agent.py"
    if not agent_py.exists():
        return None
    try:
        tree = ast.parse(agent_py.read_text())
    except Exception:
        return None
    targets = {"DataAgent", "CoworkerAgent"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name):
            fname = fn.id
        elif isinstance(fn, ast.Attribute):
            fname = fn.attr
        else:
            continue
        if fname not in targets:
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}

        def _str(v: "ast.expr | None") -> str:
            return v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else ""

        catalog = _str(node.args[0] if node.args else None) or _str(kw.get("catalog"))
        schema = _str(node.args[1] if len(node.args) > 1 else None) or _str(kw.get("schema"))
        if catalog and schema:
            return catalog, schema
    return None


def check_uc_data_source(cwd: Path, *, auth_ok: bool) -> Check | None:
    """Verify the UC catalog.schema a DataAgent / CoworkerAgent reads exists.

    The data source is the agent's constructor in agent.py
    (``DataAgent("main", "sales")`` / ``CoworkerAgent(...)``). A missing or
    inaccessible schema is the most common silent failure: the agent starts fine,
    every SQL query 403s, and the user sees "I can't find any data" with no clear
    diagnosis. Returns None without auth or when no data source is declared.
    """
    if not auth_ok:
        return None
    catalog, schema = _data_source_from_agent_py(cwd) or ("", "")
    if not catalog or not schema:
        return None
    fqn = f"{catalog}.{schema}"
    label = f"UC schema ({fqn})"
    try:
        from databricks.sdk import WorkspaceClient
        ws = WorkspaceClient()
        ws.schemas.get(full_name=fqn)
        return Check(label, Status.OK, "exists and readable", None)
    except Exception as e:
        msg = str(e)
        if "404" in msg or "does not exist" in msg.lower() or "not found" in msg.lower():
            return Check(
                label, Status.FAIL,
                f"schema not found: {fqn}",
                f"Confirm `{fqn}` exists in Unity Catalog and your principal has USE SCHEMA. "
                "Update the catalog/schema in agent.py to match.",
            )
        if "403" in msg or "permission" in msg.lower() or "denied" in msg.lower():
            return Check(
                label, Status.FAIL,
                f"permission denied on {fqn}",
                f"Grant USE CATALOG on `{catalog}` and USE SCHEMA on `{fqn}` to your principal.",
            )
        return Check(
            label, Status.WARN,
            f"could not verify schema ({msg})",
            "Schema lookup failed — check auth and Unity Catalog grants.",
        )


_TRACE_DESTINATION_TAG = "mlflow.experiment.databricksTraceDestinationPath"
_TRACE_TABLE_SUFFIXES = ("otel_spans", "otel_logs", "otel_metrics", "otel_annotations")
_TRACE_PRIVILEGES = frozenset({"SELECT", "MODIFY"})


def _local_experiment_id() -> str | None:
    """MLFLOW_EXPERIMENT_ID from the environment, else the project's .env (as deploy reads it)."""
    from_env = os.environ.get("MLFLOW_EXPERIMENT_ID")
    if from_env:
        return from_env
    env_file = Path.cwd() / ".env"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            if line.startswith("MLFLOW_EXPERIMENT_ID="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    return None


def _trace_table_grant_check(app_name: str, experiment_id: str, ws: Any) -> Check:
    """The app SP needs SELECT and MODIFY (named explicitly; ALL_PRIVILEGES is not enough)
    on each ``<prefix>_otel_*`` table of the experiment's UC trace destination."""
    from ._registry import held_privileges  # noqa: PLC0415

    label = "UC trace table grants"
    tags = ws.experiments.get_experiment(experiment_id=experiment_id).experiment.tags or []
    destination = next((t.value for t in tags if t.key == _TRACE_DESTINATION_TAG), None)
    parts = destination.split(".") if destination else []
    if len(parts) == 2:
        # MLflow's schema-level location: default table prefix, no annotations table.
        catalog, schema = parts
        prefix, suffixes = "mlflow_experiment_trace", _TRACE_TABLE_SUFFIXES[:3]
    elif len(parts) == 3:
        catalog, schema, prefix = parts
        suffixes = _TRACE_TABLE_SUFFIXES
    else:
        return Check(label, Status.SKIP, f"experiment {experiment_id} is not bound to a Unity Catalog trace location", None)
    from databricks.sdk.errors import NotFound  # noqa: PLC0415

    try:
        sp_id = ws.apps.get(app_name).service_principal_client_id
    except NotFound:
        sp_id = None
    if not sp_id:
        return Check(label, Status.SKIP, f"{app_name!r} has no service principal yet (deploy the app first)", None)

    def quoted(name: str) -> str:
        return ".".join(f"`{part}`" for part in name.split("."))

    failed: list[str] = []
    fixes: list[str] = []
    absent: list[str] = []
    for suffix in suffixes:
        table = f"{catalog}.{schema}.{prefix}_{suffix}"
        if not ws.tables.exists(full_name=table).table_exists:
            absent.append(table.rsplit(".", 1)[1])
            continue
        missing = sorted(_TRACE_PRIVILEGES - held_privileges(ws, "TABLE", table, sp_id))
        if missing:
            failed.append(f"{table.rsplit('.', 1)[1]} lacks {', '.join(missing)}")
            fixes.append(f"GRANT SELECT, MODIFY ON TABLE {quoted(table)} TO `{sp_id}`")
    if failed:
        return Check(
            label, Status.FAIL,
            f"app SP {sp_id} is missing trace privileges: {'; '.join(failed)} — traces will be dropped",
            "Redeploy with MLFLOW_TRACING_SQL_WAREHOUSE_ID set so apx grants them, or run:\n    "
            + "\n    ".join(fixes),
        )
    if absent:
        return Check(
            label, Status.WARN,
            f"tables not created yet: {', '.join(absent)}",
            "MLflow creates each table on its first trace. Re-run apx-agent doctor after the first traced request.",
        )
    return Check(label, Status.OK, f"app SP {sp_id} has SELECT and MODIFY on all {len(suffixes)} trace tables", None)


def check_trace_table_grants(cwd: Path, *, auth_ok: bool, online: bool) -> Check | None:
    """Verify the app SP can write UC trace tables; None when no experiment is local to check."""
    if not _is_apx_project(cwd):
        return None
    experiment_id = _local_experiment_id()
    if experiment_id is None:
        return None
    from ._inspection import _load_agent_config  # noqa: PLC0415

    try:
        cfg = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    except (ValueError, OSError):
        return None  # the agent-configuration check reports the parse failure
    if cfg is None:
        return None
    label = "UC trace table grants"
    if not auth_ok or not online:
        reason = "fix Databricks auth first" if not auth_ok else "run doctor --online to verify grants"
        return Check(label, Status.SKIP, f"skipped — {reason}", None)
    from ._defaults import _make_workspace_client  # noqa: PLC0415

    try:
        ws = _make_workspace_client()
    except Exception as exc:
        return Check(label, Status.SKIP, f"workspace client unavailable ({str(exc)[:120]})", None)
    try:
        return _trace_table_grant_check(cfg.name, experiment_id, ws)
    except Exception as exc:
        return Check(
            label, Status.WARN,
            f"could not verify trace table grants ({str(exc)[:120]})",
            f"Confirm experiment {experiment_id} exists and this identity can read it.",
        )


def _looks_denied(exc: Exception) -> bool:
    """True when an exception reads as access-denied (doctor style: denied is
    FAIL; an unavailable or unverifiable result is WARN)."""
    lower = str(exc).lower()
    return "permission" in lower or "denied" in lower or "403" in lower


def check_gateway_tracing(cwd: Path, *, auth_ok: bool, online: bool) -> Check | None:
    """Unity Gateway tracing baseline (#1483): routing + usage readability.

    Every apx-agent model call routes through Unity Gateway by construction
    (``get_llm`` always sets ``use_ai_gateway=True``), so the check reports
    that routing and verifies the governed record is readable: a one-row probe
    of ``system.ai_gateway.usage``. Denied → FAIL (the baseline cannot be
    read); offline, no warehouse, or otherwise unverifiable → WARN; readable →
    OK. Returns None outside an apx project or when no chat model is declared.
    """
    if not _is_apx_project(cwd):
        return None
    settings = _declared_settings(cwd)
    if isinstance(settings, Check):
        return None  # an import failure is reported once, by check_model_endpoint
    if not settings.get("model"):
        return None
    label = "Unity Gateway tracing"
    if not auth_ok or not online:
        reason = "fix Databricks auth first" if not auth_ok else "run doctor --online to verify"
        return Check(
            label, Status.WARN,
            "chat model calls route through Unity Gateway (/ai-gateway/mlflow/v1) "
            f"by construction; usage readability unverifiable — {reason}",
            "Run `apx-agent doctor --online` to verify this identity can read "
            "system.ai_gateway.usage, the governed baseline for model calls.",
        )
    from ._defaults import _make_workspace_client  # noqa: PLC0415
    from ._sql import run_sql  # noqa: PLC0415

    try:
        ws = _make_workspace_client()
    except Exception as exc:
        return Check(label, Status.WARN, f"workspace client unavailable ({str(exc)[:120]})", None)
    try:
        run_sql(
            ws, "SELECT request_id FROM system.ai_gateway.usage LIMIT 1",
            warm_up=False, poll_timeout_s=10.0,
        )
    except Exception as exc:
        if _looks_denied(exc):
            return Check(
                label, Status.FAIL,
                f"denied reading system.ai_gateway.usage ({str(exc)[:160]}) — the "
                "governed record of every model call is not readable by this identity",
                "A metastore admin can grant it: GRANT SELECT ON TABLE "
                "system.ai_gateway.usage TO `<principal>`.",
            )
        return Check(
            label, Status.WARN,
            f"could not verify gateway usage readability ({str(exc)[:120]})",
            "Confirm a SQL warehouse is reachable and system.ai_gateway.usage "
            "is readable. Unity Gateway tracing: docs/running/tracing.md.",
        )
    return Check(
        label, Status.OK,
        "chat model calls route through Unity Gateway and system.ai_gateway.usage "
        "is readable; gateway rows join the MLflow span tree by trace id when the "
        "unified trace table and gateway trace linking are enabled (admin, Beta)",
        None,
    )


def check_mlflow_tracing_config(cwd: Path) -> Check | None:
    """MLflow in-app spans, the detail layer for what the gateway cannot see.

    Reports the layer's configuration: MLflow installed and an experiment
    bound. UC trace-table grants have their own check
    (``check_trace_table_grants``). Not installed or no experiment → WARN;
    configured → OK. Returns None outside an apx project.
    """
    if not _is_apx_project(cwd):
        return None
    label = "MLflow tracing"
    from ._mlflow_tracing import is_mlflow_available  # noqa: PLC0415

    if not is_mlflow_available():
        return Check(
            label, Status.WARN,
            "MLflow is not installed — no in-app detail spans (tools, chains, "
            "handoffs); the Unity Gateway record still covers every model call",
            "Install the eval extra: pip install 'apx-agent[eval]'.",
        )
    experiment: str | None = None
    try:
        import tomllib  # noqa: PLC0415

        with (cwd / "pyproject.toml").open("rb") as f:
            experiment = tomllib.load(f).get("tool", {}).get("apx", {}).get("experiment")
    except Exception:
        pass  # an unreadable pyproject is the project-layout check's to report
    if not experiment:
        experiment = _local_experiment_id()
    if not experiment:
        return Check(
            label, Status.WARN,
            "MLflow installed but no experiment is configured — traces go to "
            "MLflow's currently-active experiment, which may not be the shared one",
            "Set [tool.apx] experiment = \"/Shared/<your-experiment>\" in "
            "pyproject.toml (or MLFLOW_EXPERIMENT_ID in the environment).",
        )
    return Check(label, Status.OK, f"MLflow installed; experiment {experiment}", None)


def check_sub_agents(cwd: Path) -> Check | None:
    """Probe each declared sub-agent's agent card (issue #445).

    Nothing on the operate path used to verify a declared sub-agent is
    reachable — a typo'd/dead URL stayed green through deploy and status while
    the orchestrator degraded at runtime. Returns None when cwd isn't an apx
    project or declares no ``sub_agents`` (nothing to check). Never FAILs —
    a down peer degrades the agent rather than killing it, and network
    flakiness must not redden doctor — so unreachable peers WARN with
    per-URL reasons.
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)  # settings declared on the agent count (3d)
    except Exception:
        return None
    if cfg is None or not cfg.sub_agents:
        return None
    probes = probe_sub_agents(cfg.sub_agents)
    unreachable = [p for p in probes if not p.reachable]
    if not unreachable:
        described = ", ".join(
            f"{p.url} ({p.name})" if p.name else p.url for p in probes
        )
        return Check(
            "Sub-agents", Status.OK, f"all {len(probes)} reachable: {described}", None
        )
    reasons = "; ".join(f"{p.url}: {p.error}" for p in unreachable)
    return Check(
        "Sub-agents",
        Status.WARN,
        f"{len(unreachable)}/{len(probes)} unreachable — {reasons}",
        "Verify each URL serves /.well-known/agent.json (peer deployed and "
        "running, no typo in sub_agents= on the agent); "
        "for $VAR refs, export the variable.",
    )


_AGENT_CARD_SUFFIX = "/.well-known/agent.json"


def _declared_app_peer_urls(cwd: Path) -> list[str] | None:
    """Resolved Databricks App peer URLs from ``sub_agents`` and bindings.

    Returns ``None`` when cwd is not an apx project or config cannot be
    loaded. An empty list means the project has no App peers to check.
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)  # settings declared on the agent count (3d)
    except Exception:
        return None
    if cfg is None:
        return None
    from ._apps_authorization import _is_apps_https_url  # noqa: PLC0415
    from ._env import resolve_env_var  # noqa: PLC0415

    raw_values = [*cfg.sub_agents, *(value if isinstance(value, str) else value.url for value in cfg.bindings.values())]
    peers: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        resolved = resolve_env_var(raw)
        if not resolved:
            continue
        url = resolved.rstrip("/")
        if url.endswith(_AGENT_CARD_SUFFIX):
            url = url[: -len(_AGENT_CARD_SUFFIX)]
        if not _is_apps_https_url(url) or url in seen:
            continue
        seen.add(url)
        peers.append(url)
    return peers


def check_a2a_trust(cwd: Path) -> Check | None:
    """WARN that A2A trust is per-hop user OBO, not SP-to-SP ``CAN_USE``.

    Issue #814: some app groups share one service principal, so an SP-to-SP
    ``CAN_USE`` grant is a self-grant and cannot establish trust. When the
    project declares Databricks App peers, confirm the documented trust
    path is user OBO and warn that ``CAN_USE`` is inapplicable in a shared-SP
    topology. Shared-SP cannot be ruled out from the project alone, so this
    is always a WARN when App peers exist. Never FAILs.
    """
    peers = _declared_app_peer_urls(cwd)
    if peers is None or not peers:
        return None
    listed = ", ".join(peers)
    return Check(
        "A2A trust",
        Status.WARN,
        f"{len(peers)} Databricks App peer(s); per-hop user OBO is the trust "
        f"boundary. SP-to-SP CAN_USE is a fallback for distinct-SP topologies "
        f"and is inapplicable where apps share one SP: {listed}",
        "Serve the caller behind the Apps gateway so X-Forwarded-Access-Token "
        "is forwarded each hop. Do not rely on SP-to-SP CAN_USE in a shared-SP "
        "app group. See docs/multi-agent/a2a.md.",
    )


def check_apps_m2m_federation() -> Check | None:
    """Warn when Apps M2M is half-configured without a client secret.

    Databricks Apps can use workload identity federation. apx's app principal
    path requires the injected ``DATABRICKS_CLIENT_ID`` +
    ``DATABRICKS_CLIENT_SECRET`` pair and will not silently treat federation
    without a secret as supported.
    """
    client_id = os.environ.get("DATABRICKS_CLIENT_ID")
    client_secret = os.environ.get("DATABRICKS_CLIENT_SECRET")
    if not client_id or client_secret:
        return None
    return Check(
        "Apps M2M identity",
        Status.WARN,
        "DATABRICKS_CLIENT_ID is set without DATABRICKS_CLIENT_SECRET; "
        "workload identity federation without a client secret is unsupported",
        "Use the Databricks Apps injected client id and secret (oauth-m2m). "
        "Do not fall back to DATABRICKS_TOKEN for the app principal.",
    )


def check_apps_enabled(*, auth_ok: bool) -> Check | None:
    """Verify Databricks Apps is enabled in this workspace.

    `apx-agent agents deploy --target apps` will fail immediately if Apps isn't
    enabled, but nothing warns you until deploy time. This check probes the
    Apps API early so `apx-agent doctor` can catch it before any code is
    bundled or uploaded. Returns None when auth isn't available.
    """
    if not auth_ok:
        return None
    try:
        from databricks.sdk import WorkspaceClient
        ws = WorkspaceClient()
        # Iterate once — lightest possible probe, no results needed.
        # A 404 or FEATURE_DISABLED means Apps is off.
        next(iter(ws.apps.list()), None)
        return Check("Databricks Apps", Status.OK, "enabled in this workspace", None)
    except Exception as e:
        msg = str(e)
        lower = msg.lower()
        if (
            "404" in msg
            or "feature" in lower
            or "disabled" in lower
            or "not enabled" in lower
            or "not available" in lower
        ):
            return Check(
                "Databricks Apps",
                Status.WARN,
                "Apps may not be enabled in this workspace",
                "Ask your workspace admin to enable Databricks Apps: apx deploys agents to Apps.",
            )
        # Any other error (network, auth) — don't fail the check hard
        return None


def check_deploy_provenance(cwd: Path, *, auth_ok: bool) -> Check | None:
    """Compare the latest deployed version's recorded git provenance to HEAD.

    Every deploy stamps ``apx.apps.git_sha`` / ``apx.git_dirty`` on the UC
    version it registers (issue #403); this check answers "does what's
    deployed match my working tree?". WARNs on drift (different commit) or a
    dirty-tree deploy; degrades to SKIP — never FAIL — when nothing is
    deployed yet, the project isn't a git repo, or UC can't be reached
    (offline). Returns None when cwd isn't an apx project, no UC name
    resolves, or auth isn't available (nothing to compare against).
    """
    if not auth_ok or not _is_apx_project(cwd):
        return None
    from ._apps_registry import (
        GIT_DIRTY_TAG,
        GIT_SHA_TAG,
        _uc_registry_context,
        tag_value,
    )
    from .cli import _git_head_sha, _resolve_project_uc_name

    uc_name = _resolve_project_uc_name(cwd)
    if uc_name is None:
        return None

    label = f"Deploy provenance ({uc_name})"
    head = _git_head_sha(cwd)
    if head is None:
        return Check(
            label, Status.SKIP, "not a git repo — no local commit to compare", None
        )
    try:
        from mlflow.tracking import MlflowClient

        with _uc_registry_context():
            client = MlflowClient()
            versions = client.search_model_versions(f"name='{uc_name}'")
            latest_summary = (
                max(versions, key=lambda v: int(v.version)) if versions else None
            )
            latest = (
                client.get_model_version(uc_name, str(latest_summary.version))
                if latest_summary else None
            )
    except Exception as e:
        # Offline / no UC access must never hard-fail doctor — degrade to a
        # "could not verify" notice.
        return Check(
            label, Status.SKIP, f"could not verify deployed provenance ({e})", None
        )
    if not versions or latest is None:
        return Check(label, Status.SKIP, "no deployed versions recorded yet", None)
    tags: dict = getattr(latest, "tags", None) or {}
    deployed_sha = tag_value(tags, GIT_SHA_TAG)
    if not deployed_sha:
        return Check(
            label, Status.SKIP,
            f"version {latest.version} has no recorded git provenance "
            "(deployed before provenance stamping)",
            "Re-deploy with this apx-agent version to stamp git provenance.",
        )
    if deployed_sha != head:
        return Check(
            label, Status.WARN,
            f"drift: deployed version {latest.version} is commit "
            f"{deployed_sha[:12]}, local HEAD is {head[:12]}",
            "Re-deploy to ship local HEAD, or check out the deployed commit "
            "to match what's live.",
        )
    if tag_value(tags, GIT_DIRTY_TAG) == "true":
        return Check(
            label, Status.WARN,
            f"deployed version {latest.version} matches HEAD {head[:12]} but "
            "was deployed from a tree with uncommitted changes",
            "Commit and re-deploy so the recorded commit is the code that shipped.",
        )
    return Check(
        label, Status.OK,
        f"deployed version {latest.version} matches local HEAD ({head[:12]})",
        None,
    )


def _is_apx_project(cwd: Path) -> bool:
    """True when cwd looks like an apx project: an apx TOML table, or an agent.py using apx_agent."""
    pyproject, agent_py = cwd / "pyproject.toml", cwd / "agent.py"
    try:
        text = pyproject.read_text() if pyproject.exists() else ""
        if "[tool.apx]" in text or "[tool.apx.deploy]" in text:
            return True
        return agent_py.is_file() and "apx_agent" in agent_py.read_text()
    except OSError:
        return False


def check_project_layout(cwd: Path) -> Check:
    if not _is_apx_project(cwd):
        return Check(
            "Project layout",
            Status.SKIP,
            f"{cwd} is not an apx project",
            "Run `apx-agent agents scaffold my-agent` to create one, then cd into it.",
        )
    from apx_agent.cli import _declares_durable, _detect_target, _run_module_for_layout

    target = _detect_target(cwd).target
    # A native project, or the flat agent.py + app.py layout, needs agent.py; the Apps launcher needs agent_server/.
    native = _declares_durable(cwd) or _run_module_for_layout(cwd) == "app:app"
    marker = "agent_server/" if target == "apps" and not native else "agent.py"
    if target == "apps" and not native:
        ok = (cwd / "agent_server").is_dir()
    else:
        ok = (cwd / "agent.py").exists()
    if ok:
        return Check("Project layout", Status.OK, f"{target} layout detected", None)
    return Check(
        "Project layout",
        Status.FAIL,
        f"pyproject declares an agent but {marker} is missing",
        "Re-run `apx-agent agents scaffold` or restore the agent entrypoint.",
    )


def check_target(cwd: Path) -> Check:
    if not _is_apx_project(cwd):
        return Check("Target", Status.SKIP, "not in an apx project", None)
    from apx_agent.cli import _detect_target, _read_apx_agent_config

    # _detect_target always returns "apps" (Model Serving was removed); no failure mode to surface.
    detected = _detect_target(cwd)
    from ._inspection import static_agent_setting

    runtime = static_agent_setting(cwd / "agent.py", "target") or _read_apx_agent_config(
        cwd / "pyproject.toml").get("target")
    if isinstance(runtime, str) and runtime:
        detail = (
            f"{detected.target} destination ({detected.reason}); "
            f"runtime {runtime}"
        )
    else:
        detail = f"{detected.target} destination ({detected.reason})"
    return Check("Target", Status.OK, detail, None)


def check_extras(cwd: Path) -> Check:
    if not _is_apx_project(cwd):
        return Check("Required extra", Status.SKIP, "not in an apx project", None)
    from apx_agent.cli import _declares_durable, _detect_target, _run_module_for_layout

    target = _detect_target(cwd).target
    if _declares_durable(cwd):
        module, label, fix = (
            "databricks_agentkit.runtime.app", "AgentKit native runtime",
            "uv add 'apx-agent[agentbricks]'",
        )
    elif _run_module_for_layout(cwd) != "app:app":  # the Apps launcher (agent_server/start_server.py)
        module, label, fix = (
            "mlflow.genai.agent_server",
            "mlflow.genai (eval extra)",
            "uv add 'apx-agent[eval]'  (or `uv sync --extra eval` in this project)",
        )
    else:
        module, label, fix = (
            "langchain",
            "langchain (required dep)",
            "uv sync  (langgraph/langchain are required deps of apx-agent)",
        )
    try:
        importlib.import_module(module)
        return Check("Required extra", Status.OK, f"{label} installed", None)
    except ImportError:
        return Check(
            "Required extra",
            Status.FAIL,
            f"{label} is not installed (needed for target {target})",
            fix,
        )


def check_databricks_yml(cwd: Path) -> Check:
    if not _is_apx_project(cwd):
        return Check("databricks.yml", Status.SKIP, "not in an apx project", None)
    if (cwd / "databricks.yml").exists():
        return Check("databricks.yml", Status.OK, "present", None)
    from ._inspection import _load_agent_config
    try:
        config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    except (ValueError, OSError):
        config = None  # The agent prerequisite check reports invalid declarations.
    apps_api = config is not None and config.deploy is not None and config.deploy.backend == "apps_api"
    if apps_api or (
        config is not None and config.target == "durable_agent_server"
        and (config.deploy is None or config.deploy.space is None)
    ):
        detail = "Apps API deployment does not require a Bundle" if apps_api else "native Agent Bricks deployment does not require a Bundle"
        return Check("databricks.yml", Status.SKIP, detail, None)
    return Check(
        "databricks.yml",
        Status.WARN,
        "missing — `apx-agent agents deploy --target apps` needs it",
        "Re-run `apx-agent agents scaffold <name> --target apps`.",
    )


def check_agent_prerequisites(
    config: AgentConfig | None, *, online: bool, ws: Any = None, provision_stores: bool = False,
    session_store: str | None = None, project_root: Path | None = None,
) -> list[Check]:
    """Read-only prerequisite rows, plus the Genie access rows deploy preflight needs (#1315).

    The Genie rows run on every backend the way the #1311 prompt-pin and
    prompt-grant rows do: the same check doctor runs, wired through the
    existing ``_require_prerequisites(...)`` calls in cli.py. They never
    prompt and never apply grants, and an agent with no Genie spaces adds no
    rows, so preflight is unchanged for it.
    """
    checks = _agent_prerequisite_checks(
        config, online=online, ws=ws, provision_stores=provision_stores,
        session_store=session_store, project_root=project_root,
    )
    if project_root is not None:
        from . import _genie_access  # noqa: PLC0415

        try:
            checks.extend(_genie_access.check_genie_access(
                project_root, online=online, auth_ok=online and ws is not None, ws=ws,
                app_name=config.name if config is not None else None))
        except Exception as exc:  # reported, not raised: preflight must not break on the Genie check
            checks.append(Check(
                "Genie access", Status.WARN,
                f"could not check Genie access ({type(exc).__name__}: {str(exc)[:120]})",
            ))
    return checks


def _agent_prerequisite_checks(
    config: AgentConfig | None, *, online: bool, ws: Any = None, provision_stores: bool = False,
    session_store: str | None = None, project_root: Path | None = None,
) -> list[Check]:
    """Read-only checks; native deployment may defer missing stores to its provisioner.

    ``session_store`` is the store the agent binds (``project_session_store``), never
    ``config.session``: a composite's config carries an auto-derived name it may not bind.

    ``project_root`` adds the prompt-pin and prompt-grant rows deploy preflight
    needs (#1311): a bad or unreachable pin fails the deploy the way it fails
    doctor. Rows report and skip offline; nothing is contacted without a
    workspace client."""
    if config is None:
        return []
    durable = config.target == "durable_agent_server"
    managed_memory = config.memory is not None and config.memory.type == "managed"
    if not durable and not managed_memory:
        return []
    fix_sdk = "Install/sync apx-agent[agentbricks] in the build environment and generated App dependencies."
    try:
        from databricks_agentkit import AgentKitClient
        if durable:
            from databricks_agentkit.runtime.app import DurableAgentServer
            from databricks_agentkit.runtime.auth import InvocationAuthPolicy
            from databricks_agentkit.runtime.tool_manifest import parse_user_auth
            from databricks_agentkit.langgraph.session_store import DatabricksSessionStoreSaver

            if not hasattr(InvocationAuthPolicy(), "user_required") or not callable(DurableAgentServer.recover) or not callable(DatabricksSessionStoreSaver):
                raise ImportError("incompatible AgentKit runtime")
            parse_user_auth({"auth": {"user": {"required": True}}})
    except (ImportError, AttributeError):
        return [Check("AgentKit SDK", Status.FAIL, "Required AgentKit APIs are missing or incompatible", fix_sdk)]
    checks = [Check("AgentKit SDK", Status.OK, "Required local SDK APIs are installed")]
    if project_root is not None:
        from ._prompt_pins import check_prompt_grants, check_prompt_pins  # noqa: PLC0415

        auth_ok = online and ws is not None
        checks.extend(check_prompt_pins(project_root, online=online, auth_ok=auth_ok))
        checks.extend(check_prompt_grants(project_root, online=online, auth_ok=auth_ok, app_name=config.name, ws=ws))
    probes: list[tuple[str, str, str | None]] = []
    if managed_memory:
        assert config.memory is not None
        probes.append(("Managed memory", "memory_stores", config.memory.store_name))
    if session_store is not None:
        probes.append(("Managed sessions", "session_stores", session_store))
    if config.deploy is not None and config.deploy.space is not None:
        probes.append(("App Space", "apps", config.deploy.space))
    if not probes:
        return checks
    if not online:
        checks.extend(Check(label, Status.SKIP, f"{name!r}: workspace availability unverified (offline or authentication unavailable)",
                            "Run doctor online with the intended workspace profile.") for label, _, name in probes)
        return checks
    try:
        if ws is None:
            from ._defaults import _make_workspace_client

            ws = _make_workspace_client()
        client = AgentKitClient(workspace_client=ws)
    except Exception:
        checks.append(Check("Agent workspace access", Status.FAIL, "Workspace availability unverified: authentication/client initialization failed",
                            "Authenticate to the intended workspace and rerun doctor."))
        return checks
    from databricks.sdk.errors import NotFound

    if managed_memory:
        assert config.memory is not None
        checks.append(_memory_store_capacity(client, config.memory.store_name))
    if session_store is not None:
        checks.append(_session_store_count(client))
    for label, resource, name in probes:
        if not name:
            checks.append(Check(label, Status.FAIL, "No store_name is declared", "Declare a managed store_name before deploying."))
            continue
        try:
            if resource == "apps":
                result = ws.apps.get_space(name)
            else:
                result = getattr(client, resource).get(name)
            if not isinstance(result.name, str) or not result.name:
                raise ValueError("resource response has no name")
        except Exception as exc:
            code = getattr(exc, "error_code", None)
            if code in {"FEATURE_DISABLED", "NOT_IMPLEMENTED", "UNIMPLEMENTED"}:
                detail = "Required feature is disabled or unavailable in this workspace"
                fix = "Ask the workspace administrator to verify preview enablement and regional availability for this capability."
            elif code in {"PERMISSION_DENIED", "UNAUTHENTICATED"}:
                detail = "Access denied; feature enablement is unverified"
                fix = "Verify the selected profile and permissions on the declared resource."
            elif isinstance(exc, NotFound) or isinstance(exc.__cause__, NotFound) or code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"}:
                if provision_stores and resource in {"memory_stores", "session_stores"}:
                    checks.append(Check(label, Status.WARN, f"{name!r}: store not provisioned yet; deployment will create it",
                                        "Agent Bricks deployment will create or resolve the declared store; provisioning must succeed before the app can run."))
                    continue
                detail = "Declared resource or API route was not found; feature enablement is unverified"
                fix = "Verify the store/space name and workspace. If the API is unavailable, ask the administrator to check preview availability."
            else:
                detail = "Workspace availability unverified: read-only probe failed"
                fix = "Check workspace connectivity and credentials, then rerun doctor."
            checks.append(Check(label, Status.FAIL, f"{name!r}: {detail}", fix))
        else:
            checks.append(Check(label, Status.OK, f"{name!r}: declared resource is readable with the checking identity; runtime write access is not proven"))
    return checks


# Databricks documents a hard cap of 50 managed memory stores per workspace (#1286).
# No service-level session-store limit is published, so doctor reports the visible
# session-store count as information only (#1293); it never warns or fails on the count.
MEMORY_STORE_CAP = 50
_MEMORY_STORE_WARN_AT = MEMORY_STORE_CAP - 5  # warn when 5 or fewer slots remain
MEMORY_STORE_DOCS = "https://docs.databricks.com/aws/en/agents/agent-memory/managed-memory"
MEMORY_STORE_CAP_FIX = (
    f"Delete unused memory stores, or contact your Databricks representative to raise the limit ({MEMORY_STORE_DOCS})."
)


def _memory_store_capacity(client: Any, store_name: str | None) -> Check:
    """Count workspace memory stores (all pages) against the documented cap."""
    label = "Memory store capacity"
    try:
        ids = {store.id for store in client.memory_stores.list()}
    except Exception:
        return Check(label, Status.WARN, "Could not list workspace memory stores; capacity is unverified",
                     "Any workspace user can list memory stores; check authentication, that the "
                     "Agent Memory Sessions preview is enabled, and that the API is available in this region.")
    count = len(ids)
    detail = f"{count} of {MEMORY_STORE_CAP} memory stores per workspace (counts stores visible to the checking identity)"
    if count < _MEMORY_STORE_WARN_AT:
        return Check(label, Status.OK, detail)
    if count >= MEMORY_STORE_CAP and store_name not in ids:
        return Check(label, Status.FAIL, f"{detail}; the workspace is at the cap and {store_name!r} cannot be created",
                     MEMORY_STORE_CAP_FIX)
    return Check(label, Status.WARN, f"{detail}; the workspace is near or at the cap", MEMORY_STORE_CAP_FIX)


SESSION_STORE_DOCS = "https://docs.databricks.com/aws/en/oltp/projects/manage-projects"


def _session_store_count(client: Any) -> Check:
    """Count workspace session stores (all pages); informational only — no service-level cap is published."""
    label = "Session stores"
    try:
        count = sum(1 for _ in client.session_stores.list())
    except Exception:
        return Check(label, Status.WARN, "Could not list workspace session stores; the count is unverified",
                     "Any workspace user can list session stores; check authentication and permissions, and that "
                     "the session-store API is available in this workspace.")
    return Check(label, Status.OK,
                 f"{count} session stores in this workspace (counts stores visible to the checking identity); "
                 "no service-level session-store limit is published — sessions per store and items per session "
                 f"follow Lakebase limits ({SESSION_STORE_DOCS})")


def check_agent_image(cwd: Path, config: AgentConfig | None) -> Check | None:
    """Check the dependencies that will be installed in the App image."""
    if config is None or (config.target != "durable_agent_server" and not (config.memory is not None and config.memory.type == "managed")):
        return None
    import tomllib
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    label = "Agent image dependencies"
    fix = "Add apx-agent[agentbricks] to project.dependencies, regenerate uv.lock, and rebuild the App."
    try:
        document = tomllib.loads((cwd / "pyproject.toml").read_text())
        requirements = [Requirement(raw) for raw in document.get("project", {}).get("dependencies", [])]
        declared = any(
            req.marker is None and (
                (canonicalize_name(req.name) == "apx-agent" and "agentbricks" in req.extras)
                or canonicalize_name(req.name) == "databricks-agentbricks"
            ) for req in requirements
        )
        if not declared:
            return Check(label, Status.FAIL, "Image dependencies do not unconditionally include AgentKit", fix)
        lock = cwd / "uv.lock"
        if not lock.exists():
            return Check(label, Status.WARN, "AgentKit is declared; resolved image version is unverified without uv.lock", fix)
        packages = tomllib.loads(lock.read_text()).get("package", [])
        versions = [p.get("version") for p in packages if canonicalize_name(p["name"]) == "databricks-agentbricks"]
        sdk_requirement = next(Requirement(raw) for raw in importlib.metadata.requires("apx-agent") or []
                               if canonicalize_name(Requirement(raw).name) == "databricks-agentbricks")
        if not versions or any(not version or version not in sdk_requirement.specifier for version in versions):
            return Check(label, Status.FAIL, "Image lock is missing a compatible databricks-agentbricks package", fix)
    except (OSError, ValueError, KeyError, StopIteration):
        return Check(label, Status.FAIL, "Could not verify the image dependency manifest/lock", fix)
    return Check(label, Status.OK, "Image declares AgentKit and locks a compatible version; installed image has not been executed")


_SPACE_DOCS = "https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building"
_PARTNER_AI_DOCS = "https://docs.databricks.com/aws/en/databricks-ai/partner-powered"
_CROSS_GEO_DOCS = "https://docs.databricks.com/aws/en/resources/databricks-geos#cross-geo-processing"
_VCS_PREFIXES = ("git+", "hg+", "svn+", "bzr+")
# App Space Beta regions from the governed-agentic-app-building page (#1069).
# GovCloud, GCP, and Azure China (Mooncake) are excluded there, not listed here.
_AWS_SPACE_REGIONS = frozenset({
    "ap-northeast-1", "ap-south-1", "ap-southeast-1", "ap-southeast-2",
    "eu-central-1", "eu-west-1", "us-east-1", "us-east-2", "us-west-1", "us-west-2",
})
_AZURE_SPACE_REGIONS = frozenset({
    "australiaeast", "brazilsouth", "canadacentral", "centralindia", "centralus",
    "eastus", "eastus2", "francecentral", "germanywestcentral", "japaneast",
    "northcentralus", "northeurope", "southcentralus", "southeastasia",
    "uksouth", "westeurope", "westus", "westus2",
})
_SPACE_REGION_FIX = (
    "Deploy from a workspace in a supported App Space Beta region. "
    f"GovCloud, GCP, and Azure China (Mooncake) are not supported: {_SPACE_DOCS}"
)


def check_space_partner_ai(ws: Any) -> Check:
    """App Space needs partner-powered AI features on; read the workspace-level setting.

    Reads ``SettingsAPI.llm_proxy_partner_powered_workspace.get()``. A read error is a
    WARN: doctor and preflight run as the local identity, which may not be a workspace admin.
    """
    from databricks.sdk.errors.base import DatabricksError

    label = "Partner-powered AI (workspace)"
    try:
        value = ws.settings.llm_proxy_partner_powered_workspace.get().boolean_val.value
    except DatabricksError as exc:
        return Check(label, Status.WARN, f"could not read the workspace setting ({type(exc).__name__}); enablement is unverified",
                     f"Ask a workspace admin to confirm it is on: {_PARTNER_AI_DOCS}")
    if value is True:
        return Check(label, Status.OK, "turned on for this workspace")
    if value is False:
        return Check(label, Status.FAIL, "turned off; App Space requires partner-powered AI features at account and workspace level",
                     f"Ask a workspace admin to turn it on: {_PARTNER_AI_DOCS}")
    return Check(label, Status.WARN, "the workspace setting returned no value; enablement is unverified",
                 f"Ask a workspace admin to confirm it is on: {_PARTNER_AI_DOCS}")


def _workspace_hostname(ws: Any) -> str | None:
    raw = getattr(getattr(ws, "config", None), "host", None)
    if not isinstance(raw, str):
        return None
    return urlparse(raw).hostname


def _host_region_refusal(hostname: str | None) -> str | None:
    """A gov, China, or GCP workspace host is unsupported even when the region read fails."""
    if hostname is None:
        return None
    host = hostname.lower()
    if host.endswith((".cloud.databricks.us", ".cloud.databricks.mil", ".azuredatabricks.us")):
        return f"GovCloud host {hostname!r} is not supported for App Space"
    if host.endswith((".databricks.azure.cn", ".azuredatabricks.cn")):
        return f"Azure China (Mooncake) host {hostname!r} is not supported for App Space"
    if host.endswith(".gcp.databricks.com"):
        return f"GCP host {hostname!r} is not supported for App Space"
    return None


def _summary_region_refusal(cloud: str, region: str) -> str | None:
    """None when ``cloud``/``region`` is on the App Space Beta list."""
    cloud_name = cloud.lower()
    region_name = region.lower()
    if region_name.startswith(("us-gov-", "usgov", "usdod")):
        return f"GovCloud region {region!r} is not supported for App Space"
    if region_name.startswith("china"):
        return f"Azure China (Mooncake) region {region!r} is not supported for App Space"
    if cloud_name == "gcp":
        return f"GCP region {region!r} is not supported for App Space"
    allowed = {"aws": _AWS_SPACE_REGIONS, "azure": _AZURE_SPACE_REGIONS}.get(cloud_name)
    if allowed is None or region_name not in allowed:
        return f"region {region!r} on {cloud!r} is not a supported App Space region"
    return None


def check_space_region(ws: Any) -> Check:
    """App Space Beta is regional: GovCloud and any region outside the Beta list fail closed.

    Cloud and region come from ``WorkspaceClient.metastores.summary()``. A GovCloud,
    Azure China, or GCP host fails before that read. An unreadable commercial
    workspace is a WARN, like the partner-powered AI setting: the local identity
    may not be allowed to read the metastore summary.
    """
    from databricks.sdk.errors.base import DatabricksError

    label = "App Space region"
    refusal = _host_region_refusal(_workspace_hostname(ws))
    if refusal is not None:
        return Check(label, Status.FAIL, refusal, _SPACE_REGION_FIX)
    try:
        summary = ws.metastores.summary()
        cloud, region = summary.cloud, summary.region
    except DatabricksError as exc:
        return Check(label, Status.WARN,
                     f"could not read the workspace region ({type(exc).__name__}); regional availability is unverified",
                     _SPACE_REGION_FIX)
    if not isinstance(cloud, str) or not isinstance(region, str) or not cloud or not region:
        return Check(label, Status.WARN, "the workspace summary returned no cloud or region; regional availability is unverified",
                     _SPACE_REGION_FIX)
    refusal = _summary_region_refusal(cloud, region)
    if refusal is not None:
        return Check(label, Status.FAIL, refusal, _SPACE_REGION_FIX)
    return Check(label, Status.OK, f"{cloud} {region} is a supported App Space region")


def check_space_role(space: str, group: str | None, callers: list[str]) -> Check:
    """A role-required App Space acts with the role, not the calling user: refuse user-identity tools and hops (#1070).

    ``group`` is ``Space.assume_group_id``; ``callers`` are the plan's tools and
    sub-agent hops that run as the user (per-hop OBO).
    """
    label = "App Space role"
    if group is None:
        return Check(label, Status.OK, f"{space!r} does not require a role; user-identity tools and hops run as the calling user (OBO)")
    if not callers:
        return Check(label, Status.OK, f"{space!r} requires the role of group {group!r}; no tools or sub-agent hops run as the user")
    return Check(label, Status.FAIL,
                 f"{space!r} requires the role of group {group!r}, so these would run with the role's permissions, "
                 "not the calling user's (OBO):\n" + "\n".join(f"  - {caller}" for caller in callers),
                 f"Deploy to an App Space that does not require a role, or run these as the app service principal: {_SPACE_DOCS}")


def _space_role_row(ws: Any, space: str, agent: BaseAgent | None, config: AgentConfig) -> Check:
    """Read the space's role; an unreadable space is a WARN, like the partner-powered AI setting."""
    from databricks.sdk.errors.base import DatabricksError

    from ._apps_authorization import _obo_callers, compile_authorization_plan

    label = "App Space role"
    if agent is None:
        return Check(label, Status.SKIP, "the agent did not import; its user-identity tools and hops were not inspected",
                     "Fix the agent import and rerun doctor.")
    try:
        plan = compile_authorization_plan(agent, model=config.model, agent_identity=config.identity)
    except ValueError as exc:
        return Check(label, Status.FAIL, f"the authorization plan did not compile: {exc}")
    try:
        group = ws.apps.get_space(space).assume_group_id
    except DatabricksError as exc:
        return Check(label, Status.WARN, f"could not read {space!r} ({type(exc).__name__}); whether it requires a role is unverified",
                     f"Ask the space admin whether the space requires a role: {_SPACE_DOCS}")
    return check_space_role(space, group, _obo_callers(plan))


def _off_proxy(url: str) -> bool:
    """A VCS URL, or a URL to a host other than public PyPI. ``file:`` URLs and paths are local."""
    return url.startswith(_VCS_PREFIXES) or urlparse(url).hostname not in {None, *_PUBLIC_PYPI_HOSTS}


def space_package_bypasses(source: Path, *, lock: bool) -> list[str]:
    """Install inputs in the uploaded ``source`` that would not go through the managed package proxies.

    Scans ``pyproject.toml`` (dependencies and ``[tool.uv]`` indexes/sources), ``requirements.txt``
    and, when the deploy ships it, ``uv.lock``. Raises ``ValueError`` on an unparseable manifest.
    """
    import tomllib

    from packaging.requirements import Requirement

    found: list[str] = []
    pyproject = source / "pyproject.toml"
    if pyproject.is_file():
        doc = tomllib.loads(pyproject.read_text())
        for raw in doc.get("project", {}).get("dependencies", []):
            url = Requirement(raw).url
            if url is not None and _off_proxy(url):
                found.append(f"pyproject.toml [project].dependencies: {raw}")
        uv = doc.get("tool", {}).get("uv", {})
        for key in ("index-url", "extra-index-url", "find-links"):
            values = uv.get(key, [])
            found += [f"pyproject.toml [tool.uv].{key}: {value}"
                      for value in ([values] if isinstance(values, str) else values) if _off_proxy(value)]
        found += [f"pyproject.toml [[tool.uv.index]]: {index['url']}" for index in uv.get("index", []) if _off_proxy(index["url"])]
        for name, spec in uv.get("sources", {}).items():
            found += [f"pyproject.toml [tool.uv.sources].{name}: {entry}" for entry in (spec if isinstance(spec, list) else [spec])
                      if "git" in entry or ("url" in entry and _off_proxy(entry["url"]))]
    requirements = source / "requirements.txt"
    if requirements.is_file():
        for number, line in enumerate(requirements.read_text().splitlines(), 1):
            text = re.sub(r"(^|\s)#.*", "", line).strip()  # pip comments need leading space; URL fragments stay
            if any(_off_proxy(token) for token in re.split(r"[\s=]+", text)):
                found.append(f"requirements.txt:{number}: {text}")
    lockfile = source / "uv.lock"
    if lock and lockfile.is_file():
        for number, line in enumerate(lockfile.read_text().splitlines(), 1):
            # Staging rewrites pypi-proxy hosts to public PyPI (cli._sanitize_uv_lock).
            hosts = [host for host in _LOCK_URL_RE.findall(line)
                     if host not in _PUBLIC_PYPI_HOSTS and not _PYPI_PROXY_HOST_RE.fullmatch(host)]
            if hosts or 'git = "' in line:
                found.append(f"uv.lock:{number}: {line.strip()[:200]}")
    return found


def check_space_prerequisites(
    cwd: Path, config: AgentConfig | None, *, online: bool, agent: BaseAgent | None = None,
) -> list[Check]:
    """App Space Beta workspace prerequisites apx can read, and the ones it cannot (#1069, #1070)."""
    if config is None or config.deploy is None or config.deploy.space is None:
        return []
    labels = ("Partner-powered AI (workspace)", "App Space region", "App Space role")
    if online:
        try:
            from ._defaults import _make_workspace_client

            ws = _make_workspace_client()
            checks = [check_space_partner_ai(ws), check_space_region(ws), _space_role_row(ws, config.deploy.space, agent, config)]
        except Exception as exc:  # reported, not raised: doctor keeps going
            checks = [Check(label, Status.WARN, f"could not create a workspace client ({type(exc).__name__})",
                            "Authenticate to the intended workspace and rerun doctor.") for label in labels]
    else:
        checks = [Check(label, Status.SKIP, "offline; the workspace was not read",
                        "Run doctor online with the intended workspace profile.") for label in labels]
    checks += [
        Check("Partner-powered AI (account)", Status.SKIP,
              "not checked automatically: AccountSettingsAPI.llm_proxy_partner_powered_account needs account-admin credentials",
              f"Confirm it is on in the account console: {_PARTNER_AI_DOCS}"),
        Check("Cross-Geo processing", Status.SKIP, "not checked automatically: the Databricks SDK exposes no setting to read it",
              f"If your workspace's Geo requires it, confirm Cross-Geo processing is on: {_CROSS_GEO_DOCS}"),
    ]
    label, fix = "Space package proxy", f"Install from PyPI through the managed proxy; custom package repositories aren't supported: {_SPACE_DOCS}"
    try:
        from .cli import _apx_git_requirement

        pyproject = cwd / "pyproject.toml"
        # Deploy builds this git dependency into a wheel and regenerates uv.lock from
        # the rewritten pyproject (#1069), so neither ships; the preflight still scans .build/.
        rewritten = _apx_git_requirement(pyproject.read_text()) if pyproject.is_file() else None
        found = [line for line in space_package_bypasses(cwd, lock=config.deploy.backend != "apps_api" and rewritten is None)
                 if line != f"pyproject.toml [project].dependencies: {rewritten}"]
    except (OSError, ValueError) as exc:
        checks.append(Check(label, Status.FAIL, f"could not read install inputs ({exc})", fix))
    else:
        detail = "install inputs bypass the managed package proxies:\n" + "\n".join(f"  - {line}" for line in found)
        checks.append(Check(label, Status.FAIL, detail, fix) if found
                      else Check(label, Status.OK, "install inputs resolve through PyPI; no VCS, direct-URL or custom-index entries"))
    return checks


def check_memory_backend(cwd: Path, *, auth_ok: bool) -> Check | None:
    """Check that the configured memory backend is reachable.

    Returns ``None`` when no memory config is present (nothing to check).
    Skips the live probe when auth is not available.
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)  # settings declared on the agent count (3d)
    except Exception:
        return None
    if cfg is None or cfg.memory is None:
        return None

    mem = cfg.memory
    if mem.type == "managed":
        return None  # Shared AgentKit prerequisite checks own this backend.
    label = "Memory backend"

    if not auth_ok:
        return Check(label, Status.SKIP, f"type={mem.type} — skipped (auth unavailable)", None)

    if mem.type == "inmemory":
        return Check(label, Status.OK, "inmemory (no external backend)", None)

    if mem.type == "lakebase":
        # Resolve ${ENV_VAR} the same way the runtime does — a config that only
        # *mentions* a host isn't reachable if the env var is unset (the scaffold
        # default is host="${LAKEBASE_HOST}").
        from ._wiring import _resolve_env_var  # noqa: PLC0415
        host = _resolve_env_var(mem.host) if mem.host else ""
        database = _resolve_env_var(mem.database) if mem.database else ""
        if not host or not database:
            return Check(
                label, Status.WARN,
                f"type=lakebase but host/database resolve to empty "
                f"(host={mem.host!r} database={mem.database!r}) — memory will "
                "degrade to in-process at runtime",
                "Set host + database in memory= on the agent; if either is a "
                "${ENV_VAR}, make sure the variable is exported.",
            )
        # Live reachability probe: build the same OAuth-token engine the
        # runtime uses and round-trip a
        # trivial query. Dispose the probe pool so the check doesn't leak it.
        engine = None
        try:
            from sqlalchemy import text  # noqa: PLC0415

            from ._defaults import _make_workspace_client  # noqa: PLC0415
            from ._lakebase_engine import build_lakebase_engine  # noqa: PLC0415
            ws = _make_workspace_client()
            engine = build_lakebase_engine(ws=ws, database=database, host=host)
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return Check(
                label, Status.OK,
                f"lakebase reachable: host={host} database={database}", None,
            )
        except Exception as exc:
            short = str(exc)[:120]
            return Check(
                label, Status.WARN,
                f"lakebase not reachable ({short})",
                "Check host/database and that this principal has Lakebase access.",
            )
        finally:
            if engine is not None:
                engine.dispose()

    return Check(label, Status.SKIP, f"unknown type {mem.type!r}", None)


def check_memory_retention(cwd: Path) -> Check | None:
    """Report the declared memory retention (#1090). Offline: config only.

    Lakebase shows the declared days (enforced by a delete pass at app start).
    Managed reports that the platform states no retention — apx invents none.
    In-memory has nothing to report (rows end with the process).
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)
    except Exception:
        return None
    if cfg is None or cfg.memory is None:
        return None
    mem = cfg.memory
    label = "Memory retention"
    if mem.type == "managed":
        return Check(label, Status.OK, "managed store: the platform states no retention; none applied", None)
    if mem.type != "lakebase":
        return None
    retention = mem.retention
    if retention is None:
        return Check(label, Status.OK, "none declared: memories are kept until deleted", None)
    parts = [f"{ns}={days}d" for ns, days in sorted(retention.namespaces.items())]
    if retention.default_days is not None:
        parts.append(f"default={retention.default_days}d")
    return Check(label, Status.OK, f"{', '.join(parts)} (delete pass runs at app start)", None)


def _memory_pipeline_pairs(ws: Any) -> set[tuple[str, str]]:
    """Every (session store, memory store) pair a memory pipeline connects, by store name."""
    from databricks_agentkit._api_client import _AgentBricksApiClient  # noqa: PLC0415

    client = _AgentBricksApiClient(workspace_client=ws)
    pairs: set[tuple[str, str]] = set()
    token = None
    while True:
        page = client.list_memory_pipelines(page_token=token)
        for item in page.get("memory_pipelines", []):
            pairs.add((str(item.get("session_store")).rsplit("/", 1)[-1],
                       str(item.get("memory_store")).rsplit("/", 1)[-1]))
        token = page.get("next_page_token")
        if not token:
            return pairs


def check_memory_pipeline(cwd: Path, *, auth_ok: bool) -> Check | None:
    """WARN when managed session and memory stores have no memory pipeline (ADR 0001).

    Without one, nothing distills sessions into long-term memory: only what the
    agent saves with its memory tools is remembered.
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)
    except Exception:
        return None
    if cfg is None or cfg.memory is None or cfg.session is None:
        return None
    if cfg.memory.type != "managed" or cfg.session.type != "managed":
        return None
    memory, session = cfg.memory.store_name, cfg.session.store_name
    if not memory or not session:
        return None
    label = "Memory pipeline"
    if not auth_ok:
        return Check(label, Status.SKIP, "skipped (offline or auth unavailable)", None)
    try:
        from ._defaults import _make_workspace_client  # noqa: PLC0415

        pairs = _memory_pipeline_pairs(_make_workspace_client())
    except Exception as exc:
        return Check(label, Status.SKIP, f"could not list memory pipelines ({str(exc)[:120]})", None)
    if (session, memory) in pairs:
        return Check(label, Status.OK, f"{session} -> {memory}", None)
    return Check(
        label, Status.WARN,
        f"no memory pipeline from session store {session!r} to memory store {memory!r}: "
        "sessions are not distilled into long-term memory",
        f"agentbricks memory pipeline create --session-store {session} --memory-store {memory} "
        "--instructions @memory-instructions.md --trigger scheduled",
    )


def check_lakebase_deprecated(cwd: Path) -> Check | None:
    """WARN when memory= or session= declares apx's deprecated Lakebase stores (ADR 0001).

    Offline: config only. The agent keeps working; the check names the move.
    """
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)
    except Exception:
        return None
    if cfg is None:
        return None
    from ._memory_wiring import LAKEBASE_DEPRECATION  # noqa: PLC0415

    kinds = [k for k, c in (("memory", cfg.memory), ("session", cfg.session))
             if c is not None and c.type == "lakebase"]
    if not kinds:
        return None
    fix = LAKEBASE_DEPRECATION
    if "session" in kinds:
        fix += (" Existing conversations, session state and pending approvals do not carry "
                "over to managed stores; plan a new-session cutover "
                "(docs/design/legacy-state-cutover.md).")
    return Check("Lakebase stores", Status.WARN,
                 f"{' and '.join(kinds)} type='lakebase' is deprecated", fix)


def check_preview_lakebase(cwd: Path, *, auth_ok: bool, online: bool) -> Check | None:
    """Preview data-branch readiness for projects that declare Lakebase data (#1318).

    Offline: WARN when the installed SDK has no postgres API (branches can't be
    created) or when stores are declared without a named project. Online: probe
    that the identity can read each declared Lakebase project — `preview up`
    creates and `preview down` deletes branches as this identity, so a read
    failure there fails the preview.
    """
    label = "Preview Lakebase branches"
    import click  # noqa: PLC0415

    from ._preview_lakebase import resolve_lakebase_targets  # noqa: PLC0415

    try:
        targets = resolve_lakebase_targets(cwd)
    except (click.ClickException, ValueError, OSError):
        return None  # a malformed [tool.apx] surface is reported by the config checks
    if not targets.projects and not targets.stores_declared:
        return None
    from databricks.sdk import WorkspaceClient  # noqa: PLC0415

    if not hasattr(WorkspaceClient, "postgres"):
        return Check(
            label, Status.WARN,
            "the installed databricks-sdk has no postgres API; preview data branches are unavailable",
            "Upgrade databricks-sdk in the project environment.",
        )
    if not targets.projects:
        return Check(
            label, Status.WARN,
            "Lakebase stores declared but no Lakebase project named; previews get no data branch",
            "Declare lakebase_instance resources or [tool.apx.preview] lakebase_projects.",
        )
    if not (online and auth_ok):
        return Check(
            label, Status.SKIP,
            f"{len(targets.projects)} declared project(s) — skipped (offline or auth unavailable)", None,
        )
    try:
        from ._defaults import _make_workspace_client  # noqa: PLC0415

        ws = _make_workspace_client()
        for project in targets.projects:
            ws.postgres.get_project(name=f"projects/{project}")
    except Exception as exc:  # any API failure means the preview would fail the same way
        short = str(exc)[:120]
        return Check(
            label, Status.WARN,
            f"identity cannot read the declared Lakebase project(s) ({short}); "
            "preview up creates and preview down deletes branches as this identity",
            "Grant the identity read access to the Lakebase project plus "
            "branch create/delete, then rerun doctor.",
        )
    projects = ", ".join(targets.projects)
    return Check(
        label, Status.OK,
        f"identity can read Lakebase project(s) {projects}; preview up/down "
        "creates and deletes data branches as this identity",
        None,
    )


def check_abac_compute_floor(cwd: Path, *, auth_ok: bool) -> Check | None:
    """ABAC runtime-floor check: when data= on the agent declares governed
    tags or policies, the SQL compute that will apply + evaluate them must be
    serverless or track a current DBR (>= 16.4). Protected tables fail closed
    on older runtimes — better surfaced here than mid-conversation.

    Returns ``None`` when no data-governance declaration exists.
    """
    label = "ABAC compute floor"
    if not _is_apx_project(cwd):
        return None
    try:
        from ._doctor_durable import effective_config_isolated  # noqa: PLC0415

        cfg = effective_config_isolated(cwd)  # settings declared on the agent count (3d)
    except Exception:
        return None
    if cfg is None or cfg.data is None:
        return None

    data = cfg.data
    n_tags = len(data.governed_tags)
    n_tables = len(data.tables)
    n_policies = sum(len(t.policies) for t in data.tables)
    declared = f"{n_tags} governed tags, {n_tables} tables, {n_policies} policies"

    if not auth_ok:
        return Check(label, Status.SKIP, f"{declared} — skipped (auth unavailable)", None)

    try:
        from ._defaults import _make_workspace_client  # noqa: PLC0415
        from ._sql import get_warehouse_id  # noqa: PLC0415
        ws = _make_workspace_client()
        # Mirror run_sql's resolution: session warehouse if declared, else
        # auto-discovery (which already prefers serverless).
        wh_id: str | None = None
        if cfg.session is not None and cfg.session.warehouse_id:
            wh_id = cfg.session.warehouse_id
        if wh_id is None:
            wh_id = get_warehouse_id(ws)
        wh = ws.warehouses.get(wh_id)
    except Exception as exc:
        return Check(
            label, Status.WARN,
            f"{declared} — could not resolve a SQL warehouse to verify "
            f"compute floor ({str(exc)[:120]})",
            "ABAC needs serverless or DBR 16.4+. Create/select a serverless "
            "warehouse (`apx-agent doctor` again after), or set warehouse_id "
            "in session= on the agent.",
        )

    if getattr(wh, "enable_serverless_compute", False):
        return Check(
            label, Status.OK,
            f"{declared} — warehouse {wh.name!r} is serverless (current DBR)", None,
        )

    channel = getattr(getattr(wh, "channel", None), "name", None)
    if channel is None:
        channel = str(getattr(getattr(wh, "channel", None), "value", "unknown"))
    if channel in ("CHANNEL_NAME_CURRENT", "CHANNEL_NAME_PREVIEW"):
        return Check(
            label, Status.OK,
            f"{declared} — warehouse {wh.name!r} is pro/classic on channel "
            f"{channel} (tracks current DBR ≥ 16.4)", None,
        )
    return Check(
        label, Status.WARN,
        f"{declared} — warehouse {wh.name!r} is pro/classic on channel "
        f"{channel}, which may pin a DBR below the ABAC floor (16.4). "
        "Protected tables fail closed on sub-floor runtimes.",
        "Switch the warehouse channel to Current, use a serverless warehouse, "
        "or confirm the pinned runtime is ≥ DBR 16.4 before deploying "
        "ABAC-protected tables.",
    )


_WORKSPACE_BOUND_KINDS = frozenset({
    "sql_warehouse",
    "genie_space",
    "vector_search_index",
    "serving_endpoint",
    "lakebase_instance",
})


def _resource_missing_in_workspace(kind: str, identifier: str, exc: Exception) -> str:
    """Doctor detail when a host-bound resource is not readable here.

    Callers keep this a WARN: doctor runs as the local identity, so a 404 may mean no access, not another workspace.
    """
    short = str(exc)[:120]
    if kind in _WORKSPACE_BOUND_KINDS:
        return (
            f"{identifier} not found or not accessible in this workspace ({short}). "
            "The forwarded OBO token cannot leave the app workspace"
        )
    return f"not found or not accessible ({short})"


def check_apps_service_principal(app_name: str, ws: Any) -> Check:
    """Show the dedicated app SP application id for UC grants (#973)."""
    try:
        app = ws.apps.get(app_name)
    except Exception as exc:
        code = getattr(exc, "error_code", None)
        if code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"} or "404" in str(exc):
            return Check(
                "App service principal",
                Status.SKIP,
                f"{app_name!r} is not deployed yet; copy the application id from the Apps Authorization tab after first deploy",
                None,
            )
        return Check(
            "App service principal",
            Status.WARN,
            f"could not read {app_name!r}",
            "Grant Unity Catalog on the app's dedicated service principal, not a personal SP.",
        )
    sp_id = app.service_principal_client_id
    if not isinstance(sp_id, str) or not sp_id:
        return Check(
            "App service principal",
            Status.WARN,
            f"{app_name!r} has no service_principal_client_id",
            "Copy the application id from the Databricks Apps Authorization tab.",
        )
    return Check(
        "App service principal",
        Status.OK,
        f"grant Unity Catalog to application id {sp_id} (Apps Authorization tab)",
        None,
    )


def check_app_acl(app_name: str, ws: Any) -> Check:
    """Warn when the App ACL is all CAN_MANAGE and has no CAN_USE runners (#971)."""
    try:
        perms = ws.apps.get_permissions(app_name)
    except Exception as exc:
        code = getattr(exc, "error_code", None)
        if code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"} or "404" in str(exc):
            return Check(
                "App ACL",
                Status.SKIP,
                f"{app_name!r} is not deployed yet",
                None,
            )
        return Check(
            "App ACL",
            Status.SKIP,
            "App permissions unread",
            None,
        )
    acl = perms.access_control_list
    if not isinstance(acl, list):
        return Check(
            "App ACL",
            Status.SKIP,
            "App permissions unread",
            None,
        )
    can_manage = 0
    can_use = 0
    for entry in acl:
        perms_list = entry.all_permissions
        if not isinstance(perms_list, list):
            continue
        for perm in perms_list:
            level = perm.permission_level
            value = level.value if hasattr(level, "value") else level
            if value == "CAN_MANAGE":
                can_manage += 1
            elif value == "CAN_USE":
                can_use += 1
    if can_manage > 0 and can_use == 0:
        return Check(
            "App ACL",
            Status.WARN,
            f"{app_name!r} has CAN_MANAGE principals and no CAN_USE runners",
            "Keep CAN MANAGE small; grant CAN USE to users who should run the app.",
        )
    return Check(
        "App ACL",
        Status.OK,
        f"{app_name!r}: CAN_USE={can_use} CAN_MANAGE={can_manage}",
        None,
    )


def check_workspace_scope_allowlist(plan: Any, ws: Any) -> Check:
    """Compare the plan's user_api_scopes to workspace allowedAppsUserApiScopes."""
    from ._apps_authorization import read_workspace_apps_scope_allowlist

    read = read_workspace_apps_scope_allowlist(ws)
    if not read.readable:
        return Check(
            "Workspace OAuth scopes",
            Status.SKIP,
            "allowedAppsUserApiScopes unread",
            "Workspace admin Restrict OAuth scopes could not be read; deploy may still fail at app start.",
        )
    if read.allowed_scopes is None:
        return Check(
            "Workspace OAuth scopes",
            Status.OK,
            "workspace does not restrict Apps OAuth scopes",
            None,
        )
    missing = sorted(set(plan.user_api_scopes) - read.allowed_scopes)
    if missing:
        return Check(
            "Workspace OAuth scopes",
            Status.FAIL,
            "blocked by allowedAppsUserApiScopes: " + ", ".join(missing),
            "Ask the workspace admin to allow these scopes, or drop the tools that need them.",
        )
    return Check(
        "Workspace OAuth scopes",
        Status.OK,
        "plan scopes are within allowedAppsUserApiScopes",
        None,
    )


def _uc_lookup_error(exc: Exception) -> str:
    """Classify a UC metadata lookup failure: ``not_found`` | ``denied`` | ``other``."""
    from databricks.sdk.errors import NotFound, PermissionDenied  # noqa: PLC0415

    if isinstance(exc, NotFound):
        return "not_found"
    if isinstance(exc, PermissionDenied):
        return "denied"
    code = getattr(exc, "error_code", None)
    if code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"}:
        return "not_found"
    if code in {"PERMISSION_DENIED", "FORBIDDEN"}:
        return "denied"
    msg = str(exc)
    lower = msg.lower()
    if "403" in msg or "permission" in lower or "denied" in lower:
        return "denied"
    if msg.startswith("NOT_FOUND") or "does not exist" in lower or "not found" in lower:
        return "not_found"
    return "other"


def _uc_function_exists(ws: Any, name: str) -> bool:
    """Cross-probe: is the missing MCP service actually a UC function?"""
    try:
        info = ws.functions.get(name)
    except Exception:
        return False
    return bool(getattr(info, "name", None) or getattr(info, "full_name", None))


def _mcp_service_exists(ws: Any, service: str) -> bool:
    """Cross-probe: is the missing UC function actually a Unity Gateway MCP service?"""
    try:
        found = ws.api_client.do("GET", f"/api/2.1/unity-catalog/mcp-services/{service}")
    except Exception:
        return False
    return isinstance(found, dict) and bool(found.get("name"))


def _declared_signature(service: str, baked: dict | None) -> list[Any] | None:
    """The baked (declared) parameter list for ``service`` from ``.apx/schema.json``, or None."""
    if not isinstance(baked, dict):
        return None
    functions = baked.get("functions")
    if not isinstance(functions, dict):
        return None
    signature = functions.get(service)
    if isinstance(signature, dict) and isinstance(signature.get("parameters"), list):
        return signature["parameters"]
    return None


def _declared_schema_drift(service: str, info: Any, baked: dict | None) -> list[str]:
    """Differences between the declared (baked) input schema and the live UC signature (#1433).

    Empty when nothing is declared — without a baked signature there is no
    declaration to compare, so only existence and grants are checked.
    """
    declared = _declared_signature(service, baked)
    if declared is None:
        return []
    dmap = {
        p.get("name"): str(p.get("type_name") or "STRING").upper()
        for p in declared
        if isinstance(p, dict) and p.get("name")
    }
    live_params = getattr(getattr(info, "input_params", None), "parameters", None) or []
    lmap = {
        getattr(p, "name", None): str(getattr(p, "type_name", None) or "STRING").upper()
        for p in live_params
        if getattr(p, "name", None)
    }
    return (
        [f"parameter {p} is declared {t} but Unity Catalog has {lmap[p]}"
         for p, t in dmap.items() if p in lmap and lmap[p] != t]
        + [f"declared parameter {p} ({t}) is missing in Unity Catalog"
           for p, t in dmap.items() if p not in lmap]
        + [f"Unity Catalog parameter {p} ({t}) is not in the declaration"
           for p, t in lmap.items() if p not in dmap]
    )


def check_uc_function_tool(binding: ServiceBinding, ws: Any, name: str, *,
                           principal: str | None, baked: dict | None) -> Check:
    """Validate a UC function bound with ``uc_tool``: exists, input schema, EXECUTE (#1433).

    Statuses: pass (OK), fail (missing, kind mismatch, schema drift), refused
    (the runtime identity lacks access — a grant problem, not a broken tool),
    unavailable (WARN — the caller cannot inspect the object or its grants).
    Read-only: only ``functions.get`` and effective-grant lookups.
    """
    from ._registry import held_privileges  # noqa: PLC0415

    service = binding.service
    try:
        info = ws.functions.get(service)
    except Exception as exc:
        short = str(exc)[:160]
        error = _uc_lookup_error(exc)
        if error == "not_found":
            if _mcp_service_exists(ws, service):
                return Check(
                    name, Status.FAIL,
                    f"kind mismatch: {service} is a Unity Gateway MCP service, but the "
                    "declaration binds it as a UC function",
                    f"Bind it with gateway_mcp({service!r}) instead of uc_tool.")
            return Check(
                name, Status.FAIL, f"UC tool {service} does not exist ({short})",
                f"Check the three-part name ({service}) — the function may have been renamed or "
                "dropped. Create it (CREATE FUNCTION or publish_tools_to_uc), or fix the uc_tool "
                "declaration.")
        if error == "denied":
            who = principal or "the identity running doctor"
            return Check(
                name, Status.FAIL, f"refused: {who} cannot read UC tool {service} ({short})",
                f"Grant USE CATALOG and USE SCHEMA on the parents and EXECUTE on {service} to "
                "the runtime identity.")
        return Check(
            name, Status.WARN, f"unavailable: could not inspect UC tool {service} ({short})",
            "Re-run apx-agent doctor; check the network, VPN and auth.")
    drift = _declared_schema_drift(service, info, baked)
    if drift:
        return Check(
            name, Status.FAIL,
            f"input schema mismatch for UC tool {service}: " + "; ".join(drift),
            "Re-bake the declared signature with `apx-agent agents refresh-schema`, or fix the "
            "UC function's signature to match the declaration.")
    schema_note = "; input schema matches the declaration" if _declared_signature(service, baked) is not None else ""
    if principal is None:
        return Check(name, Status.OK,
                     f"UC function exists{schema_note}; runtime identity grant not verified")
    try:
        held = held_privileges(ws, "FUNCTION", service, principal)
    except Exception as exc:
        return Check(
            name, Status.WARN,
            f"unavailable: UC tool {service} exists but its grants are not readable ({str(exc)[:160]})",
            "Run doctor as an owner or a principal with MANAGE on the function to verify grants.")
    if "EXECUTE" in held or "ALL_PRIVILEGES" in held:
        return Check(name, Status.OK, f"UC function exists{schema_note}; {principal} holds EXECUTE")
    return Check(
        name, Status.FAIL,
        f"refused: {principal} lacks EXECUTE on UC tool {service}",
        f"GRANT EXECUTE ON FUNCTION {service} TO `{principal}` (plus USE CATALOG and USE SCHEMA "
        "on its parents). Doctor is read-only and never grants.")


def check_service_binding(binding: ServiceBinding, ws: Any, *,
                          principal: str | None = None, baked: dict | None = None) -> Check:
    """Validate a declared UC tool binding against Unity Catalog (#1266, #1433).

    ``system.ai.sandbox`` (``sandbox_tool``) lists one sandbox through the
    Sandbox API. ``uc_tool`` bindings (``kind="function"``) are validated as UC
    functions; other bindings (``unity_gateway_mcp``/``gateway_mcp``, #1268) as
    Unity Gateway MCP services. ``principal`` is the runtime identity to check
    grants for (the OBO user for ``auth="user"``, the App service principal for
    ``auth="app"``); ``baked`` is the ``.apx/schema.json`` manifest whose
    declared signature is compared with the live one. Every result is one of
    four statuses: pass, fail, refused (a missing grant, not a broken tool) or
    unavailable. All probes are read-only.
    """
    from .sandbox import ENABLE_SANDBOX, SANDBOX_SERVICE, SANDBOXES_PATH, preview_off  # noqa: PLC0415

    name = f"Service ({binding.service}, auth={binding.auth})"
    if binding.service == SANDBOX_SERVICE:
        try:
            ws.api_client.do("GET", SANDBOXES_PATH, query={"page_size": 1})
        except Exception as exc:
            short = str(exc)[:160]
            if preview_off(exc):
                return Check(name, Status.FAIL, f"Databricks Sandbox looks disabled ({short})",
                             f"{ENABLE_SANDBOX} Calling system.ai.sandbox through Unity Gateway MCP "
                             "(unity_gateway_mcp('system.ai.sandbox') or agent.toml `agentbricks tools add sandbox`) also needs an account admin "
                             "to enable the Enhanced Unity Gateway preview in the account console.")
            return Check(name, Status.WARN, f"Sandbox API not readable with the checking identity ({short})",
                         f"Confirm the {binding.auth} identity can use Databricks Sandbox. {ENABLE_SANDBOX}")
        return Check(name, Status.OK, "Databricks Sandbox API reachable with the checking identity; "
                     "runtime identity is not proven")
    if binding.kind == "function":
        return check_uc_function_tool(binding, ws, name, principal=principal, baked=baked)
    return check_mcp_service(binding.service, ws, name, principal=principal)


def check_mcp_service(service: str, ws: Any, name: str, *, principal: str | None = None) -> Check:
    """Look up a Unity Gateway MCP service and classify the failure (#1268, #1433).

    Statuses: pass (OK), fail (missing, or declared with the wrong kind),
    refused (the identity lacks access), unavailable (WARN — not inspectable).
    """
    from .sandbox import preview_off  # noqa: PLC0415
    from ._unity_gateway_mcp import CONNECTOR_SERVICES, CONNECTOR_SIGN_IN, ENABLE_ENHANCED_UG, ENHANCED_UG_SERVICES  # noqa: PLC0415

    beta = service in ENHANCED_UG_SERVICES
    try:
        ws.api_client.do("GET", f"/api/2.1/unity-catalog/mcp-services/{service}")
    except Exception as exc:
        short = str(exc)[:160]
        error = _uc_lookup_error(exc)
        if error == "not_found":
            if _uc_function_exists(ws, service):
                return Check(
                    name, Status.FAIL,
                    f"kind mismatch: {service} is a UC function, but the declaration binds it "
                    "as a Unity Gateway MCP service",
                    f"Bind it with uc_tool({service!r}) instead of gateway_mcp/unity_gateway_mcp.")
            return Check(name, Status.FAIL, f"Unity Gateway MCP service {service} does not exist ({short})",
                         f"Check the service name ({service}) against the Unity Gateway MCP services in the "
                         "workspace. " + (ENABLE_ENHANCED_UG if beta else "Unity Gateway MCP services are GA."))
        if beta and preview_off(exc):
            return Check(name, Status.FAIL, f"Unity Gateway MCP service unavailable ({short})", ENABLE_ENHANCED_UG)
        if error == "denied":
            who = principal or "the identity running doctor"
            return Check(name, Status.FAIL,
                         f"refused: {who} cannot use Unity Gateway MCP service {service} ({short})",
                         f"Grant the calling users EXECUTE on {service} plus USE CATALOG and USE SCHEMA "
                         "on its parents in Unity Catalog. "
                         + (ENABLE_ENHANCED_UG if beta else "Unity Gateway MCP services are GA."))
        return Check(name, Status.WARN, f"unavailable: could not inspect MCP service {service} ({short})",
                     "Re-run apx-agent doctor; check the network, VPN and auth.")
    if service in CONNECTOR_SERVICES:
        return Check(name, Status.OK, "MCP service readable with the checking identity; "
                     "per-user provider sign-in is not proven", CONNECTOR_SIGN_IN)
    return Check(name, Status.OK, "MCP service readable with the checking identity; "
                 "runtime identity is not proven")


def _checking_principal(ws: Any) -> str | None:
    """The user running doctor — the representative OBO runtime identity, or None."""
    try:
        me = ws.current_user.me()
    except Exception:
        return None
    user_name = getattr(me, "user_name", None)
    return user_name if isinstance(user_name, str) and user_name else None


def _app_service_principal(ws: Any, app_name: str | None) -> str | None:
    """The App service principal's client id (the ``auth="app"`` runtime identity), or None."""
    if not app_name:
        return None
    try:
        app = ws.apps.get(app_name)
    except Exception:
        return None
    client_id = getattr(app, "service_principal_client_id", None)
    return client_id if isinstance(client_id, str) and client_id else None


def check_workspace_managed_mcp(plan: Any) -> Check | None:
    """Tools calling workspace ``/api/2.0/mcp/...`` need the Managed MCP Servers preview (#1268)."""
    urls = sorted({op.remote_url for op in plan.operations
                   if op.remote_url is not None and "/api/2.0/mcp/" in op.remote_url})
    if not urls:
        return None
    return Check("Workspace Managed MCP", Status.SKIP,
                 f"{len(urls)} tool(s) call workspace Managed MCP (Public Preview, bypasses Unity Gateway): "
                 + ", ".join(urls),
                 "A workspace admin enables Managed MCP Servers on the workspace Previews page. For new "
                 "integrations prefer unity_gateway_mcp('system.ai.*') when a Unity Gateway MCP covers it.")


def check_declared_tools(cwd: Path, *, auth_ok: bool, online: bool = True) -> list[Check]:
    """Probe resources on the resolved Python agent, using the checking identity.

    Import/finalization failures are diagnostics, never an empty resource list.
    Without auth, skip imports because Python tool factories can perform I/O.
    """
    if not (cwd / "pyproject.toml").exists():
        return []

    from contextlib import chdir  # noqa: PLC0415

    from ._apps_authorization import compile_authorization_plan  # noqa: PLC0415
    from ._defaults import _make_workspace_client  # noqa: PLC0415
    from ._inspection import _load_agent_config  # noqa: PLC0415
    from ._llm import model_service_name  # noqa: PLC0415
    from ._tool_config import ToolConfigError, reject_legacy_tool_config  # noqa: PLC0415
    from ._wiring import finalize_agent, resolve_agent  # noqa: PLC0415
    from .cli import _detect_module_spec  # noqa: PLC0415

    pyproject = str(cwd.resolve() / "pyproject.toml")
    try:
        reject_legacy_tool_config(pyproject)
        if not _is_apx_project(cwd):
            return []
        cfg = _load_agent_config(pyproject_path=pyproject)
    except ToolConfigError as exc:  # the message names its own next step
        return [Check("Declared tools", Status.FAIL, str(exc))]
    except Exception as exc:
        return [Check(
            "Declared tools", Status.FAIL, f"Could not load agent config: {exc}",
            "Fix the agent configuration in pyproject.toml.",
        )]

    session_warehouse = cfg.session.warehouse_id if cfg and cfg.session else None
    checks: list[Check] = []
    if not auth_ok or not online:
        reason = "fix Databricks auth first" if not auth_ok else "run doctor --online to verify resources"
        checks.append(Check("Declared tools", Status.SKIP, f"Python resource inspection skipped — {reason}"))
        if session_warehouse:
            checks.append(Check("Session warehouse", Status.SKIP, f"skipped — {reason}"))
        return checks

    try:
        ws = _make_workspace_client()
    except Exception as exc:
        return [Check("Declared tools", Status.FAIL, f"Workspace client unavailable: {exc}", "Fix Databricks auth first.")]

    try:
        # Use the same module detection, finalization and authorization walker as
        # the CLI, not a second parser or a tool registry scan.
        with chdir(cwd):
            agent = resolve_agent(_detect_module_spec(), cfg, ws=ws)
            finalize_agent(agent, cfg, pyproject_path=pyproject, ws=ws)
            plan = compile_authorization_plan(
                agent, model=cfg.model if cfg else "",
                agent_identity=cfg.identity if cfg else None,
            )
        resources = sorted(set(plan.user_resources + plan.service_resources), key=lambda spec: (spec.kind, spec.identifier))
    except Exception as exc:
        return [Check(
            "Declared tools", Status.FAIL, f"Could not inspect Python agent resources: {exc}",
            "Fix the agent module imports, tool declarations, or authorization configuration.",
        )]

    for spec in resources:
        typ = spec.kind

        if typ == "genie_space":
            # _genie_access.check_genie_access below proves the runtime identity's
            # access (space run, warehouse use, table/volume grants), not readability.
            continue

        if typ == "vector_search_index":
            index_name = spec.identifier
            try:
                ws.vector_search_indexes.get_index(index_name=index_name)
                checks.append(Check(f"VS index ({index_name})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
            except Exception as exc:
                checks.append(Check(
                    f"VS index ({index_name})",
                    Status.WARN,
                    _resource_missing_in_workspace("vector_search_index", index_name, exc),
                    "Confirm the index exists in this workspace. The forwarded OBO token cannot leave the app workspace.",
                ))

        elif typ == "uc_function":
            function_name = spec.identifier
            try:
                ws.functions.get(name=function_name)
                checks.append(Check(f"UC function ({function_name})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
            except Exception as exc:
                short = str(exc)[:120]
                checks.append(Check(
                    f"UC function ({function_name})",
                    Status.WARN,
                    f"not found or not accessible ({short})",
                    f"Confirm {function_name!r} exists in Unity Catalog.",
                ))

        elif typ == "sql_warehouse":
            warehouse_id = spec.identifier
            try:
                ws.warehouses.get(id=warehouse_id)
                checks.append(Check(f"SQL warehouse ({warehouse_id})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
            except Exception as exc:
                checks.append(Check(
                    f"SQL warehouse ({warehouse_id})",
                    Status.WARN,
                    _resource_missing_in_workspace("sql_warehouse", warehouse_id, exc),
                    f"Confirm warehouse {warehouse_id!r} exists in this workspace. The forwarded OBO token cannot leave the app workspace.",
                ))

        elif typ == "serving_endpoint":
            endpoint_name = spec.identifier
            try:
                ws.serving_endpoints.get(endpoint_name)
                checks.append(Check(f"Serving endpoint ({endpoint_name})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
            except Exception as exc:
                checks.append(Check(
                    f"Serving endpoint ({endpoint_name})",
                    Status.WARN,
                    _resource_missing_in_workspace("serving_endpoint", endpoint_name, exc),
                    f"Confirm endpoint {endpoint_name!r} exists in this workspace. The forwarded OBO token cannot leave the app workspace.",
                ))

        elif typ == "uc_volume":
            volume_name = spec.identifier
            try:
                ws.volumes.read(volume_name)
                checks.append(Check(
                    f"UC volume ({volume_name})", Status.OK,
                    "readable with the checking identity; runtime access is not proven. "
                    "A Genie Agent reads it only when the workspace preview "
                    "'Analyze Files in Volumes with Genie Agents' is on (doctor cannot detect the flag), "
                    "and only after content search indexes it, which can take several minutes "
                    "after the volume is attached (until then Genie answers volume_index_not_ready)",
                    None,
                ))
            except Exception as exc:
                checks.append(Check(
                    f"UC volume ({volume_name})",
                    Status.WARN,
                    _resource_missing_in_workspace("uc_volume", volume_name, exc),
                    f"Confirm {volume_name!r} exists and callers have READ VOLUME on it.",
                ))

        elif typ == "model_service":
            # The chat model's service is check_model_endpoint's; this covers tools.
            if plan.model is None or spec.identifier != model_service_name(plan.model):
                checks.append(check_model_service(spec.identifier, ws))

        elif typ == "lakebase_instance":
            instance_name = spec.identifier
            try:
                ws.database.get_database_instance(name=instance_name)
                checks.append(Check(f"Lakebase ({instance_name})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
            except Exception as exc:
                checks.append(Check(
                    f"Lakebase ({instance_name})",
                    Status.WARN,
                    _resource_missing_in_workspace("lakebase_instance", instance_name, exc),
                    f"Confirm Lakebase instance {instance_name!r} exists in this workspace. The forwarded OBO token cannot leave the app workspace.",
                ))
        else:
            checks.append(Check(
                f"Resource ({typ}: {spec.identifier})", Status.SKIP,
                "Declared by Python agent; doctor has no presence probe for this resource kind.",
            ))

    from . import _genie_access  # noqa: PLC0415

    try:
        checks.extend(_genie_access.check_genie_access(
            cwd, online=True, auth_ok=True, ws=ws,
            user_specs=plan.user_resources, service_specs=plan.service_resources,
            app_name=cfg.name if cfg is not None else None, agent=agent))
    except Exception as exc:  # reported, not raised: one bad row must not drop the other resources
        checks.append(Check(
            "Genie access", Status.WARN,
            f"could not check Genie access ({type(exc).__name__}: {str(exc)[:120]})",
            "Re-run doctor; if this persists, check the agent.toml Genie bindings by hand.",
        ))

    if session_warehouse:
        try:
            ws.warehouses.get(id=session_warehouse)
            checks.append(Check(f"Session warehouse ({session_warehouse})", Status.OK, "readable with the checking identity; runtime access is not proven", None))
        except Exception as exc:
            checks.append(Check(
                f"Session warehouse ({session_warehouse})",
                Status.WARN,
                _resource_missing_in_workspace("sql_warehouse", session_warehouse, exc),
                f"Confirm warehouse {session_warehouse!r} exists in this workspace. The forwarded OBO token cannot leave the app workspace.",
            ))

    from ._resources import collect_service_bindings  # noqa: PLC0415

    bindings = collect_service_bindings(agent)
    if bindings:
        from ._schema import load_baked_schema  # noqa: PLC0415

        baked = load_baked_schema(cwd)
        checking = _checking_principal(ws)
        app_sp: str | None = None
        if cfg is not None and any(binding.auth == "app" for binding in bindings):
            app_sp = _app_service_principal(ws, cfg.name)
        checks.extend(
            check_service_binding(
                binding, ws,
                principal=checking if binding.auth == "user" else app_sp,
                baked=baked,
            )
            for binding in bindings
        )
    managed = check_workspace_managed_mcp(plan)
    if managed is not None:
        checks.append(managed)
    checks.append(check_workspace_scope_allowlist(plan, ws))
    if cfg is not None:
        checks.append(check_apps_service_principal(cfg.name, ws))
        checks.append(check_app_acl(cfg.name, ws))
    return checks
