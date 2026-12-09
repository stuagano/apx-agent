"""Per-preview Genie space copies and promote on merge — stage 3 (#1319).

A project that declares Genie spaces as code (``[tool.apx.preview]
genie_spaces = ["genie/sales.yml", ...]``) gets one copy per declared file for
each preview, titled ``<title> [preview <slug>]`` and carrying the file's
``serialized_space``. When the UC clone provider cloned the declared tables
(``preview up --clone-tables``, stage 4), the copy's data sources — tables and
metric views — are rewritten to the clones before the copy is created, and a
reused copy is updated in place when its sources differ from the clone map;
tables that were skipped or failed to clone keep main's identifier. The
committed file and its ``deployments`` are never touched, and re-running
``preview up`` reuses the copy found by that exact title.

The preview app is bound to the copies, never to main:

* the genie factories (``genie_tool`` / ``genie_query_tool`` /
  ``genie_agent_tool``) read ``APX_GENIE_SPACE_OVERRIDES`` — a JSON map of
  main's space id to the copy id — at import time inside the preview app
  (``genie.apply_space_override``);
* ``agent.toml`` ``[[tools]]`` ``genie_agent`` bindings are repointed with the
  same map by staging the rewrite into ``agent.toml`` for the deploy only and
  restoring the file byte-for-byte afterwards — the same contract the bundle
  path uses for its throwaway target.

Grants reuse the deploy helpers: after the preview app exists, the app
principal gets any missing ``CAN RUN`` on each copy and ``CAN USE`` on its
warehouse, for ``auth = "app"`` bindings only, re-granting only what is
missing. Tables and volumes are never granted; the exact ``GRANT`` statements
are printed.

When the branch changes the pinned instructions, ``preview up`` registers the
branch text as a new numbered version of the bound prompt and pins only the
preview deploy to it (``APX_PROMPT_PINS``; the committed pin stands, and an
alias is never created or followed). ``preview promote`` — run on merge —
pushes each declared file to main's recorded space in place and opens (or
updates) the pin-bump PR through ``promote_instruction_pin``. Promotion never
deletes a space, never runs for a closed-unmerged PR, never merges anything,
and never touches preview data.
"""

from __future__ import annotations

import contextlib
import copy
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from . import _prompt_pins
from ._env import resolve_env_var
from ._genie_access import app_genie_bindings, ensure_app_genie_access, table_grant_statements
from ._genie_space_as_code import (
    GenieSpaceConfig,
    GenieSpaceConfigError,
    GenieSpacePlan,
    _diff,
    _document,
    _find_by_title,
    delete_space,
    load_config,
    preview_copy_title,
    push_to_recorded,
    validate_config,
    workspace_host,
)
from ._inspection import static_agent_setting
from ._preview_lakebase import read_preview_table
from .genie import GENIE_SPACE_OVERRIDES_ENV

if TYPE_CHECKING:
    from ._preview import PreviewContext


# ---------------------------------------------------------------------------
# Declared space-as-code files (local files only — safe for --dry-run)
# ---------------------------------------------------------------------------


def resolve_genie_space_files(cwd: Path) -> list[Path]:
    """The declared space-as-code files: ``[tool.apx.preview] genie_spaces``, in order."""
    raw = read_preview_table(cwd).get("genie_spaces")
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(entry, str) or not entry.strip() for entry in raw):
        raise click.ClickException(
            "[tool.apx.preview] genie_spaces must be a list of space-as-code file paths."
        )
    files: list[Path] = []
    for entry in raw:
        path = cwd / entry.strip()
        if not path.is_file():
            raise click.ClickException(
                f"[tool.apx.preview] genie_spaces entry {entry!r} does not exist ({path})."
            )
        files.append(path)
    return list(dict.fromkeys(files))


def _load_declared(path: Path) -> GenieSpaceConfig:
    try:
        config = load_config(path)
    except GenieSpaceConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    errors = validate_config(config)
    if errors:
        raise click.ClickException(f"{path}: invalid Genie Agent config:\n  " + "\n  ".join(errors))
    return config


