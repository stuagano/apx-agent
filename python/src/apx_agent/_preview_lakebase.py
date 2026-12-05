"""Per-preview Lakebase copy-on-write data branches — stage 2 (#1318).

A project that declares Lakebase data — ``lakebase_instance`` resource specs
(read statically from ``agent.py``), ``memory`` / ``session`` / ``example``
stores of ``type = "lakebase"``, or ``[tool.apx.preview] lakebase_projects`` —
gets one copy-on-write branch per preview, created from the project's default
branch with a time-to-live, and deleted by ``preview down``. The branch id
derives from the preview slug (``preview-<slug>``, 1-63 chars, lowercase
letter start, digits and hyphens), so re-running ``preview up`` reuses the
branch and refreshes its TTL instead of creating a second one.

Seam placement: ``env`` / ``plan`` stay side-effect free (``--dry-run`` makes
no workspace calls). The branch is created in ``prepare`` — after the
workspace client exists, before the app rolls out — so the preview app starts
already bound to the branch: every ``$ENV_VAR`` host a declared Lakebase
store reads is injected with the branch's read-write endpoint host. Stores
with a literal (non-env) host cannot be rebound and are called out instead.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from ._preview import PreviewContext

DEFAULT_BRANCH_TTL_SECONDS = 24 * 3600
"""Applied when neither ``--branch-ttl`` nor ``[tool.apx.preview] branch_ttl`` is set."""
MAX_BRANCH_TTL_SECONDS = 30 * 24 * 3600
"""The Lakebase platform caps a branch TTL at 30 days."""

BRANCH_ID_PREFIX = "preview-"
"""Marks every branch this provider creates; ``down`` only ever addresses these."""
MAX_BRANCH_ID_LEN = 63
_BRANCH_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,62}")

_TTL_RE = re.compile(r"(\d+)([smhd])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

_TTL_USAGE = "use a whole number with a unit, e.g. 12h, 36h or 2d"


# ---------------------------------------------------------------------------
# TTL parsing and resolution
# ---------------------------------------------------------------------------


def parse_branch_ttl(value: str) -> int:
    """Parse a duration like ``36h`` into seconds; reject values over 30 days."""
    match = _TTL_RE.fullmatch(value.strip().lower())
    if match is None:
        raise click.ClickException(f"Invalid branch TTL {value!r}: {_TTL_USAGE}.")
    seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if seconds <= 0:
        raise click.ClickException(f"Invalid branch TTL {value!r}: the TTL must be positive.")
    if seconds > MAX_BRANCH_TTL_SECONDS:
        raise click.ClickException(
            f"Branch TTL {value!r} exceeds the Lakebase 30-day branch maximum; "
            "pick a TTL of 30d (720h) or less."
        )
    return seconds


def format_ttl(seconds: int) -> str:
    """Human form of a TTL in seconds: ``24h``, ``36h``, ``30m``, else ``90s``."""
    for unit, size in (("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def read_preview_table(cwd: Path) -> dict[str, Any]:
    """The ``[tool.apx.preview]`` table of the project's pyproject, or ``{}``."""
    import tomllib

    pyproject = cwd / "pyproject.toml"
    if not pyproject.exists():
        return {}
    with open(pyproject, "rb") as handle:
        data = tomllib.load(handle)
    table = data.get("tool", {}).get("apx", {}).get("preview", {})
    if not isinstance(table, dict):
        raise click.ClickException("[tool.apx.preview] must be a TOML table.")
    return table


def resolve_branch_ttl(flag: str | None, cwd: Path) -> int:
    """``--branch-ttl`` wins; then ``[tool.apx.preview] branch_ttl``; then 24h."""
    if flag is not None:
        return parse_branch_ttl(flag)
    raw = read_preview_table(cwd).get("branch_ttl")
    if raw is None:
        return DEFAULT_BRANCH_TTL_SECONDS
    if not isinstance(raw, str):
        raise click.ClickException('[tool.apx.preview] branch_ttl must be a string, e.g. branch_ttl = "36h".')
    return parse_branch_ttl(raw)


