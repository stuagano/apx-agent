"""Load version-pinned Prompt Registry bindings from agent.toml.

Agent Bricks owns the binding table. A value stays ``catalog.schema.name`` so
``AgentProject.load`` and ``prompt_registry.schema_of`` keep working (ADR 0001:
no new ``agent.toml`` keys and no APX binding API). The pin is the upstream
MLflow version URI in a trailing comment on that line:

```toml
[experimental.prompts]
writer = "main.prompts.writer" # prompts:/main.prompts.writer/7
```

Name-only values and ``@alias`` comments are not loaded. APX does not follow a
live alias, and it does not edit the registry.

Preview environments (#1319) can re-pin a deploy without touching the
committed file: when the ``APX_PROMPT_PINS`` env var holds a JSON object
mapping a binding key to an exact ``prompts:/catalog.schema.name/<version>``
URI (set only by ``preview up`` on the preview app), that version is loaded
instead of the committed pin. The override is still an exact numbered version
of the same prompt — never an alias, never a different name.

Every deploy path grants the app service principal ``USE SCHEMA``, ``EXECUTE``,
``CREATE FUNCTION``, and ``MANAGE`` on each bound prompt schema: ``agentbricks
deploy`` grants upstream, and the Apps API paths (dedicated app and App Space)
grant after the app exists, re-granting only missing privileges.

A pinned template is filled from the agent's ``prompt_variables`` (#1350): the
outer key is the binding key, the inner mapping the placeholder name to a
str/int/float/bool value. Only ``{{ name }}`` is filled; single-brace
``{name}`` text stays as written (it may be JSON or literal text). A fully
supplied template is eligible as the instructions pin under the unchanged
selection rule (the ``instructions`` key, else the single pin); the recorded
URI and version stay the unfilled pin. A missing or extra value, a key with no
pinned prompt, and an unfilled template selected as instructions all fail
startup with ``PromptPinError``. Template pins are never promoted.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from ._resolved_versions import ResolvedVersion, record_resolved

if TYPE_CHECKING:
    from ._agents import BaseAgent
    from ._doctor import Check

# ``{{ name }}`` is MLflow's placeholder syntax and the only kind APX fills;
# ``{name}`` may be JSON or literal text, so it is detected (doctor warns) but
# never substituted. Values interpolate once, literally.
_PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}|\{(\w+)\}")
_TEMPLATE_VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_URI_TOKEN = re.compile(r"prompts:/(\S+)")
_BINDING_LINE = re.compile(
    r"""^(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<quote>['"])(?P<value>.*?)(?P=quote)\s*(?P<comment>#.*)?$"""
)
_PROMPTS_HEADER = "[experimental.prompts]"
_APPLIED: WeakKeyDictionary[BaseAgent, dict[str, LoadedPrompt]] = WeakKeyDictionary()

_GRANT_FIX = (
    "Grant USE SCHEMA, EXECUTE, CREATE FUNCTION, and MANAGE on {schema}. "
    "Every deploy path grants these to the app service principal: agentbricks deploy grants "
    "them upstream; Apps API deploy (dedicated and App Space) grants them after the app exists."
)

# The four privileges a prompt-loading identity needs on the bound schema,
# as upstream documents them.
_PROMPT_PRIVILEGES = frozenset({"USE_SCHEMA", "EXECUTE", "CREATE_FUNCTION", "MANAGE"})


class PromptPinError(ValueError):
    """``agent.toml`` has a prompt binding APX cannot pin."""


class PromptLoadError(RuntimeError):
    """A pinned prompt could not be loaded, or the loaded version disagreed with the pin."""


@dataclass(frozen=True)
class PromptBinding:
    """One ``[experimental.prompts]`` entry.

    ``uri`` is set only for an exact ``prompts:/name/version`` pin. ``error`` is
    set when the value would break upstream grant wiring or the comment does
    not match the bound name.
    """

    key: str
    name: str
    uri: str | None = None
    version: int | None = None
    alias: bool = False
    error: str | None = None


@dataclass(frozen=True)
class LoadedPrompt:
    """A pin resolved by ``mlflow.genai.load_prompt``.

    ``template`` is the raw registry text and ``uri``/``version`` the pinned
    (unfilled) coordinates, filled or not. ``variables`` keeps its original
    meaning — every placeholder-looking token, both ``{{ name }}`` and
    ``{name}`` — for the consumers that predate filling. ``filled`` is the
    interpolated text, set only when every ``{{ }}`` placeholder had a value.
    """

    key: str
    name: str
    uri: str
    version: int
    template: str
    variables: tuple[str, ...]
    template_variables: tuple[str, ...] = ()
    """The ``{{ name }}`` placeholders APX fills from ``prompt_variables``."""
    lookalikes: tuple[str, ...] = ()
    """Single-brace ``{name}`` text that looks like a placeholder; never filled."""
    filled: str | None = None
    """The interpolated text; None for plain prompts and unfilled templates."""


@dataclass(frozen=True)
class PinPullRequest:
    """The branch, text, and commands that publish a pin bump."""

    branch: str
    title: str
    body: str
    commands: list[list[str]]
    binding: PromptBinding


def read_prompt_bindings(project_root: Path) -> list[PromptBinding]:
    """Bindings in ``project_root / agent.toml``.

    An absent file or an absent ``[experimental.prompts]`` table is an empty
    list. A manifest Agent Bricks cannot load raises ``PromptPinError``.
    """
    path = project_root / "agent.toml"
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    if not any(line.strip() == _PROMPTS_HEADER for line in text.splitlines()):
        return []
    try:
        from databricks_agentbricks.projects.agent_project import AgentProject
    except ImportError as exc:
        raise PromptPinError(
            "Reading [experimental.prompts] needs the apx-agent[agentbricks] extra."
        ) from exc
    try:
        project = AgentProject.load(project_root)
    except Exception as exc:
        from databricks_agentbricks.errors import AgentCliError

        if not isinstance(exc, AgentCliError):
            raise
        raise PromptPinError(str(exc)) from exc
    lines = {match.group("key"): match for match in _section_matches(text)}
    bindings: list[PromptBinding] = []
    for key, name in project.prompts.items():
        bindings.append(_binding_from_line(key, str(name), lines.get(key)))
    return bindings


def loaded_prompts(agent: BaseAgent) -> list[LoadedPrompt]:
    """Pins already applied to ``agent``, in key order."""
    stored = _APPLIED.get(agent)
    if stored is None:
        return []
    return [stored[key] for key in sorted(stored)]


def apply_pinned_prompts(
    agent: BaseAgent,
    project_root: Path,
    *,
    loader: Callable[[str], Any] | None = None,
) -> list[LoadedPrompt]:
    """Load every version pin and, when one prompt is selected, use it as instructions.

    Name-only and alias bindings are ignored. The agent's ``prompt_variables``
    fill pinned templates (#1350); a bad declaration fails here, before any
    instructions are set. A second call with the same URIs does not contact the
    registry again. Startup calls this from ``compile_agent`` (when
    ``project_root`` is set) and from ``setup_agent``.
    """
    pins = _pins(project_root)
    current = loaded_prompts(agent)
    if not pins or [prompt.uri for prompt in current] == [binding.uri for binding in pins]:
        if not pins:
            _validate_variables([], _declared_variables(agent))
        _record(current)
        return current
    load = loader if loader is not None else _default_loader
    loaded = _validate_variables(
        [_load_one(binding, load) for binding in pins], _declared_variables(agent)
    )
    chosen = _choose_instructions(loaded)
    _APPLIED[agent] = {prompt.key: prompt for prompt in loaded}
    if chosen is not None and "_instructions" in vars(agent):
        setattr(agent, "_instructions", chosen.filled if chosen.filled is not None else chosen.template)
    _record(loaded)
    return loaded


def _declared_variables(agent: BaseAgent) -> Mapping[str, Mapping[str, Any]]:
    declared = agent._prompt_variables
    return declared if declared is not None else {}


def _validate_variables(
    loaded: list[LoadedPrompt],
    declared: Mapping[str, Mapping[str, Any]],
) -> list[LoadedPrompt]:
    """Fill each pin whose binding key has declared values; refuse bad declarations.

    A key no pinned prompt has, a value for a name the template does not
    declare, a missing value on a key the author started to fill, and values
    for a placeholder-free pin are all ``PromptPinError``. A template pin with
    no entry stays unfilled; ``_choose_instructions`` refuses it only when it
    is the instructions candidate.
    """
    by_key = {prompt.key: prompt for prompt in loaded}
    unknown = sorted(key for key in declared if key not in by_key)
    if unknown:
        raise PromptPinError(
            f"prompt_variables names {', '.join(unknown)} but no pinned prompt has that key. "
            "The outer key is the [experimental.prompts] binding key."
        )
    filled: list[LoadedPrompt] = []
    for prompt in loaded:
        values = declared.get(prompt.key)
        if not prompt.template_variables:
            if values:
                raise PromptPinError(
                    f"{prompt.key}: prompt_variables {sorted(values)} but {prompt.uri} "
                    "has no {{ }} placeholders."
                )
            filled.append(prompt)
            continue
        if values is None:
            filled.append(prompt)
            continue
        missing = [name for name in prompt.template_variables if name not in values]
        if missing:
            raise PromptPinError(
                f"{prompt.key}: no value for placeholder(s) {', '.join(missing)} of {prompt.uri}. "
                "Every {{ }} placeholder needs a value in Agent(prompt_variables=...)."
            )
        extra = sorted(name for name in values if name not in prompt.template_variables)
        if extra:
            raise PromptPinError(
                f"{prompt.key}: {', '.join(extra)} are not placeholders of {prompt.uri} "
                f"(placeholders: {', '.join(prompt.template_variables)})."
            )
        filled.append(replace(prompt, filled=_fill(prompt.template, values, key=prompt.key, uri=prompt.uri)))
    return filled


def _fill(template: str, values: Mapping[str, Any], *, key: str, uri: str) -> str:
    """Interpolate each ``{{ name }}`` once, literally.

    ``re.sub`` with a function replacement never re-scans the replacement text
    (a value holding ``{{ other }}`` stays as written) and never interprets
    backslashes. Single-brace ``{name}`` text is not a match. Callers check
    ``missing`` first, so every matched name has a value.
    """

    def replacement(match: re.Match[str]) -> str:
        name = match.group(1)
        value = values[name]
        if not isinstance(value, (str, int, float, bool)):
            raise PromptPinError(
                f"{key}: prompt_variables value for {name!r} must be a str, int, float, or bool, "
                f"got {type(value).__name__} ({uri})."
            )
        return str(value)

    return _TEMPLATE_VARIABLE.sub(replacement, template)


def load_pinned_prompts(
    project_root: Path,
    *,
    loader: Callable[[str], Any] | None = None,
) -> list[LoadedPrompt]:
    """Load and record every version pin in ``agent.toml`` without an agent in hand.

    ``eval_against_endpoint`` uses this: the agent runs in a deployed App, so
    only the pins it was deployed with are known. Same checks and errors as
    ``apply_pinned_prompts``; instructions are not touched.
    """
    load = loader if loader is not None else _default_loader
    loaded = [_load_one(binding, load) for binding in _pins(project_root)]
    _record(loaded)
    return loaded


def load_prompt_uri(
    key: str,
    uri: str,
    *,
    loader: Callable[[str], Any] | None = None,
) -> LoadedPrompt:
    """Load one exact ``prompts:/catalog.schema.name/<version>`` URI, such as a judge's instructions.

    An ``@alias`` or a name without a version raises ``PromptPinError``: APX
    does not follow a live alias. The loaded version must equal the URI's.
    """
    name = _suggest_name(uri)
    if name is None:
        raise PromptPinError(
            f"{key}: {uri!r} is not an exact prompts:/catalog.schema.name/<version> URI. "
            "APX loads pinned versions only, never an @alias."
        )
    binding = _classify_comment(key, name, uri)
    _raise_binding_errors([binding])
    return _load_one(binding, loader if loader is not None else _default_loader)


APX_PROMPT_PINS_ENV = "APX_PROMPT_PINS"
"""Preview-only re-pin: JSON ``{<binding key>: "prompts:/catalog.schema.name/<version>"}``."""


def _env_pin_overrides() -> dict[str, tuple[str, str, int]]:
    """The ``APX_PROMPT_PINS`` re-pin map: key → (name, uri, version); ``{}`` when unset.

    Every entry must be an exact ``prompts:/catalog.schema.name/<version>`` URI —
    an alias or a malformed value is a ``PromptPinError``, never silently ignored.
    """
    raw = os.environ.get(APX_PROMPT_PINS_ENV)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PromptPinError(f"{APX_PROMPT_PINS_ENV} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PromptPinError(f"{APX_PROMPT_PINS_ENV} must be a JSON object of key to prompts:/ URI.")
    overrides: dict[str, tuple[str, str, int]] = {}
    for key, uri in data.items():
        if not isinstance(key, str) or not isinstance(uri, str):
            raise PromptPinError(f"{APX_PROMPT_PINS_ENV} keys and URIs must be strings.")
        name = _suggest_name(uri)
        if name is None:
            raise PromptPinError(
                f"{APX_PROMPT_PINS_ENV} entry {key}: {uri!r} is not an exact "
                "prompts:/catalog.schema.name/<version> URI. APX pins numbered versions only, never an alias."
            )
        overrides[key] = (name, uri, int(uri.rsplit("/", 1)[1]))
    return overrides


def _with_env_override(binding: PromptBinding, overrides: dict[str, tuple[str, str, int]]) -> PromptBinding:
    """Re-pin *binding* to the preview-registered version, same prompt name only."""
    entry = overrides.get(binding.key)
    if entry is None:
        return binding
    name, uri, version = entry
    if name != binding.name:
        raise PromptPinError(
            f"{APX_PROMPT_PINS_ENV} entry {binding.key}: the override names {name} but the binding "
            f"is {binding.name}; a preview re-pin only changes the version of the bound prompt."
        )
    return PromptBinding(key=binding.key, name=binding.name, uri=uri, version=version)


def _pins(project_root: Path) -> list[PromptBinding]:
    """Version-pinned bindings in key order. Name-only and alias bindings are dropped.

    The ``APX_PROMPT_PINS`` preview re-pin (exact versions of the same prompt,
    never aliases) replaces the committed pin where set; an unknown key is an
    error, not a silent skip.
    """
    bindings = read_prompt_bindings(project_root)
    _raise_binding_errors(bindings)
    pins = [binding for binding in bindings if binding.uri is not None and binding.version is not None]
    overrides = _env_pin_overrides()
    unknown = set(overrides) - {binding.key for binding in pins}
    if unknown:
        raise PromptPinError(
            f"{APX_PROMPT_PINS_ENV} names {sorted(unknown)} but no version-pinned binding has that key."
        )
    if overrides:
        pins = [_with_env_override(binding, overrides) for binding in pins]
    return sorted(pins, key=lambda binding: binding.key)


def _resolved(loaded: list[LoadedPrompt]) -> list[ResolvedVersion]:
    return [
        ResolvedVersion(kind="prompt", key=prompt.key, name=prompt.name, uri=prompt.uri, version=str(prompt.version))
        for prompt in loaded
    ]


def _record(loaded: list[LoadedPrompt]) -> None:
    """Make ``loaded`` the prompts every later trace in this process is stamped with."""
    record_resolved("prompt", _resolved(loaded))


def check_prompt_pins(
    project_root: Path,
    *,
    online: bool,
    auth_ok: bool,
    loader: Callable[[str], Any] | None = None,
    prompt_variables: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[Check]:
    """Doctor rows for ``[experimental.prompts]``.

    Offline, or when Databricks auth is not configured, pinned rows are reported
    and the registry is not contacted. Name-only and alias rows warn that APX
    does not load them. Online, a template row runs the same missing/extra
    validation as startup against ``prompt_variables`` — the agent's declared
    values when doctor loaded it; when doctor did not load the agent (deploy
    preflight, an unimportable agent) the row warns the values are unverified
    instead.
    """
    from ._doctor import Check, Status

    try:
        bindings = read_prompt_bindings(project_root)
    except PromptPinError as exc:
        return [Check("Prompt registry", Status.FAIL, str(exc), "Fix [experimental.prompts] in agent.toml.")]
    if not bindings:
        return []
    pinned = [binding for binding in bindings if binding.uri is not None and binding.version is not None]
    candidate = next((binding.key for binding in pinned if binding.key == "instructions"), None)
    if candidate is None and len(pinned) == 1:
        candidate = pinned[0].key
    rows: list[Check] = []
    for binding in bindings:
        rows.append(_check_one(
            binding, online=online, auth_ok=auth_ok, loader=loader,
            prompt_variables=prompt_variables, selected=binding.key == candidate,
        ))
    if prompt_variables is not None:
        orphans = sorted(key for key in prompt_variables if key not in {binding.key for binding in pinned})
        if orphans:
            rows.append(Check(
                "Prompt registry (prompt_variables)",
                Status.FAIL,
                f"prompt_variables names {', '.join(orphans)} but no pinned prompt has that key.",
                "The outer key is the [experimental.prompts] binding key of a version-pinned prompt.",
            ))
    return rows


def bound_prompt_schemas(project_root: Path) -> list[str]:
    """The distinct Unity Catalog schema of every ``[experimental.prompts]`` binding, sorted.

    Name-only and alias bindings still name a schema the app principal needs. A
    malformed manifest or binding raises ``PromptPinError``: never grant on a
    schema the binding did not name.
    """
    bindings = read_prompt_bindings(project_root)
    _raise_binding_errors(bindings)
    return sorted({_schema(binding.name) for binding in bindings})


def grant_prompt_schemas(ws: Any, schemas: list[str], principal: str) -> list[str]:
    """Grant ``principal`` the missing prompt privileges on each schema; one log line per grant.

    Effective privileges are read first (inherited grants and ALL_PRIVILEGES
    count), so a re-deploy re-grants only what is missing and recreates
    nothing. Read and grant errors propagate: deploy turns them into a clear
    failure, never a silent skip.
    """
    from databricks.sdk.service.catalog import PermissionsChange, Privilege  # noqa: PLC0415

    from ._registry import held_privileges  # noqa: PLC0415

    granted: list[str] = []
    for schema in schemas:
        held = held_privileges(ws, "SCHEMA", schema, principal)
        missing = frozenset() if "ALL_PRIVILEGES" in held else _PROMPT_PRIVILEGES - held
        if not missing:
            continue
        add = [Privilege(name) for name in sorted(missing)]
        ws.grants.update("SCHEMA", schema, changes=[PermissionsChange(add=add, principal=principal)])
        shown = ", ".join(name.replace("_", " ") for name in sorted(missing))
        granted.append(f"granted {shown} on prompt schema {schema} to the app principal")
    return granted


def check_prompt_grants(
    project_root: Path,
    *,
    online: bool,
    auth_ok: bool,
    app_name: str | None = None,
    ws: Any = None,
) -> list[Check]:
    """Doctor rows for the APP PRINCIPAL's effective privileges on each bound prompt schema.

    FAIL when a privilege is missing, WARN when the grants cannot be listed
    (the checking identity lacks permission, or the API errors), and SKIP
    offline or without auth — the registry and workspace are not contacted.
    A malformed manifest reports nothing here: ``check_prompt_pins`` fails it.
    """
    from ._doctor import Check, Status

    try:
        schemas = bound_prompt_schemas(project_root)
    except PromptPinError:
        return []
    if not schemas:
        return []
    if not online or not auth_ok:
        why = "grants not contacted" if not online else "Databricks auth is not configured; grants not contacted"
        return [
            Check(
                f"Prompt grants ({schema})",
                Status.SKIP,
                f"app principal privileges on {schema} unverified; {why}",
                "Re-run doctor with workspace auth and without --offline to verify the app principal's grants.",
            )
            for schema in schemas
        ]
    if app_name is None:
        app_name = _configured_app_name(project_root)
    if app_name is None:
        return [Check("Prompt grants", Status.SKIP, "no agent configuration names the app; grants not checked")]
    if ws is None:
        from ._defaults import _make_workspace_client  # noqa: PLC0415

        try:
            ws = _make_workspace_client()
        except Exception as exc:
            return [Check("Prompt grants", Status.SKIP, f"workspace client unavailable ({str(exc)[:120]})")]
    from databricks.sdk.errors import NotFound  # noqa: PLC0415

    try:
        sp_id = ws.apps.get(app_name).service_principal_client_id
    except NotFound:
        sp_id = None
    except Exception as exc:
        return [
            Check(
                "Prompt grants",
                Status.WARN,
                f"could not read app {app_name!r} ({type(exc).__name__}: {str(exc)[:120]})",
                "Doctor reads the app as the identity running it; confirm it can read the deployed app.",
            )
        ]
    if not isinstance(sp_id, str) or not sp_id:
        return [
            Check("Prompt grants", Status.SKIP, f"{app_name!r} has no service principal yet (deploy the app first)")
        ]
    return [_prompt_schema_grant_check(schema, sp_id, ws) for schema in schemas]


def _configured_app_name(project_root: Path) -> str | None:
    """The declared app name, as the other app-principal grant checks resolve it."""
    from ._inspection import _load_agent_config  # noqa: PLC0415

    try:
        config = _load_agent_config(pyproject_path=project_root / "pyproject.toml")
    except (ValueError, OSError):
        return None  # the agent-configuration check reports the parse failure
    if config is None:
        return None
    return config.name


def _prompt_schema_grant_check(schema: str, principal: str, ws: Any) -> Check:
    from ._doctor import Check, Status
    from ._registry import held_privileges  # noqa: PLC0415

    label = f"Prompt grants ({schema})"
    try:
        held = held_privileges(ws, "SCHEMA", schema, principal)
    except Exception as exc:
        return Check(
            label,
            Status.WARN,
            f"could not list the app principal's grants on {schema} ({type(exc).__name__}: {str(exc)[:120]})",
            "Doctor reads grants as the identity running it; run it as an owner or a principal with "
            "MANAGE on the schema, or check with SHOW GRANTS.",
        )
    missing = sorted(frozenset() if "ALL_PRIVILEGES" in held else _PROMPT_PRIVILEGES - held)
    if missing:
        shown = ", ".join(name.replace("_", " ") for name in missing)
        return Check(
            label,
            Status.FAIL,
            f"app SP {principal} is missing {shown} on prompt schema {schema}",
            f"Redeploy to grant these (every deploy path grants them), or run:\n    "
            f"GRANT {shown} ON SCHEMA {schema} TO `{principal}`",
        )
    return Check(label, Status.OK, f"app SP {principal} holds the prompt privileges on {schema}", None)


def bump_prompt_pin(project_root: Path, key: str, version: int) -> PromptBinding:
    """Replace the pinned version of ``key``. Does not create a binding or contact the registry.

    The three-part name is left untouched. The rewritten file is read back and
    must show the new URI before this returns.
    """
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise PromptPinError(f"Prompt version must be a positive integer, got {version!r}.")
    current = _require_pin(project_root, key)
    if current.version == version:
        raise PromptPinError(f"{key} is already pinned at {current.uri}.")
    path = project_root / "agent.toml"
    text = path.read_text(encoding="utf-8")
    old_uri = current.uri
    new_uri = f"prompts:/{current.name}/{version}"
    if old_uri is None or old_uri not in text:
        raise PromptPinError(f"{current.uri} is not in {path}.")
    path.write_text(text.replace(old_uri, new_uri, 1), encoding="utf-8")
    updated = _require_pin(project_root, key)
    if updated.uri != new_uri or updated.version != version:
        raise PromptPinError(f"Rewrote {path} but the pin did not become {new_uri}.")
    return updated


def pin_pull_request(project_root: Path, key: str, version: int, *, base: str = "main") -> PinPullRequest:
    """Bump ``key`` and describe the git commands that open the promotion pull request."""
    before = _require_pin(project_root, key)
    updated = bump_prompt_pin(project_root, key, version)
    branch = f"pin-{key}-v{version}"
    title = f"Pin {key} to {updated.uri}"
    body = (
        f"Promote `{key}` from `{before.uri}` to `{updated.uri}`.\n\n"
        "The binding value stays the Unity Catalog name so `agentbricks deploy` can grant "
        "on the prompt schema. This pull request only bumps the pinned version. "
        "APX does not move a registry alias.\n"
    )
    root = str(project_root)
    commands = [
        ["git", "-C", root, "checkout", "-b", branch],
        ["git", "-C", root, "add", "--", "agent.toml"],
        ["git", "-C", root, "commit", "-m", title],
        ["gh", "pr", "create", "--title", title, "--body", body, "--base", base],
    ]
    return PinPullRequest(branch=branch, title=title, body=body, commands=commands, binding=updated)


def open_prompt_pin_pr(
    project_root: Path,
    key: str,
    version: int,
    *,
    base: str = "main",
    runner: Callable[[list[str], Path], str] | None = None,
) -> str:
    """Bump the pin, then run the git and ``gh pr create`` commands.

    ``runner`` receives each command and the project root. The default runner
    uses ``subprocess`` in that directory. Tests pass a runner so nothing is
    pushed. Returns the last command's stdout (the pull request URL from ``gh``).

    A failed ``git`` or ``gh`` step raises ``PromptPinError`` after restoring
    the original branch and the pre-bump ``agent.toml``. When the bump was
    already committed the branch stays and the error names it, so the user is
    never left on a stray branch with a half-made change.
    """
    path = project_root / "agent.toml"
    original = path.read_text(encoding="utf-8") if path.is_file() else None
    plan = pin_pull_request(project_root, key, version, base=base)
    run = runner if runner is not None else _run_command
    output = ""
    completed = 0
    command: list[str] = []
    try:
        for command in plan.commands:
            output = run(command, project_root)
            completed += 1
    except Exception as exc:
        state = _restore_after_pr_failure(run, project_root, path, original, plan.branch, completed)
        tool = command[0] if command else "git"
        raise PromptPinError(f"Pin bump for {key!r} failed at {tool}: {exc}. {state}") from exc
    return output.strip()


def _restore_after_pr_failure(
    run: Callable[[list[str], Path], str],
    project_root: Path,
    path: Path,
    original: str | None,
    branch: str,
    completed: int,
) -> str:
    """Undo as much of a failed pin bump as possible; describe the final state.

    ``completed`` counts the successful steps: 0 — branch creation failed, so
    only the uncommitted bump needs undoing; 1 or 2 — the branch exists but
    the bump is not committed, so the file is restored, the original branch is
    checked out (``git checkout -`` returns to the branch the bump started
    from), and the empty temporary branch is removed; 3 — the bump is
    committed and only the pull request is missing, so the original branch is
    restored and the commit stays on the named branch.
    """
    root = str(project_root)
    if completed >= 3:
        try:
            run(["git", "-C", root, "checkout", "-"], project_root)
        except Exception as exc:  # noqa: BLE001 — report the mess, do not hide the original failure
            return (
                f"Could not switch back to the branch the bump started from: {exc}. "
                f"The bump commit is on branch {branch!r}."
            )
        return f"agent.toml is unchanged on the original branch; the bump commit stays on branch {branch!r}."
    problems: list[str] = []
    if original is not None:
        try:
            path.write_text(original, encoding="utf-8")
        except OSError as exc:
            problems.append(f"restoring agent.toml failed: {exc}")
    if completed >= 1:
        for cleanup in (["git", "-C", root, "checkout", "-"], ["git", "-C", root, "branch", "-d", branch]):
            try:
                run(cleanup, project_root)
            except Exception as exc:  # noqa: BLE001 — keep cleaning up, report every step that failed
                problems.append(f"git {cleanup[3]} failed: {exc}")
    if problems:
        return "Working tree may need manual cleanup: " + "; ".join(problems) + "."
    if completed >= 1:
        return "agent.toml is unchanged and the temporary branch was removed."
    return "agent.toml is unchanged and no branch was created."


def _run_command(command: list[str], cwd: Path) -> str:
    completed = subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True)
    return completed.stdout


def instruction_pin(agent: BaseAgent) -> LoadedPrompt | None:
    """The applied pin that supplies ``agent``'s instructions, if one does.

    The same rule ``apply_pinned_prompts`` uses: the pin whose key is
    ``instructions``, else the single pin — plain, or a template whose
    placeholders were all filled. Reads the prompts applied at startup; the
    registry is not contacted.
    """
    return _choose_instructions(loaded_prompts(agent))


def promote_instruction_pin(
    project_root: Path,
    key: str,
    winner: str,
    *,
    register: Callable[..., Any] | None = None,
    runner: Callable[[list[str], Path], str] | None = None,
    pin: LoadedPrompt | None = None,
) -> str:
    """Register ``winner`` as a new version of the prompt ``key`` is bound to, then open the pin-bump pull request.

    The explicit promotion step after a human accepts an optimizer candidate.
    The binding must already be an exact version pin: an ``@alias`` or a
    name-only binding is refused before the registry is contacted, and no
    binding is created. ``pin`` is the prompt applied at startup when the
    caller has it; a template pin is refused before anything is contacted or
    created, because promotion would register filled text and strip the
    placeholders. The new version's template is the winner text only. A failed
    registration leaves ``agent.toml`` untouched; a failed ``git`` or ``gh``
    step restores the tree (see ``open_prompt_pin_pr``). Returns the pull
    request URL.
    """
    if pin is not None and pin.template_variables:
        raise PromptPinError(
            f"{pin.key} is pinned to the template {pin.uri}; promotion would register filled "
            f"text and strip its placeholder(s): {', '.join(pin.template_variables)}. "
            "Promote a plain pin, or edit the template in the registry."
        )
    binding = _require_pin(project_root, key)
    reg = register if register is not None else _default_register
    registered = reg(name=binding.name, template=winner)
    try:
        version = registered.version
    except AttributeError:
        version = None
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise PromptPinError(f"register_prompt returned version {version!r} for {binding.name}.")
    return open_prompt_pin_pr(project_root, key, version, runner=runner)


def _default_register(name: str, template: str) -> Any:
    import mlflow
    from mlflow.genai import register_prompt

    mlflow.set_registry_uri("databricks-uc")
    return register_prompt(name=name, template=template)


def _require_pin(project_root: Path, key: str) -> PromptBinding:
    bindings = read_prompt_bindings(project_root)
    _raise_binding_errors(bindings)
    match = next((binding for binding in bindings if binding.key == key), None)
    if match is None:
        raise PromptPinError(f"No [experimental.prompts] binding {key!r}.")
    if match.uri is None or match.version is None:
        hint = f'{key} = "{match.name}" # prompts:/{match.name}/<version>'
        if match.alias:
            raise PromptPinError(
                f"{key} comments an @alias. APX does not follow aliases. Pin an exact version: {hint}"
            )
        raise PromptPinError(
            f"{key} is not pinned to a version, so APX does not load it. Add a trailing comment: {hint}"
        )
    return match


def _raise_binding_errors(bindings: list[PromptBinding]) -> None:
    errors = [binding.error for binding in bindings if binding.error]
    if errors:
        raise PromptPinError("; ".join(errors))


def _check_one(
    binding: PromptBinding,
    *,
    online: bool,
    auth_ok: bool,
    loader: Callable[[str], Any] | None,
    prompt_variables: Mapping[str, Mapping[str, Any]] | None,
    selected: bool,
) -> Check:
    from ._doctor import Check, Status

    name = f"Prompt registry ({binding.key})"
    if binding.error:
        return Check(name, Status.FAIL, binding.error, "Fix the [experimental.prompts] line in agent.toml.")
    if binding.uri is None or binding.version is None:
        if binding.alias:
            detail = f"{binding.key} ({binding.name}) comments an @alias; APX does not load it."
            fix = f'Pin an exact version: {binding.key} = "{binding.name}" # prompts:/{binding.name}/<version>'
        else:
            detail = f"{binding.key} ({binding.name}) is not pinned to a version; APX does not load it."
            fix = f'Add a trailing comment: {binding.key} = "{binding.name}" # prompts:/{binding.name}/<version>'
        return Check(name, Status.WARN, detail, fix)
    if not online or not auth_ok:
        why = "registry not contacted" if not online else "Databricks auth is not configured; registry not contacted"
        return Check(
            name,
            Status.SKIP,
            f"{binding.key} pinned at {binding.uri}; {why}",
            "Re-run doctor with workspace auth and without --offline to verify access.",
        )
    load = loader if loader is not None else _default_loader
    try:
        loaded = _load_one(binding, load)
    except PromptLoadError as exc:
        return Check(name, Status.FAIL, str(exc), _GRANT_FIX.format(schema=_schema(binding.name)))
    return _variables_row(name, binding, loaded, prompt_variables=prompt_variables, selected=selected)


def _variables_row(
    name: str,
    binding: PromptBinding,
    loaded: LoadedPrompt,
    *,
    prompt_variables: Mapping[str, Mapping[str, Any]] | None,
    selected: bool,
) -> Check:
    """The online row for a loaded pin: filled, missing, or extra ``{{ }}`` values, and ``{ }`` lookalikes."""
    from ._doctor import Check, Status

    base = f"{binding.key} loaded {loaded.uri}"
    supplied = prompt_variables.get(binding.key) if prompt_variables is not None else None
    if not loaded.template_variables:
        if supplied:
            return Check(
                name,
                Status.FAIL,
                f"{base}; prompt_variables for {binding.key} but the pinned prompt has no {{{{ }}}} placeholders.",
                f"Remove the {binding.key} entry from Agent(prompt_variables=...); the pin is plain text.",
            )
        if loaded.lookalikes:
            return Check(
                name,
                Status.WARN,
                f"{base}; single-brace text ({', '.join(loaded.lookalikes)}) looks like a placeholder — "
                "APX fills only {{ name }}, so it stays as written.",
                None,
            )
        return Check(name, Status.OK, base, None)
    shown = ", ".join(loaded.template_variables)
    lookalike_note = (
        f"; single-brace text ({', '.join(loaded.lookalikes)}) looks like a placeholder — "
        "APX fills only {{ name }}, so it stays as written"
        if loaded.lookalikes
        else ""
    )
    if prompt_variables is None:
        return Check(
            name,
            Status.WARN,
            f"{base} as a template (placeholders: {shown}); doctor did not load the agent here, "
            "so its prompt_variables are unverified — startup fails when a placeholder has no value"
            f"{lookalike_note}.",
            "Run `apx-agent doctor` from the project so the agent loads, or check the values in code.",
        )
    if supplied is None:
        if selected:
            return Check(
                name,
                Status.FAIL,
                f"{base} as a template (placeholders: {shown}) and it supplies the instructions, "
                f"but no prompt_variables fill it; startup fails the same way{lookalike_note}.",
                f"Declare Agent(prompt_variables={{{binding.key!r}: {{...}}}}) with a value per placeholder.",
            )
        return Check(
            name,
            Status.WARN if loaded.lookalikes else Status.OK,
            f"{base} as a template (placeholders: {shown}); not the instructions pin, so it stays "
            f"unfilled{lookalike_note}.",
            None,
        )
    problems: list[str] = []
    missing = [variable for variable in loaded.template_variables if variable not in supplied]
    if missing:
        problems.append(f"no value for placeholder(s) {', '.join(missing)}")
    extra = sorted(variable for variable in supplied if variable not in loaded.template_variables)
    if extra:
        problems.append(f"{', '.join(extra)} are not placeholders of {loaded.uri}")
    if problems:
        return Check(
            name,
            Status.FAIL,
            f"{base} as a template (placeholders: {shown}): {'; '.join(problems)}{lookalike_note}.",
            "Every {{ }} placeholder needs a value and every supplied name must be a placeholder; "
            "startup fails the same way.",
        )
    note = f"{base} as a template (placeholders: {shown}); filled from prompt_variables"
    if selected:
        note += "; applied as instructions"
    if loaded.lookalikes:
        return Check(name, Status.WARN, note + lookalike_note + ".", None)
    return Check(name, Status.OK, note + ".", None)


def _load_one(binding: PromptBinding, loader: Callable[[str], Any]) -> LoadedPrompt:
    if binding.uri is None or binding.version is None:
        raise PromptLoadError(f"{binding.key} has no version pin.")
    try:
        prompt = loader(binding.uri)
    except PromptLoadError:
        raise
    except Exception as exc:
        raise _load_failure(binding, exc) from exc
    template = _template_of(prompt, binding.uri)
    version = _as_version(prompt.version, binding.uri)
    if version != binding.version:
        raise PromptLoadError(
            f"Pinned {binding.uri} loaded version {version}, not {binding.version}."
        )
    template_variables: list[str] = []
    lookalikes: list[str] = []
    for jinja, python in _PLACEHOLDER.findall(template):
        if jinja:
            if jinja not in template_variables:
                template_variables.append(jinja)
        elif python not in lookalikes:
            lookalikes.append(python)
    return LoadedPrompt(
        key=binding.key,
        name=binding.name,
        uri=binding.uri,
        version=version,
        template=template,
        variables=tuple(_placeholders(template)),
        template_variables=tuple(template_variables),
        lookalikes=tuple(lookalikes),
    )


def _load_failure(binding: PromptBinding, exc: BaseException) -> PromptLoadError:
    text = str(exc).strip()
    if len(text) > 200:
        text = text[:200] + "..."
    return PromptLoadError(
        f"Cannot load pinned prompt {binding.key} ({binding.uri}): {type(exc).__name__}: {text}. "
        f"The loading identity needs USE SCHEMA, EXECUTE, CREATE FUNCTION, and MANAGE on {_schema(binding.name)}. "
        "Every deploy path grants those to the app service principal: agentbricks deploy grants "
        "them upstream; Apps API deploy (dedicated and App Space) grants them after the app exists."
    )


def _default_loader(uri: str) -> Any:
    import mlflow
    from mlflow.genai import load_prompt

    mlflow.set_registry_uri("databricks-uc")
    return load_prompt(uri)


def _template_of(prompt: Any, uri: str) -> str:
    template = prompt.template
    if not isinstance(template, str):
        raise PromptLoadError(f"Pinned prompt {uri} did not return a template string.")
    return template


def _schema(name: str) -> str:
    from databricks_agentkit.runtime.prompt_registry import schema_of

    return schema_of(name)


def _as_version(value: Any, uri: str) -> int:
    if isinstance(value, bool):
        raise PromptLoadError(f"Pinned prompt {uri} returned version {value!r}.")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit() and not (len(value) > 1 and value.startswith("0")):
        return int(value)
    raise PromptLoadError(f"Pinned prompt {uri} returned version {value!r}.")


def _placeholders(template: str) -> list[str]:
    found: list[str] = []
    for jinja, python in _PLACEHOLDER.findall(template):
        name = jinja if jinja else python
        if name not in found:
            found.append(name)
    return found


def _choose_instructions(loaded: list[LoadedPrompt]) -> LoadedPrompt | None:
    """The instructions candidate: the pin keyed ``instructions``, else the single pin.

    A plain candidate applies as before. A template candidate applies only when
    every ``{{ }}`` placeholder was filled; without values it is a startup
    error naming the placeholders, not a silent skip. A template that is not
    the candidate (another pin is keyed ``instructions``, or several pins have
    no ``instructions`` key) stays available unfilled in ``loaded_prompts``.
    """
    candidate = next((prompt for prompt in loaded if prompt.key == "instructions"), None)
    if candidate is None:
        if len(loaded) != 1:
            return None
        candidate = loaded[0]
    if candidate.template_variables and candidate.filled is None:
        raise PromptPinError(
            f"{candidate.key} is pinned to the template {candidate.uri}, which supplies the "
            f"instructions, but no prompt_variables fill its placeholder(s): "
            f"{', '.join(candidate.template_variables)}. Declare Agent(prompt_variables=...) "
            "or pin a plain prompt."
        )
    return candidate


def _upstream_name(name: str) -> bool:
    if any(char.isspace() or char in "/:@" for char in name):
        return False
    parts = name.split(".")
    return len(parts) == 3 and all(parts)


def _binding_from_line(key: str, name: str, match: re.Match[str] | None) -> PromptBinding:
    if not _upstream_name(name):
        return PromptBinding(key=key, name=name, error=_bad_value(key, name))
    if match is None:
        return PromptBinding(
            key=key,
            name=name,
            error=(
                f"{key} is not a single line under [experimental.prompts], so its version comment "
                "cannot be read. Keep it on one line: "
                f'{key} = "{name}" # prompts:/{name}/<version>'
            ),
        )
    if match.group("value") != name:
        return PromptBinding(
            key=key,
            name=name,
            error=f"{key} line value {match.group('value')!r} does not match the loaded name {name!r}.",
        )
    return _classify_comment(key, name, match.group("comment"))


def _bad_value(key: str, value: str) -> str:
    suggested = _suggest_name(value)
    example = (
        f'{key} = "{suggested}" # {value}'
        if suggested is not None and value.startswith("prompts:/") and "@" not in value
        else f'{key} = "catalog.schema.name" # prompts:/catalog.schema.name/<version>'
    )
    return (
        f"[experimental.prompts] {key} = {value!r} is not a catalog.schema.name. "
        "agentbricks deploy grants with schema_of on that value, so a URI in the value breaks the grant. "
        f"Keep the three-part name and pin the version in a trailing comment: {example}"
    )


def _suggest_name(value: str) -> str | None:
    if not value.startswith("prompts:/"):
        return None
    rest = value[len("prompts:/"):]
    if "/" not in rest or "@" in rest:
        return None
    name, version = rest.rsplit("/", 1)
    if not version.isdigit() or not _upstream_name(name):
        return None
    return name


def _classify_comment(key: str, name: str, comment: str | None) -> PromptBinding:
    if comment is None:
        return PromptBinding(key=key, name=name)
    tokens = _URI_TOKEN.findall(comment)
    if not tokens:
        return PromptBinding(key=key, name=name)
    pins: list[tuple[str, int]] = []
    aliases = False
    for token in tokens:
        if "@" in token or "/" not in token:
            aliases = True
            continue
        prompt_name, raw_version = token.rsplit("/", 1)
        if not raw_version.isdigit() or raw_version.startswith("0"):
            return PromptBinding(
                key=key,
                name=name,
                error=f"{key} version in {comment.strip()!r} must be a positive integer without leading zeros.",
            )
        if prompt_name != name:
            return PromptBinding(
                key=key,
                name=name,
                error=(
                    f"{key} is bound to {name} but the comment pins prompts:/{token}. "
                    "The URI name and the binding value must be the same prompt."
                ),
            )
        pins.append((f"prompts:/{token}", int(raw_version)))
    if pins and aliases:
        return PromptBinding(
            key=key,
            name=name,
            error=f"{key} comment mixes a version pin and an @alias. Pin only prompts:/{name}/<version>.",
        )
    if len(pins) > 1:
        return PromptBinding(key=key, name=name, error=f"{key} comment pins more than one version.")
    if not pins:
        return PromptBinding(key=key, name=name, alias=aliases)
    uri, version = pins[0]
    return PromptBinding(key=key, name=name, uri=uri, version=version)


def _section_matches(text: str) -> list[re.Match[str]]:
    capturing = False
    matches: list[re.Match[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == _PROMPTS_HEADER:
            capturing = True
            continue
        if capturing and stripped.startswith("[") and stripped.endswith("]"):
            break
        if not capturing:
            continue
        match = _BINDING_LINE.match(stripped)
        if match is not None:
            matches.append(match)
    return matches