# ---------------------------------------------------------------------------
# The copies (online; never during --dry-run)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CopyOutcome:
    path: Path
    title: str
    copy_title: str
    copy_id: str
    main_id: str | None  # main's space id when resolvable (recorded id, else unique title match)
    created: bool


def rewrite_data_sources(serialized_space: dict[str, Any], table_map: dict[str, str]) -> dict[str, Any]:
    """Deep-copy *serialized_space* with ``data_sources`` identifiers remapped to the clones.

    ``tables`` and ``metric_views`` identifiers found in *table_map* (main →
    clone) are replaced; every other field — instructions, join specs,
    volumes — is kept. An identifier missing from the map (a table that was
    skipped or failed to clone) keeps main's name.
    """
    rewritten = copy.deepcopy(serialized_space)
    if not table_map:
        return rewritten
    sources = rewritten.get("data_sources")
    if not isinstance(sources, dict):
        return rewritten
    for kind in ("tables", "metric_views"):
        items = sources.get(kind)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            identifier = item.get("identifier")
            if isinstance(identifier, str) and identifier in table_map:
                item["identifier"] = table_map[identifier]
    return rewritten


def _refresh_copy_sources(ws: Any, copy_id: str, table_map: dict[str, str]) -> None:
    """Update a reused copy in place when its data sources differ from the clone map.

    Only the copy is ever updated — main's recorded space never is. Rewriting
    the copy's own document through the map is a fixed point: once every
    mapped identifier points at its clone, later runs make no update.
    """
    live = ws.genie.get_space(copy_id, include_serialized_space=True)
    current: Any = None
    if live.serialized_space:
        try:
            current = json.loads(live.serialized_space)
        except ValueError:
            current = None
    if not isinstance(current, dict):
        click.echo(
            f"# genie: copy {copy_id} returned no readable serialized_space; "
            "its data sources stay as they are",
            err=True,
        )
        return
    rewritten = rewrite_data_sources(current, table_map)
    if rewritten == current:
        return
    ws.genie.update_space(
        copy_id,
        title=live.title,
        description=live.description,
        warehouse_id=live.warehouse_id,
        serialized_space=json.dumps(rewritten),
    )
    click.echo(
        f"# genie: updated copy {copy_id} in place — its data sources now read the preview's UC clones",
        err=True,
    )


def _resolve_copies(
    ctx: PreviewContext,
    ws: Any,
    *,
    create: bool,
    table_map: dict[str, str] | None = None,
) -> list[_CopyOutcome]:
    """Find (or, in ``prepare``, create) the preview copy of each declared file.

    Reuse is keyed on the exact preview title, so a re-run never creates a
    second copy and main's recorded space is never updated. *table_map* is the
    UC clone provider's main→clone map (stage 4): a created copy's data
    sources are rewritten through it, and a reused copy is updated in place
    when its sources differ — both in ``prepare`` only (``create=True``);
    ``up`` reads the copies without touching them.
    """
    remap = table_map if table_map is not None else {}
    outcomes: list[_CopyOutcome] = []
    host = workspace_host(ws)
    for path in resolve_genie_space_files(ctx.cwd):
        config = _load_declared(path)
        copy_title = preview_copy_title(config.title, ctx.slug)
        existing = _find_by_title(ws, copy_title)
        if existing:
            copy_id, created = existing[0], False
            click.echo(f"# genie: reusing copy {copy_id} ({copy_title!r})", err=True)
            if create and remap:
                _refresh_copy_sources(ws, copy_id, remap)
        elif create:
            created_space = ws.genie.create_space(
                warehouse_id=config.warehouse_id,
                serialized_space=json.dumps(rewrite_data_sources(config.serialized_space, remap)),
                title=copy_title,
                description=config.description,
                parent_path=config.parent_path,
            )
            copy_id, created = created_space.space_id, True
            click.echo(f"# genie: created copy {copy_id} ({copy_title!r})", err=True)
        else:
            click.echo(f"# genie: copy {copy_title!r} not found; nothing to act on", err=True)
            continue
        main_id = config.deployments.get(host)
        if main_id is None:
            matches = _find_by_title(ws, config.title)
            if len(matches) == 1:
                main_id = matches[0]
        outcomes.append(_CopyOutcome(path, config.title, copy_title, copy_id, main_id, created))
    return outcomes


