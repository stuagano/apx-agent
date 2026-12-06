"""agent.toml is the platform's source of truth (docs/design/agent-toml-source-of-truth.md).

apx reads it with the SDK's own AgentProject.load and checks it against the
Python agent. It writes it only at authoring time: `agents migrate-agent-toml`
and the scaffold write it once, and `agents deploy --fix-scopes` unions the
plan's user API scopes into it (#1330)."""

from __future__ import annotations

import re
import shutil
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from ._doctor import Check, Status

if TYPE_CHECKING:
    from databricks_agentbricks.projects.agent_project import AgentProject

    from ._agents import BaseAgent
    from ._apps_authorization import AuthorizationPlan
    from ._models import AgentConfig, MemoryBackendConfig

_NAME = "agent.toml"


def load_agent_toml(project_root: Path) -> AgentProject | None:
    """The AgentProject at exactly ``project_root``, or None. Never walks up."""
    if not (project_root / _NAME).is_file():
        return None
    from databricks_agentbricks.projects.agent_project import AgentProject

    return AgentProject.load(project_root)


def platform_tool_names(project: AgentProject) -> dict[str, list[str]]:
    """agent.toml id → the tool names the LLM sees for it."""
    names: dict[str, list[str]] = {}
    for spec in project.tools:
        if spec.source.kind == "genie_agent":
            names[spec.id] = [f"{spec.id}_{m}" for m in ("ask", "poll", "query_result")]
        else:
            names[spec.id] = [spec.id]
    return names


def _declared_memory(agent: BaseAgent | None, config: AgentConfig | None) -> MemoryBackendConfig | None:
    """Memory declared on the Python agent (``memory=``), #954."""
    if config is not None and config.memory is not None:
        return config.memory
    return getattr(agent, "memory_config", None)


def needs_request_user(plan: AuthorizationPlan, config: AgentConfig | None, *,
                       agent: BaseAgent | None = None, project: AgentProject | None = None) -> bool:
    """Whether ``[auth.user] required`` must be true. build_native_manifest,
    migration and check_agent_toml share this one rule; scopes matter only then."""
    from ._platform_tools import platform_tool_leaves

    if any(op.requires_request_context for op in plan.operations) or plan.app_dependencies:
        return True
    if _declared_memory(agent, config) is not None:
        return True
    if agent is None or project is None:
        return False
    user_ids = {spec.id for spec in project.tools if spec.auth == "user"}
    return any(user_ids & (ref.ids or user_ids) for _, ref in platform_tool_leaves(agent))


def check_agent_toml(
    project_root: Path,
    agent: BaseAgent,
    plan: AuthorizationPlan,
    config: AgentConfig | None,
    *,
    runtime_only: bool = False,
) -> list[Check]:
    """Findings for agent.toml vs the Python agent. One FAIL per mismatch."""
    from databricks_agentbricks.errors import AgentCliError

    from ._platform_tools import platform_tool_leaves

    try:
        project = load_agent_toml(project_root)
    except AgentCliError as exc:
        return [Check(_NAME, Status.FAIL, str(exc), "Fix agent.toml so `agentbricks` can load it.")]
    if project is None:
        return [Check(_NAME, Status.WARN, "no agent.toml; a durable deploy needs one",
                      "Run `apx-agent agents migrate-agent-toml` to write an authored agent.toml.")]

    findings: list[Check] = []
    declared = platform_tool_names(project)
    leaves = platform_tool_leaves(agent)
    referenced: set[str] = set()
    for leaf, ref in leaves:
        unknown = sorted(ref.ids - declared.keys())
        if unknown:
            findings.append(Check(_NAME, Status.FAIL,
                                  f"{leaf._name}: platform_tools({', '.join(map(repr, unknown))}) not declared",
                                  "Declare the tool under [[tools]] in agent.toml, or remove the id."))
        ids = ref.ids or frozenset(declared)
        referenced |= ids
        python_names = {fn.__name__ for fn in leaf._tool_fns}
        clashes = sorted(python_names & {n for i in ids & declared.keys() for n in declared[i]})
        if clashes:
            findings.append(Check(_NAME, Status.FAIL,
                                  f"{leaf._name}: tool name collision {', '.join(clashes)}",
                                  "Rename the Python tool or the agent.toml tool id."))
    if runtime_only:
        return findings

    unreferenced = sorted(declared.keys() - referenced)
    if unreferenced:
        findings.append(Check(_NAME, Status.FAIL,
                              f"declared but unused: {', '.join(unreferenced)}",
                              "Reference them with platform_tools(...) on an agent, or remove them."))
    if str(project.framework) != "langgraph":
        findings.append(Check(_NAME, Status.FAIL, f"framework = {project.framework!s}",
                              'Set [agent] framework = "langgraph" (apx compiles to LangGraph).'))
    if str(project.server) != "agentbricks":
        findings.append(Check(_NAME, Status.FAIL, f"server = {project.server!s}",
                              'Set [agent] server = "agentbricks" for the durable target.'))
    if needs_request_user(plan, config, agent=agent, project=project):
        if not project.user_auth.required:
            findings.append(Check(_NAME, Status.FAIL, "tools need a request user but [auth.user] required is false",
                                  "Set [auth.user] required = true in agent.toml."))
        missing = sorted(set(plan.user_api_scopes) - set(project.user_auth.additional_api_scopes))
        if missing:
            findings.append(Check(_NAME, Status.FAIL, f"user API scopes not declared: {', '.join(missing)}",
                                  f"Add {missing} to [auth.user] additional_api_scopes in agent.toml, "
                                  "or deploy with `apx-agent agents deploy --fix-scopes`."))
    findings.extend(_store_findings(project, agent, config))
    return findings or [Check(_NAME, Status.OK, "agent.toml matches the Python agent")]