# ---------------------------------------------------------------------------
# Branch id derivation
# ---------------------------------------------------------------------------


def branch_id_for_slug(slug: str) -> str:
    """The Lakebase branch id for one preview: ``preview-<slug>``, at most 63 chars.

    The slug is already lowercase letters, digits and single hyphens, and the
    ``preview-`` prefix guarantees a lowercase-letter start. A slug that would
    overflow 63 chars is truncated with a stable hash suffix, mirroring the
    app-name rule, so long branches that share a prefix stay distinct.
    """
    candidate = f"{BRANCH_ID_PREFIX}{slug}"
    if len(candidate) > MAX_BRANCH_ID_LEN:
        from ._preview import _stable_hash  # noqa: PLC0415

        suffix = _stable_hash(slug)
        keep = MAX_BRANCH_ID_LEN - len(suffix) - 1
        candidate = f"{candidate[:keep].rstrip('-')}-{suffix}"
    if _BRANCH_ID_RE.fullmatch(candidate) is None:
        raise click.ClickException(
            f"Preview slug {slug!r} does not yield a valid Lakebase branch id {candidate!r}."
        )
    return candidate


# ---------------------------------------------------------------------------
# Declared-Lakebase detection (local files only — safe for --dry-run)
# ---------------------------------------------------------------------------


def _lakebase_instance_identifiers(agent_py: Path) -> list[str]:
    """Statically read ``ResourceSpec("lakebase_instance", "<id>")`` literals from agent.py.

    Never imports: preview runs before the deploy path loads the agent, and a
    static read cannot run another project's import-time code (same contract
    as ``_inspection.static_agent_setting``).
    """
    if not agent_py.is_file():
        return []
    try:
        tree = ast.parse(agent_py.read_text())
    except (OSError, SyntaxError, ValueError):
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name != "ResourceSpec":
            continue
        args: dict[str, Any] = {}
        for position, key in enumerate(("kind", "identifier")):
            if position >= len(node.args):
                continue
            arg = node.args[position]
            if isinstance(arg, ast.Constant):
                args[key] = arg.value
        for keyword in node.keywords:
            value = keyword.value
            if keyword.arg in ("kind", "identifier") and isinstance(value, ast.Constant):
                args[keyword.arg] = value.value
        if args.get("kind") == "lakebase_instance" and isinstance(args.get("identifier"), str):
            found.append(args["identifier"])
    return list(dict.fromkeys(found))


@dataclass(frozen=True)
class LakebaseTargets:
    """What the provider acts on for one project, resolved from local files."""

    projects: tuple[str, ...]
    """Lakebase project names to branch (``lakebase_instance`` specs + ``lakebase_projects``)."""
    host_env_vars: tuple[str, ...]
    """Env vars a declared Lakebase store reads its host from (rebound to the branch)."""
    literal_hosts: tuple[str, ...]
    """Store hosts that are literals, not ``$ENV_VAR`` — they cannot be rebound."""
    stores_declared: bool
    """True when memory/session/example declares ``type = "lakebase"``."""


def _normalize_project_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise click.ClickException(
            "[tool.apx.preview] lakebase_projects entries must be non-empty project names."
        )
    name = raw.strip()
    prefix = "projects/"
    return name[len(prefix):] if name.startswith(prefix) else name


def _env_ref_name(value: Any) -> str | None:
    """The variable name of a ``$VAR`` / ``${VAR}`` reference; None for literals."""
    if isinstance(value, str) and value.startswith("$"):
        return value.lstrip("$").strip("{}")
    return None