def _overrides(outcomes: list[_CopyOutcome]) -> dict[str, str]:
    """main's space id → the copy id, for every copy whose main id is resolvable."""
    return {outcome.main_id: outcome.copy_id for outcome in outcomes if outcome.main_id is not None}


# ---------------------------------------------------------------------------
# Binding: the factory env map and the staged agent.toml rewrite
# ---------------------------------------------------------------------------


def overrides_from_env_pairs(pairs: Any) -> dict[str, str]:
    """Read the ``APX_GENIE_SPACE_OVERRIDES`` map back out of deploy env pairs."""
    for pair in pairs:
        name, _, value = pair.partition("=")
        if name != GENIE_SPACE_OVERRIDES_ENV:
            continue
        try:
            data = json.loads(value)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(val) for key, val in data.items()}
    return {}


@contextlib.contextmanager
def staged_space_bindings(cwd: Path, overrides: dict[str, str]) -> Iterator[None]:
    """Repoint ``agent.toml`` ``genie_agent`` space ids at the copies for one deploy.

    The runtime reads ``space_id`` from the file as-is, so the preview deploy
    stages the rewrite and the file is restored byte-for-byte afterwards —
    committed files never change (the same contract as the throwaway bundle
    target). The staged file also routes the deploy's own ``auth = "app"``
    grant step at the copies. Space ids are 32-hex strings, so a plain
    replacement cannot collide with prose.
    """
    path = cwd / "agent.toml"
    if not overrides or not path.is_file():
        yield
        return
    original = path.read_bytes()
    rewritten = original.decode("utf-8")
    for main_id, copy_id in overrides.items():
        rewritten = rewritten.replace(main_id, copy_id)
    if rewritten.encode("utf-8") == original:
        yield
        return
    path.write_text(rewritten, encoding="utf-8")
    click.echo("# genie: staged the preview space ids into agent.toml; it is restored after the deploy", err=True)
    try:
        yield
    finally:
        path.write_bytes(original)
        click.echo("# genie: restored agent.toml (preview space ids removed)", err=True)


# ---------------------------------------------------------------------------
# Prompt pins: register the branch instructions; pin only the preview
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromptOverridePlan:
    """The pinned instructions binding and the branch's static instructions text."""

    key: str
    name: str
    uri: str
    instructions: str


def plan_prompt_override(cwd: Path) -> PromptOverridePlan | None:
    """The instruction pin the branch could move, or None. Local files only.

    The chooser mirrors ``_prompt_pins._choose_instructions``: the pin keyed
    ``instructions``, else the single pin. The branch text is the literal
    ``instructions=`` in ``agent.py`` (never imported); anything non-literal
    keeps the committed pin.
    """
    try:
        bindings = _prompt_pins.read_prompt_bindings(cwd)
    except _prompt_pins.PromptPinError:
        return None
    pins = [binding for binding in bindings if binding.uri is not None and binding.version is not None]
    if not pins:
        return None
    chosen = next((binding for binding in pins if binding.key == "instructions"), None)
    if chosen is None:
        if len(pins) != 1:
            return None
        chosen = pins[0]
    text = static_agent_setting(cwd / "agent.py", "instructions")
    if not isinstance(text, str) or not text.strip():
        return None
    assert chosen.uri is not None  # narrowed by the pins filter above
    return PromptOverridePlan(key=chosen.key, name=chosen.name, uri=chosen.uri, instructions=text)