def union_agent_toml_scopes(project_root: Path, scopes: Iterable[str]) -> list[str]:
    """Union *scopes* into ``[auth.user] additional_api_scopes``; returns what was added.

    Rewrites only that one line so the rest of the authored file — comments,
    ``[[tools]]``, prompt bindings — survives (#1330). The rewrite is validated
    as TOML before it lands and re-loaded after, so a malformed edit fails here,
    not at deploy. A missing agent.toml has nothing to fix and returns ``[]``.
    """
    import click

    from ._project_gen import _toml_value

    path = project_root / _NAME
    if not path.is_file():
        return []
    project = load_agent_toml(project_root)
    if project is None:
        return []
    declared = {str(s) for s in project.user_auth.additional_api_scopes}
    missing = sorted(set(scopes) - declared)
    if not missing:
        return []
    merged = sorted(declared | set(missing))
    lines = path.read_text().splitlines(keepends=True)
    header = re.compile(r"^\s*\[\s*auth\.user\s*\]\s*(#.*)?$")
    key = re.compile(r"^\s*additional_api_scopes\s*=")
    start = next((i for i, raw in enumerate(lines) if header.match(raw)), None)
    if start is None:
        raise click.ClickException(
            f"{_NAME}: no [auth.user] section — add one with required = true and "
            f"additional_api_scopes = {_toml_value(merged)}.")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    hit = next((i for i in range(start + 1, end) if key.match(lines[i])), None)
    line = f"additional_api_scopes = {_toml_value(merged)}\n"
    if hit is None:
        lines.insert(start + 1, line)
    else:
        lines[hit] = line
    out = "".join(lines)
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"{_NAME}: rewriting additional_api_scopes would break the TOML ({exc}); "
            f"set it to {_toml_value(merged)} by hand.") from exc
    path.write_text(out)
    after = load_agent_toml(project_root)
    if after is None or {str(s) for s in after.user_auth.additional_api_scopes} != set(merged):
        raise click.ClickException(f"{_NAME}: the scope rewrite did not survive an SDK load; edit it by hand.")
    return missing


def require_agent_toml_ok(project_root: Path, agent: BaseAgent, plan: AuthorizationPlan,
                          config: AgentConfig | None, *, fix_scopes: bool = False) -> None:
    """Deploy preflight for every backend: any agent.toml FAIL stops the deploy.

    ``fix_scopes`` first unions the plan's user API scopes into the authored
    agent.toml (#1330), so adding ``genie_space=``/``vector_index=`` to
    agent.py no longer needs a hand edit before deploy.
    """
    import click

    if fix_scopes:
        added = union_agent_toml_scopes(project_root, plan.user_api_scopes)
        if added:
            click.echo(f"{_NAME}: declared user API scopes: {', '.join(added)}", err=True)
    fails = [c for c in check_agent_toml(project_root, agent, plan, config) if c.status is Status.FAIL]
    if fails:
        raise click.ClickException("agent.toml: " + "; ".join(f"{c.detail} — {c.fix}" for c in fails))


