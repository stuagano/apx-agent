"""Per-branch preview environments — stage 1 (#1317).

A preview is a throwaway copy of the project's Databricks App under a derived
name (``pr-<n>`` or ``<app[:12]>-<branch-slug>``), deployed through the same
``agents deploy`` code path locally and from CI. This module owns the pure
naming, marker, and env-injection rules plus the extension seam the resource
providers (Lakebase branches, UC clones, Genie copies) plug into; ``cli.py``
owns the ``preview up`` / ``preview down`` command wiring.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import click
from pydantic import ValidationError

MAX_APP_NAME_LEN = 30
_BASE_PREFIX_LEN = 12
_HASH_LEN = 6

PREVIEW_ENV = "APX_PREVIEW"
PREVIEW_BRANCH_ENV = "APX_PREVIEW_BRANCH"
MARKER_PREFIX = "[apx-preview"

UC_TABLE_MAP_HANDOFF_KEY = "uc_table_map"
"""``PreviewContext.handoff`` key for the UC clone provider's main→clone table map (#1320).

The UC provider publishes it in ``prepare``; the Genie provider reads it in
its own ``prepare`` (it runs later in provider order) to rewrite each copy's
data sources to the clones.
"""

_SLUG_RUN_RE = re.compile(r"[^a-z0-9]+")


def slugify_branch(branch: str) -> str:
    """Lowercase, collapse non-alphanumeric runs to one hyphen, trim hyphens."""
    slug = _SLUG_RUN_RE.sub("-", branch.lower()).strip("-")
    if not slug:
        raise click.ClickException(
            f"Branch name {branch!r} has no usable characters for a preview slug; pass --branch with letters or digits."
        )
    return slug


def _stable_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_HASH_LEN]


@dataclass(frozen=True)
class PreviewNames:
    """The derived identity of one preview app."""

    app_name: str
    slug: str
    truncated: bool


def derive_preview_names(
    base_app_name: str, *, branch: str | None = None, pr: int | None = None
) -> PreviewNames:
    """Derive the preview app name: ``pr-<n>`` with a PR number, else ``<app[:12]>-<slug>``.

    Names stay inside the Apps limit (30 chars, lowercase letters, digits,
    hyphens). When the branch slug does not fit, it is truncated and a short
    stable hash of the full branch name is appended, so two long branches that
    share a prefix still get distinct names and one branch always gets the
    same name. The slug tracks the branch even when the name uses the PR
    number, so env injection and the marker stay branch-scoped.
    """
    if pr is not None and pr <= 0:
        raise click.ClickException(f"--pr expects a positive pull-request number, got {pr}.")
    if branch is None and pr is None:
        raise click.ClickException("Pass --branch or --pr to name the preview.")
    slug = slugify_branch(branch) if branch is not None else f"pr-{pr}"
    if pr is not None:
        return PreviewNames(app_name=f"pr-{pr}", slug=slug, truncated=False)
    assert branch is not None
    base = slugify_branch(base_app_name)[:_BASE_PREFIX_LEN].rstrip("-")
    if not base or not base[0].isalpha():
        base = f"apx-{base}" if base else "apx"
    prefix = f"{base}-"
    budget = MAX_APP_NAME_LEN - len(prefix)
    if len(slug) <= budget:
        return PreviewNames(app_name=prefix + slug, slug=slug, truncated=False)
    suffix = _stable_hash(branch)
    keep = budget - len(suffix) - 1
    shortened = slug[:keep].rstrip("-")
    return PreviewNames(app_name=f"{prefix}{shortened}-{suffix}", slug=slug, truncated=True)


def preview_marker(slug: str) -> str:
    """Description prefix stamped on every app ``preview up`` creates."""
    return f"{MARKER_PREFIX} branch={slug}]"


def is_preview_app(description: str | None) -> bool:
    """True when an app description carries the preview marker."""
    return isinstance(description, str) and description.startswith(MARKER_PREFIX)


def preview_env_pairs(slug: str, extra: Iterable[str]) -> tuple[str, ...]:
    """``APX_PREVIEW=1`` + ``APX_PREVIEW_BRANCH=<slug>`` ahead of caller pairs.

    Caller pairs never override the generated preview metadata; collisions with
    deploy-generated names (APX_MODEL, store bindings, …) are rejected by the
    deploy path itself.
    """
    pairs = [f"{PREVIEW_ENV}=1", f"{PREVIEW_BRANCH_ENV}={slug}"]
    for raw in extra:
        name = raw.partition("=")[0]
        if name in (PREVIEW_ENV, PREVIEW_BRANCH_ENV):
            raise click.ClickException(
                f"--env {name}=... is reserved: preview up sets it from the branch. Drop it and rerun."
            )
        pairs.append(raw)
    return tuple(pairs)


def resolve_preview_branch(branch: str | None, *, cwd: Path) -> str:
    """``--branch`` wins; then the CI head ref; then the current git branch."""
    if branch is not None and branch.strip():
        return branch.strip()
    head_ref = os.environ.get("GITHUB_HEAD_REF")
    if isinstance(head_ref, str) and head_ref.strip():
        return head_ref.strip()
    # symbolic-ref (not rev-parse) so an unborn branch in a fresh repo still resolves.
    proc = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=cwd, capture_output=True, text=True, check=False,
    )
    name = proc.stdout.strip() if proc.returncode == 0 else ""
    if not name or name == "HEAD":
        raise click.ClickException(
            "Cannot resolve the current branch (not a git checkout or detached HEAD); pass --branch explicitly."
        )
    return name


def preview_target_name(slug: str) -> str:
    """The throwaway Bundle target a bundle-path preview deploys under."""
    return f"preview-{slug}"


def store_capacity_warning(ws: Any) -> str | None:
    """Best-effort managed-memory-store capacity warning; None when unverifiable.

    Previews bind the base project's stores (no per-preview store is created),
    but a workspace near the documented cap can still fail to provision the
    shared store on first deploy.
    """
    from ._doctor import MEMORY_STORE_CAP, _MEMORY_STORE_WARN_AT

    try:
        from databricks_agentkit._api_client import _AgentBricksApiClient

        client: Any = _AgentBricksApiClient(workspace_client=ws)
        count = len({store.id for store in client.memory_stores.list()})
    except Exception:
        return None
    if count >= _MEMORY_STORE_WARN_AT:
        return (
            f"workspace holds {count} of {MEMORY_STORE_CAP} managed memory stores "
            "(near the documented cap); previews share the base store, but its first-time "
            "provisioning can fail until stores are freed"
        )
    return None


@dataclass(frozen=True)
class PreviewRoute:
    """Which deploy path a preview uses and the base app identity it derives from."""

    path: str  # "apps_api" | "bundle"
    base_app_name: str
    bundle_key: str | None
    space: str | None
    config: Any


NATIVE_UNSUPPORTED = (
    "Preview environments are unsupported on the Agent Bricks (native) deploy path: "
    "the app name cannot be overridden there. Set backend = \"apps_api\" and "
    "deploy.entrypoint in [tool.apx.deploy], or deploy a Bundle project (databricks.yml), "
    "then rerun `apx-agent preview up`."
)


def detect_preview_route(cwd: Path) -> PreviewRoute:
    """Resolve the deploy path a preview would take, mirroring ``agents deploy`` routing.

    The Agent Bricks (native) path is rejected here — before any workspace
    call — because its app name is fixed to ``agent-bricks-<agent>``.
    """
    from .cli import _apps_api_app_name, _read_databricks_yml, _resolve_app_name
    from ._inspection import _load_agent_config

    try:
        config = _load_agent_config(pyproject_path=cwd / "pyproject.toml")
    except ValidationError as exc:
        # e.g. session={type: "inmemory"} on a durable agent — report the
        # declaration error, not a traceback (#1334).
        message = "; ".join(error["msg"] for error in exc.errors())
        raise click.ClickException(f"Invalid agent configuration: {message}") from exc
    if config is not None and config.deploy is not None and config.deploy.backend == "apps_api":
        return PreviewRoute(
            path="apps_api", base_app_name=_apps_api_app_name(cwd, config.name),
            bundle_key=None, space=config.deploy.space, config=config,
        )
    has_bundle = (cwd / "databricks.yml").exists() or (cwd / "databricks.yml").is_symlink()
    durable = config is not None and config.target == "durable_agent_server"
    if has_bundle:
        doc = _read_databricks_yml(cwd)
        resolution = _resolve_app_name(doc)
        app_block = doc["resources"]["apps"][resolution.bundle_key]
        space_value = app_block.get("space") if isinstance(app_block, dict) else None
        space = space_value if isinstance(space_value, str) and space_value else None
        if durable and space is None:
            # config durable + bundle without a space deploys through Agent Bricks.
            raise click.ClickException(NATIVE_UNSUPPORTED)
        return PreviewRoute(
            path="bundle", base_app_name=resolution.app_name,
            bundle_key=resolution.bundle_key, space=space, config=config,
        )
    if durable or (config is None and (cwd / "agent.py").is_file()):
        raise click.ClickException(NATIVE_UNSUPPORTED)
    raise click.ClickException(
        "No deployable agent project found here. Run `apx-agent preview up` from a project "
        "with [tool.apx] in pyproject.toml or a databricks.yml (see `apx-agent agents scaffold`)."
    )


@dataclass(frozen=True)
class PreviewContext:
    """What a resource provider needs to scope itself to one preview."""

    base_app_name: str
    app_name: str
    slug: str
    branch: str | None
    pr: int | None
    bundle_target: str
    profile: str | None
    cwd: Path
    """The project directory — providers read local declarations from here."""
    branch_ttl_seconds: int
    """Resolved Lakebase data-branch TTL (``--branch-ttl`` > ``[tool.apx.preview]`` > default)."""
    clone_tables: bool = False
    """UC clones on: resolved ``--clone-tables`` > ``[tool.apx.preview] clone_tables`` (#1320)."""
    clone_mode: str = "shallow"
    """``shallow`` (default) or ``deep`` — the ``CREATE TABLE ... CLONE`` variant."""
    strict: bool = False
    """``--strict``: an un-clonable table fails the run instead of being reported."""
    apply_grants: bool = False
    """``--apply-grants``: run the printed clone GRANTs as the invoking user; never automatic."""
    assume_yes: bool = False
    """``--yes``: confirms the deep-clone size threshold (and the app delete on ``down``)."""
    handoff: dict[str, Any] = field(default_factory=dict)
    """Per-command carrier from an earlier provider to a later one — never a module global.

    The context is built once per ``preview up`` / ``preview down`` run, so a
    map published under ``UC_TABLE_MAP_HANDOFF_KEY`` by the UC provider's
    ``prepare`` is visible to the Genie provider's ``prepare`` in the same run
    and cannot leak into another preview's.
    """


class PreviewResourceProvider(Protocol):
    """Extension seam for the preview resource stages: one isolated copy per preview.

    Providers run in list order for ``env`` / ``plan`` / ``prepare`` / ``up``
    and in REVERSE list order for ``down``, so a resource that later
    providers' copies read — the UC clone schema the Genie copies point at —
    is torn down after them. ``env`` contributes runtime env pairs to the
    preview app and ``plan`` one line to the ``up --dry-run`` plan — both must
    stay side-effect free, so ``--dry-run`` makes no workspace calls.
    ``down_plan`` contributes one line to the ``down --dry-run`` plan.
    ``prepare`` runs after the workspace client exists but before the app
    rolls out: it creates what the app must start bound to and returns any
    env pairs that depend on the created resource. ``up`` runs after the app
    deploy and ``down`` after (or without) the app teardown; both receive the
    workspace client.
    """

    @property
    def name(self) -> str: ...

    def env(self, ctx: PreviewContext) -> dict[str, str]: ...

    def plan(self, ctx: PreviewContext) -> str: ...

    def down_plan(self, ctx: PreviewContext) -> str: ...

    def prepare(self, ctx: PreviewContext, ws: Any) -> dict[str, str]: ...

    def up(self, ctx: PreviewContext, ws: Any) -> None: ...

    def down(self, ctx: PreviewContext, ws: Any) -> None: ...


def _default_providers() -> list[PreviewResourceProvider]:
    """The built-in providers, in run order (``down`` runs it in reverse).

    The UC clone provider sits before the Genie provider so its ``prepare``
    publishes the clone map (``UC_TABLE_MAP_HANDOFF_KEY``) before the Genie
    provider creates or refreshes the copies, and so teardown deletes the
    copies before the clone schema they read is dropped.
    """
    from ._preview_genie import GENIE_COPY_PROVIDER  # noqa: PLC0415
    from ._preview_lakebase import LAKEBASE_BRANCH_PROVIDER  # noqa: PLC0415
    from ._preview_uc import UC_CLONE_PROVIDER  # noqa: PLC0415

    return [LAKEBASE_BRANCH_PROVIDER, UC_CLONE_PROVIDER, GENIE_COPY_PROVIDER]


# Ordered registry; stages 2-4 plug their providers in here.
PREVIEW_RESOURCE_PROVIDERS: list[PreviewResourceProvider] = _default_providers()