def prepare_prompt_override(
    cwd: Path,
    *,
    loader: Callable[[str], Any] | None = None,
    register: Callable[..., Any] | None = None,
) -> dict[str, str]:
    """Register changed branch instructions as a new version; return the preview pin env.

    The committed pin is loaded and compared with the branch's instructions.
    An unchanged pin returns ``{}``. A changed one is registered as a new
    numbered version of the same prompt (never an alias) and returned as the
    ``APX_PROMPT_PINS`` re-pin, so only the preview deploy loads it. A failure
    to load or register fails the preview loudly — a silently unpinned preview
    would test the wrong prompt.
    """
    plan = plan_prompt_override(cwd)
    if plan is None:
        return {}
    try:
        loaded = _prompt_pins.load_prompt_uri(plan.key, plan.uri, loader=loader)
    except _prompt_pins.PromptLoadError as exc:
        raise click.ClickException(str(exc)) from exc
    if loaded.template_variables:
        click.echo(
            f"# prompts: {plan.key} is a template (placeholders: {', '.join(loaded.template_variables)}); "
            "not an instructions pin — the preview keeps the committed pin",
            err=True,
        )
        return {}
    if loaded.template == plan.instructions:
        click.echo(f"# prompts: {plan.key} is already pinned at the branch text ({plan.uri})", err=True)
        return {}
    reg = register if register is not None else _prompt_pins._default_register
    registered = reg(name=plan.name, template=plan.instructions)
    version = getattr(registered, "version", None)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise click.ClickException(f"register_prompt returned version {version!r} for {plan.name}.")
    click.echo(
        f"# prompts: registered the branch instructions as version {version} of {plan.name}; "
        "the preview deploy is pinned to it (the committed pin stands)",
        err=True,
    )
    return {_prompt_pins.APX_PROMPT_PINS_ENV: json.dumps({plan.key: f"prompts:/{plan.name}/{version}"})}


def promote_instruction(
    cwd: Path,
    *,
    loader: Callable[[str], Any] | None = None,
    register: Callable[..., Any] | None = None,
    runner: Callable[[list[str], Path], str] | None = None,
) -> str | None:
    """Register the merged instructions and open the pin-bump PR; None when already current.

    Goes through ``promote_instruction_pin``: the binding must be an exact
    version pin (an alias is refused), the merged text is registered as a new
    numbered version of the same prompt, and the PR — opened, never merged —
    bumps only the pin comment.
    """
    plan = plan_prompt_override(cwd)
    if plan is None:
        return None
    try:
        loaded = _prompt_pins.load_prompt_uri(plan.key, plan.uri, loader=loader)
    except _prompt_pins.PromptLoadError as exc:
        raise click.ClickException(str(exc)) from exc
    if loaded.template == plan.instructions:
        return None
    if loaded.template_variables:
        raise click.ClickException(
            f"prompts: {plan.key} is a template (placeholders: {', '.join(loaded.template_variables)}); "
            "promotion would register filled text and strip them. Promote a plain pin, "
            "or edit the template in the registry."
        )
    return _prompt_pins.promote_instruction_pin(
        cwd, plan.key, plan.instructions, register=register, runner=runner, pin=loaded
    )


# ---------------------------------------------------------------------------
# Promote on merge
# ---------------------------------------------------------------------------


def pr_is_merged(
    pr_number: int,
    cwd: Path,
    *,
    runner: Callable[[list[str], Path], str] | None = None,
) -> bool:
    """True when the PR merged. Unverifiable refuses to promote — never a guess."""
    run = runner if runner is not None else _prompt_pins._run_command
    try:
        out = run(["gh", "pr", "view", str(pr_number), "--json", "merged", "--jq", ".merged"], cwd)
    except Exception as exc:
        raise click.ClickException(
            f"Could not verify the merge state of PR #{pr_number} ({exc}); refusing to promote."
        ) from exc
    return out.strip() == "true"


def promote_spaces(cwd: Path, ws: Any) -> list[tuple[Path, GenieSpacePlan]]:
    """Push each declared file to main's recorded space, in place. Never creates or deletes."""
    results: list[tuple[Path, GenieSpacePlan]] = []
    for path in resolve_genie_space_files(cwd):
        config = _load_declared(path)
        try:
            result = push_to_recorded(ws, config)
        except GenieSpaceConfigError as exc:
            raise click.ClickException(f"{path}: {exc}") from exc
        click.echo(
            f"# genie: {path.name}: {result.action} {result.space_id} "
            "(recorded id, in place; never created, never deleted)",
            err=True,
        )
        results.append((path, result))
    return results