def resolve_lakebase_targets(cwd: Path) -> LakebaseTargets:
    """Resolve the declared Lakebase data for the project at *cwd*; local files only."""
    table = read_preview_table(cwd)
    projects: list[str] = []
    raw_projects = table.get("lakebase_projects")
    if raw_projects is not None:
        if not isinstance(raw_projects, list):
            raise click.ClickException("[tool.apx.preview] lakebase_projects must be a list of project names.")
        projects.extend(_normalize_project_name(entry) for entry in raw_projects)

    from ._inspection import _load_agent_config  # noqa: PLC0415

    config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    host_env_vars: list[str] = []
    literal_hosts: list[str] = []
    stores_declared = False
    if config is not None:
        for kind in ("memory", "session", "example"):
            store = getattr(config, kind, None)
            if store is None or store.type != "lakebase":
                continue
            stores_declared = True
            host = store.host
            if host is None:
                continue
            env_name = _env_ref_name(host)
            if env_name is not None:
                host_env_vars.append(env_name)
            else:
                literal_hosts.append(host)
    projects.extend(_lakebase_instance_identifiers(cwd / "agent.py"))
    return LakebaseTargets(
        projects=tuple(dict.fromkeys(projects)),
        host_env_vars=tuple(dict.fromkeys(host_env_vars)),
        literal_hosts=tuple(dict.fromkeys(literal_hosts)),
        stores_declared=stores_declared,
    )


def _skip_line(targets: LakebaseTargets) -> str:
    if targets.stores_declared:
        return (
            "Lakebase stores declared but no Lakebase project named; declare "
            "lakebase_instance resources or [tool.apx.preview] lakebase_projects "
            "to get a per-preview data branch — no postgres calls"
        )
    return "no declared Lakebase data; no data branch — no postgres calls"


def _pair_hosts(host_env_vars: tuple[str, ...], projects: tuple[str, ...]) -> dict[str, str]:
    """Map each host env var to the project whose branch host it should get."""
    if not host_env_vars:
        return {}
    if len(projects) == 1:
        return {var: projects[0] for var in host_env_vars}
    if len(host_env_vars) != len(projects):
        raise click.ClickException(
            f"Cannot bind Lakebase hosts: {len(host_env_vars)} host env vars "
            f"({', '.join(host_env_vars)}) but {len(projects)} declared projects "
            f"({', '.join(projects)}). Declare one project, or one project per store host env var."
        )
    return dict(zip(sorted(host_env_vars), sorted(projects)))


# ---------------------------------------------------------------------------
# postgres API helpers (online; never called during --dry-run)
# ---------------------------------------------------------------------------


def _postgres_api(ws: Any) -> Any:
    postgres = getattr(ws, "postgres", None)
    if postgres is None:
        raise click.ClickException(
            "The installed databricks-sdk has no postgres API, so preview data "
            "branches cannot be created. Upgrade the SDK and rerun."
        )
    return postgres


def _postgres_module() -> Any:
    """The SDK's postgres service module; the branch types are used through it."""
    try:
        from databricks.sdk.service import postgres  # noqa: PLC0415
    except ImportError as exc:
        raise click.ClickException(
            "The installed databricks-sdk lacks the postgres branch types; upgrade the SDK and rerun."
        ) from exc
    return postgres


def _get_branch_or_none(postgres: Any, name: str) -> Any | None:
    from databricks.sdk.errors import NotFound  # noqa: PLC0415

    try:
        return postgres.get_branch(name=name)
    except NotFound:
        return None


def _refuse_unmanaged(branch: Any, name: str) -> None:
    """Never reuse or delete a default or protected branch as a preview branch."""
    status = getattr(branch, "status", None)
    is_default = getattr(status, "default", None)
    is_protected = getattr(status, "is_protected", None)
    if is_default or is_protected:
        reason = "the default branch" if is_default else "protected"
        raise click.ClickException(
            f"Lakebase branch {name} is {reason}; refusing to use it as a preview branch."
        )


def _default_branch_name(postgres: Any, parent: str) -> str:
    branches = list(postgres.list_branches(parent=parent))
    for branch in branches:
        if getattr(getattr(branch, "status", None), "default", None):
            return branch.name
    if branches:
        return branches[0].name
    raise click.ClickException(f"Lakebase project {parent} has no branch to copy from.")