def _bound_session_store(agent: BaseAgent, config: AgentConfig, bound: str | None = None) -> str | None:
    """The session store the agent binds: the one rule build_native_manifest and migration share.

    ``bound`` is agent.toml's store: it wins where serving lets the App's store win (a
    composite's auto-derived name); a conflicting declaration falls back to the declared name."""
    from ._runtime_targets import SessionStoreConflict, inspect_target

    if bound is not None:
        try:
            return inspect_target(agent, config=config, target=config.target, session_store=bound).session_store
        except SessionStoreConflict:
            pass  # reported below as a mismatch against the declared name
    return inspect_target(agent, config=config, target=config.target).session_store


def project_session_store(project_root: Path, agent: BaseAgent, config: AgentConfig) -> str | None:
    """The session store this project's agent binds: what doctor and deploy probe (#1047).

    Raises ValueError where serving would refuse the binding; check_agent_toml words it."""
    if config.target != "durable_agent_server":
        return None
    toml = load_agent_toml(project_root)
    bound = toml.session_store if toml is not None else None
    # The SDK hands back a tomlkit String; YAML (app.yaml env) can't represent it.
    return _bound_session_store(agent, config, str(bound) if bound is not None else None)


def _store_findings(project: AgentProject, agent: BaseAgent, config: AgentConfig | None) -> list[Check]:
    declared_memory = _declared_memory(agent, config)
    memory = declared_memory.store_name if declared_memory is not None and declared_memory.type == "managed" else None
    # A Python-only agent derives no session store (inspect_target binds none without config).
    out: list[Check] = []
    try:
        session = _bound_session_store(agent, config, project.session_store) if config is not None else None
    except ValueError as exc:  # e.g. a composite without session_keys binding a store: serving would fail
        session = None
        out.append(Check(_NAME, Status.FAIL, str(exc),
                         "Declare session_keys on the composite, or remove [session_store] from agent.toml."))
    pairs = (("memory", memory, project.memory_store, "agentbricks memory bind"),
             ("session", session, project.session_store, "agentbricks sessions bind"))
    for label, declared, bound, command in pairs:
        if declared is None:
            continue
        if bound is None:
            out.append(Check(_NAME, Status.FAIL, f"managed {label} declared but no {label}_store bound",
                             f"Run `{command} <name>`."))
        elif declared is not None and declared != bound:
            out.append(Check(_NAME, Status.FAIL,
                             f"{label} store mismatch: apx {declared!r} vs agent.toml {bound!r}",
                             "Make the apx declaration (the agent's memory=) and "
                             "agent.toml name the same store."))
    return out


def stage_agent_toml(project_root: Path, staged_source: Path, log: Callable[[str], None]) -> Path:
    """Stage the authored agent.toml unchanged. Deploy never generates one (ADR 0001)."""
    authored = project_root / _NAME
    target = staged_source / _NAME
    if authored.is_symlink() or target.is_symlink():
        raise ValueError("Refusing a symlinked agent.toml.")
    if not authored.is_file():
        raise ValueError("No agent.toml: run `apx-agent agents migrate-agent-toml` to write one, then redeploy.")
    shutil.copyfile(authored, target)
    log(f"  staged authored agent.toml: {target}")
    return target


def write_agent_toml(project_root: Path, config: AgentConfig, plan: AuthorizationPlan,
                     agent: BaseAgent, *, extra_scopes: Iterable[str] = ()) -> Path:
    """One-shot migration: the SDK writes the file; apx adds [auth.user].

    ``extra_scopes`` pre-declares user API scopes the plan can't see yet — the
    scaffold's ``--genie``/``--vector-search`` (#1330) — and declaring one
    implies the request user is required.
    """
    from databricks_agentbricks.projects.agent_project import AgentProject

    from ._project_gen import _write_toml_section

    path = project_root / _NAME
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"{path} already exists; agent.toml is not overwritten")

    memory = _declared_memory(agent, config)
    memory_name = memory.store_name if memory is not None and memory.type == "managed" else None
    AgentProject.create(project_root, framework="langgraph", server="agentbricks",
                        memory_store=memory_name,
                        session_store=_bound_session_store(agent, config)).write()
    # AgentProject has no [auth.user] setter. No [[tools]] exist yet, so no project.
    extras = [s for s in extra_scopes if s not in plan.user_api_scopes]
    required = needs_request_user(plan, config, agent=agent) or bool(extras)
    lines = [path.read_text().rstrip("\n"), ""]
    _write_toml_section(lines, "auth.user", {
        "required": required,
        "additional_api_scopes": [*plan.user_api_scopes, *extras] if required else [],
    })
    path.write_text("\n".join(lines) + "\n")
    load_agent_toml(project_root)  # read-after-write: the SDK must accept what we wrote
    return path