def echo_promote_plan(cwd: Path, pr_number: int | None) -> None:
    """The ``preview promote --dry-run`` plan; local files only, no workspace or git/gh calls."""
    click.echo("# DRY RUN — promote plan only; no workspace, git, or gh calls")
    if pr_number is not None:
        click.echo(
            f"check: verify PR #{pr_number} is merged (gh pr view); a closed-unmerged PR is a no-op"
        )
    files = resolve_genie_space_files(cwd)
    if not files:
        click.echo("spaces: no declared Genie space files ([tool.apx.preview] genie_spaces); nothing to push")
    for path in files:
        config = _load_declared(path)
        recorded = ", ".join(f"{host} -> {space_id}" for host, space_id in config.deployments.items())
        click.echo(
            f"spaces: update main's recorded space on this workspace in place from {path.name} "
            f"(recorded: {recorded or 'NONE — promote would fail: push the file to this workspace first'}; "
            "never create, never delete)"
        )
        desired = _document(config.title, config.description, config.warehouse_id, config.serialized_space)
        click.echo("document that would be pushed (the live diff needs the workspace; not read in a dry run):")
        click.echo(_diff(None, desired))
    plan = plan_prompt_override(cwd)
    if plan is None:
        click.echo("prompts: no pinned instructions to promote")
    else:
        click.echo(
            f"prompts: if the merged instructions differ from {plan.uri}, register them as a new numbered "
            f"version of {plan.name} and open (or update) the pin-bump PR — never an alias, never a merge"
        )
    click.echo(
        "promotion never touches preview data: no rows, conversations, memories, Lakebase branches, "
        "or UC clones are copied or promoted; nothing is merged by this command"
    )


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------


def _prompt_plan_line(cwd: Path) -> str:
    plan = plan_prompt_override(cwd)
    if plan is None:
        return "prompts: no pinned instructions to preview (the committed pin stands)"
    return (
        f"prompts: if the branch instructions differ from {plan.uri}, register them as a new numbered "
        f"version of {plan.name} and pin only the preview to it ({_prompt_pins.APX_PROMPT_PINS_ENV}; "
        "never an alias)"
    )