def _refresh_ttl(postgres: Any, name: str, ttl_seconds: int) -> None:
    update = getattr(postgres, "update_branch", None)
    if update is None:
        click.echo(
            f"# lakebase: SDK cannot refresh the TTL on {name} (no update_branch); the existing expiry stands",
            err=True,
        )
        return
    pg = _postgres_module()
    operation = update(
        name=name,
        branch=pg.Branch(name=name, spec=pg.BranchSpec(ttl=pg.Duration(seconds=ttl_seconds))),
        update_mask=pg.FieldMask(field_mask=["spec.expiration"]),
    )
    operation.wait()


def _ensure_branch(postgres: Any, project: str, branch_id: str, ttl_seconds: int) -> str:
    """Get-or-create the preview branch; returns its resource name.

    An existing branch is reused and its TTL refreshed — an active PR never
    expires mid-review. A creation race (ALREADY_EXISTS) reuses the winner the
    same way; a second branch is never created silently.
    """
    from databricks.sdk.errors import AlreadyExists  # noqa: PLC0415

    parent = f"projects/{project}"
    name = f"{parent}/branches/{branch_id}"
    existing = _get_branch_or_none(postgres, name)
    if existing is not None:
        _refuse_unmanaged(existing, name)
        _refresh_ttl(postgres, name, ttl_seconds)
        click.echo(f"# lakebase: reusing branch {name} (TTL refreshed to {format_ttl(ttl_seconds)})", err=True)
        return name
    source = _default_branch_name(postgres, parent)
    pg = _postgres_module()
    try:
        operation = postgres.create_branch(
            parent=parent,
            branch=pg.Branch(spec=pg.BranchSpec(source_branch=source, ttl=pg.Duration(seconds=ttl_seconds))),
            branch_id=branch_id,
        )
        operation.wait()
    except AlreadyExists:
        existing = _get_branch_or_none(postgres, name)
        if existing is None:
            raise
        _refuse_unmanaged(existing, name)
        _refresh_ttl(postgres, name, ttl_seconds)
        click.echo(f"# lakebase: reusing branch {name} (TTL refreshed to {format_ttl(ttl_seconds)})", err=True)
        return name
    click.echo(
        f"# lakebase: created branch {name} from {source} (TTL {format_ttl(ttl_seconds)})", err=True
    )
    return name