@dataclass(frozen=True)
class GenieCopyProvider:
    """One preview-titled Genie space copy per declared space-as-code file (#1319, stage 3)."""

    name: str = "genie-spaces"

    def env(self, ctx: PreviewContext) -> dict[str, str]:
        """Static env: none — the copy ids exist only after ``prepare`` creates the copies."""
        return {}

    def plan(self, ctx: PreviewContext) -> str:
        files = resolve_genie_space_files(ctx.cwd)
        parts: list[str] = []
        if not files:
            parts.append(
                "no declared Genie space files ([tool.apx.preview] genie_spaces); "
                "no space copies — no Genie calls"
            )
        else:
            for path in files:
                config = _load_declared(path)
                parts.append(
                    f"get-or-create copy {preview_copy_title(config.title, ctx.slug)!r} of {config.title!r} "
                    "(the file's serialized_space, with data sources rewritten to the preview's UC "
                    "clones when --clone-tables cloned them — main's tables otherwise; the file and "
                    "its deployments stay unchanged; the copy is reused on re-up and its sources "
                    "updated in place when the clone map changed)"
                )
            parts.append(
                f"bind {GENIE_SPACE_OVERRIDES_ENV}=<main id → copy id> for the genie factories, and stage "
                "the same rewrite into agent.toml [[tools]] genie_agent bindings for the deploy only "
                "(restored byte-for-byte after)"
            )
            parts.append(
                'grant the preview app principal CAN RUN on each copy and CAN USE on its warehouse for '
                'auth = "app" bindings only, re-granting only what is missing; table/volume GRANTs are '
                "printed, never granted"
            )
        parts.append(_prompt_plan_line(ctx.cwd))
        return "; ".join(parts)

    def down_plan(self, ctx: PreviewContext) -> str:
        files = resolve_genie_space_files(ctx.cwd)
        if not files:
            return "no declared Genie space files; no space copies to delete — no Genie calls"
        parts = []
        for path in files:
            config = _load_declared(path)
            parts.append(
                f"delete copy {preview_copy_title(config.title, ctx.slug)!r} "
                "(skip when already gone; refuse any space without the [preview] marker)"
            )
        return "; ".join(parts)

    def prepare(self, ctx: PreviewContext, ws: Any) -> dict[str, str]:
        """Create/reuse the copies and register the prompt pin; return the bind env.

        Runs after the workspace client exists — never during ``--dry-run`` —
        so the preview app starts already bound to the copies. The UC clone
        provider runs earlier in provider order, so its main→clone map is read
        from ``ctx.handoff`` here and the copies' data sources are rewritten
        to the clones (a reused copy is updated in place when they differ).
        """
        from ._preview import UC_TABLE_MAP_HANDOFF_KEY  # noqa: PLC0415

        env: dict[str, str] = {}
        if resolve_genie_space_files(ctx.cwd):
            table_map = ctx.handoff.get(UC_TABLE_MAP_HANDOFF_KEY)
            overrides = _overrides(_resolve_copies(ctx, ws, create=True, table_map=table_map))
            if overrides:
                env[GENIE_SPACE_OVERRIDES_ENV] = json.dumps(overrides, sort_keys=True)
        env.update(prepare_prompt_override(ctx.cwd))
        return env

    def up(self, ctx: PreviewContext, ws: Any) -> None:
        """Grant the preview app principal on the copies, ``auth = "app"`` bindings only.

        Same helper as Apps API deploy: any missing ``CAN RUN`` on the copy and
        ``CAN USE`` on its warehouse, re-granting only what is missing. Tables
        and volumes are never granted — the statements are printed.
        """
        if not resolve_genie_space_files(ctx.cwd):
            return
        overrides = _overrides(_resolve_copies(ctx, ws, create=False))
        bindings = [
            binding
            for binding in app_genie_bindings(ctx.cwd)
            if resolve_env_var(binding.space_id) in overrides
        ]
        if not bindings:
            return
        principal = getattr(ws.apps.get(ctx.app_name), "service_principal_client_id", None)
        if not isinstance(principal, str) or not principal:
            raise click.ClickException(
                f"Cannot grant Genie access: the preview app {ctx.app_name!r} has no service principal."
            )
        for binding in bindings:
            copy_id = overrides[resolve_env_var(binding.space_id)]
            try:
                granted = ensure_app_genie_access(ws, copy_id, principal)
            except Exception as exc:
                raise click.ClickException(
                    f"Could not grant the preview app principal on Genie copy {copy_id}: {exc}. "
                    "A permission error is not skipped; grant access and rerun."
                ) from exc
            for line in granted:
                click.echo(f"# genie: {line}", err=True)
            read = table_grant_statements(ws, copy_id, principal)
            if read.statements:
                click.echo(
                    f"# genie: the preview app principal still needs table/volume access for copy "
                    f"{copy_id}; previews never grant tables or volumes. Apply:",
                    err=True,
                )
                for statement in read.statements:
                    click.echo(f"#   {statement}", err=True)

    def down(self, ctx: PreviewContext, ws: Any) -> None:
        """Delete the copies; tolerate already-gone; refuse a title without the preview marker."""
        for path in resolve_genie_space_files(ctx.cwd):
            config = _load_declared(path)
            copy_title = preview_copy_title(config.title, ctx.slug)
            found = _find_by_title(ws, copy_title)
            if not found:
                click.echo(f"# genie: copy {copy_title!r} already gone", err=True)
                continue
            for space_id in found:
                try:
                    deleted = delete_space(ws, space_id)
                except GenieSpaceConfigError as exc:
                    raise click.ClickException(str(exc)) from exc
                if deleted:
                    click.echo(f"# genie: deleted copy {space_id} ({copy_title!r})", err=True)
                else:
                    click.echo(f"# genie: copy {space_id} already gone", err=True)


GENIE_COPY_PROVIDER = GenieCopyProvider()