def _read_write_host(postgres: Any, branch_name: str) -> str:
    """The read-write endpoint host of a branch; the address the preview app binds."""
    try:
        from databricks.sdk.service.postgres import EndpointType  # noqa: PLC0415
    except ImportError:  # older SDK: fall back to the first host found
        EndpointType = None  # type: ignore[assignment]
    fallback: str | None = None
    for endpoint in postgres.list_endpoints(parent=branch_name):
        status = getattr(endpoint, "status", None)
        hosts = getattr(status, "hosts", None)
        host = getattr(hosts, "host", None)
        if not host:
            continue
        endpoint_type = getattr(status, "endpoint_type", None)
        if endpoint_type is None:
            endpoint_type = getattr(getattr(endpoint, "spec", None), "endpoint_type", None)
        if EndpointType is not None and endpoint_type == EndpointType.ENDPOINT_TYPE_READ_WRITE:
            return host
        if fallback is None:
            fallback = host
    if fallback is not None:
        return fallback
    raise click.ClickException(
        f"Branch {branch_name} has no endpoint host yet; the project may lack a "
        "default endpoint. Create one in the Lakebase UI and rerun `preview up`."
    )


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LakebaseBranchProvider:
    """One copy-on-write Lakebase data branch per preview (#1318, stage 2)."""

    name: str = "lakebase-branch"

    def env(self, ctx: PreviewContext) -> dict[str, str]:
        """Static env: none — the branch host exists only after ``prepare`` creates the branch."""
        return {}

    def plan(self, ctx: PreviewContext) -> str:
        targets = resolve_lakebase_targets(ctx.cwd)
        if not targets.projects:
            return _skip_line(targets)
        branch_id = branch_id_for_slug(ctx.slug)
        ttl = format_ttl(ctx.branch_ttl_seconds)
        plans = []
        for project in targets.projects:
            plans.append(
                f"get-or-create branch {branch_id} in project {project} "
                f"(source: the project's default branch, TTL {ttl}, refreshed on re-up)"
            )
        for var, project in _pair_hosts(targets.host_env_vars, targets.projects).items():
            plans.append(f"bind {var}=<read-write host of {project}/branches/{branch_id}>")
        for host in targets.literal_hosts:
            plans.append(f"note: literal store host {host!r} cannot be rebound to the branch")
        return "; ".join(plans)

    def down_plan(self, ctx: PreviewContext) -> str:
        targets = resolve_lakebase_targets(ctx.cwd)
        if not targets.projects:
            return _skip_line(targets)
        branch_id = branch_id_for_slug(ctx.slug)
        projects = ", ".join(targets.projects)
        return (
            f"delete branch {branch_id} in project(s) {projects} "
            "(skip when already gone; refuse a default or protected branch)"
        )

    def prepare(self, ctx: PreviewContext, ws: Any) -> dict[str, str]:
        """Create/reuse the branch before the app rolls out; return the bind env.

        Runs after the workspace client exists — never during ``--dry-run`` —
        so the preview app starts already pointed at the branch.
        """
        targets = resolve_lakebase_targets(ctx.cwd)
        if not targets.projects:
            click.echo(f"# lakebase: {_skip_line(targets)}", err=True)
            return {}
        postgres = _postgres_api(ws)
        # Validate the host/project pairing before any branch is created.
        pairs = _pair_hosts(targets.host_env_vars, targets.projects)
        branch_id = branch_id_for_slug(ctx.slug)
        branch_names: dict[str, str] = {}
        for project in targets.projects:
            branch_names[project] = _ensure_branch(postgres, project, branch_id, ctx.branch_ttl_seconds)
        bound: dict[str, str] = {}
        for var, project in pairs.items():
            bound[var] = _read_write_host(postgres, branch_names[project])
        for host in targets.literal_hosts:
            click.echo(
                f"# lakebase: store host {host!r} is a literal, not an $ENV_VAR; "
                "it keeps pointing at the base Lakebase — use an env reference to bind the branch",
                err=True,
            )
        return bound

    def up(self, ctx: PreviewContext, ws: Any) -> None:
        """Nothing post-deploy: the branch was created in ``prepare`` so the app starts bound."""

    def down(self, ctx: PreviewContext, ws: Any) -> None:
        """Delete the preview branch; tolerate already-gone; refuse default/protected."""
        targets = resolve_lakebase_targets(ctx.cwd)
        if not targets.projects:
            return
        postgres = getattr(ws, "postgres", None)
        if postgres is None:
            click.echo(
                "# lakebase: SDK has no postgres API; no data branch could exist — nothing to delete",
                err=True,
            )
            return
        from databricks.sdk.errors import NotFound  # noqa: PLC0415

        branch_id = branch_id_for_slug(ctx.slug)
        for project in targets.projects:
            name = f"projects/{project}/branches/{branch_id}"
            branch = _get_branch_or_none(postgres, name)
            if branch is None:
                click.echo(f"# lakebase: branch {name} already gone", err=True)
                continue
            status = getattr(branch, "status", None)
            is_default = getattr(status, "default", None)
            is_protected = getattr(status, "is_protected", None)
            if is_default or is_protected:
                reason = "the default branch" if is_default else "protected"
                raise click.ClickException(
                    f"Lakebase branch {name} is {reason}; refusing to delete it."
                )
            try:
                postgres.delete_branch(name=name).wait()
            except NotFound:
                click.echo(f"# lakebase: branch {name} already gone", err=True)
                continue
            click.echo(f"# lakebase: deleted branch {name}", err=True)


LAKEBASE_BRANCH_PROVIDER = LakebaseBranchProvider()
