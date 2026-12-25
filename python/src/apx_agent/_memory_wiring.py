"""E3b: Declarative memory/session backend attach logic.

Two entry points:

- ``attach_declared_memory(agent, config, ws)`` — build config-declared
  memory + example stores and merge them into the agent via
  ``agent._register_tool``.  Called from ``finalize_agent`` before the
  A2A card snapshot (``_wiring.py:229``).  Idempotent via sentinel.

- ``resolve_conversation_store(config, ws, override=None)`` — return the
  explicit override if provided; else build a conversation store from
  ``config.session``; else ``None``.  Called in the ``create_app``
  lifespan to feed ``mount_invocations_route``.

Principal threading: memory tools emitted here carry a
``_principal: Dependencies.Principal`` dep param (via
``make_memory_tools(_use_dep_principal=True)``) so the per-request OBO
identity threads through the resolved-deps closure — the same mechanism
that maps user dependencies to ``ctx.user_ws`` and service dependencies to
``ctx.service_ws``.
"""
from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from ._models import AgentConfig

logger = logging.getLogger(__name__)

LAKEBASE_DEPRECATION = (
    "apx's Lakebase stores are deprecated (ADR 0001): declare type='managed' instead. "
    "History is not migrated. See docs/running/managed-stores.md."
)


@functools.cache
def _warn_lakebase_deprecated(kind: str) -> None:
    """Warn once per process per store kind; the store still builds."""
    logger.warning("%s type='lakebase': %s", kind, LAKEBASE_DEPRECATION)


def _build_lakebase_vector_store(
    ws: Any, cfg: Any, host: str, store_cls: Any, default_table: str
) -> Any:
    """Build a Lakebase vector store — shared by the memory and example builders.

    Carries the pipeline both duplicated: ``build_lakebase_engine``,
    ``make_embedding_fn`` and the store constructor (``engine``,
    ``embedding_fn``, ``embedding_dim``, ``table_name or default_table``,
    ``auto_create``, ``ensure_extension``). Callers keep their own validation,
    deprecation warning and unset-``$ENV_VAR`` fail-open behavior, and pass
    their own store class and default table.
    """
    from ._embeddings import make_embedding_fn  # noqa: PLC0415
    from ._lakebase_engine import build_lakebase_engine  # noqa: PLC0415

    engine = build_lakebase_engine(ws=ws, database=cfg.database, host=host)
    embed_fn = make_embedding_fn(ws, cfg.embedding_model)
    return store_cls(
        engine=engine,
        embedding_fn=embed_fn,
        embedding_dim=cfg.embedding_dim,
        table_name=cfg.table_name or default_table,
        auto_create=cfg.auto_create,
        ensure_extension=cfg.ensure_extension,
    )


# ---------------------------------------------------------------------------
# Store factories
# ---------------------------------------------------------------------------


def _build_memory_store(cfg: Any, ws: Any | None) -> Any:
    """Build the memory store for the given config.

    Raises ``ValueError`` for missing required fields.
    Returns ``None`` when lakebase is requested with ``ws=None``, or when its
    ``host`` is an unset ``$ENV_VAR`` reference (infra not configured — the
    implicit "persistent" knob's default shape; caller logs and skips).
    """
    from ._memory import InMemoryMemoryStore  # noqa: PLC0415

    if cfg.type == "inmemory":
        return InMemoryMemoryStore()

    if cfg.type == "lakebase":
        _warn_lakebase_deprecated("memory")
        if ws is None:
            return None
        if not cfg.host:
            raise ValueError(
                "memory= type='lakebase' requires host (the "
                "Lakebase project endpoint or instance DNS)."
            )
        # Resolve $ENV_VAR in host — imported locally to avoid top-level
        # _memory_wiring → _wiring cycle (Task 1.5 makes _wiring import us).
        from ._wiring import _resolve_env_var  # noqa: PLC0415

        host = _resolve_env_var(cfg.host)
        if not host:
            # cfg.host names an env var (e.g. "${LAKEBASE_HOST}") that isn't set —
            # infra not configured, not a config mistake. Fail open.
            return None
        if not cfg.database:
            raise ValueError(
                "memory= type='lakebase' requires database."
            )
        if not cfg.embedding_model:
            raise ValueError(
                "memory= type='lakebase' requires embedding_model."
            )
        if cfg.embedding_dim is None:
            raise ValueError(
                "memory= type='lakebase' requires embedding_dim."
            )
        from ._memory_lakebase import LakebaseMemoryStore  # noqa: PLC0415

        return _build_lakebase_vector_store(
            ws, cfg, host, LakebaseMemoryStore, "apx_memories"
        )

    if cfg.type == "managed":
        if ws is None:
            return None
        if not cfg.store_name:
            raise ValueError(
                "memory= type='managed' requires store_name "
                "(a workspace memory store display name, e.g. 'agent-memory')."
            )
        from ._memory_managed import ManagedMemoryStore  # noqa: PLC0415
        from ._memory_tools import current_principal  # noqa: PLC0415

        # Scope for the id-only get/update/delete comes from the trusted
        # per-request principal (published by the forget tool), falling back to
        # the local CLI identity. add/recall/list take principal_id from their
        # own (dep-injected) args, so they don't use this resolver.
        default_principal = _resolve_default_principal(ws)
        return ManagedMemoryStore(
            ws=ws,
            store_name=cfg.store_name,
            scope_resolver=lambda: current_principal() or default_principal,
        )

    raise ValueError(
        f"memory= has unknown type {cfg.type!r}. "
        "Known: inmemory, lakebase, managed."
    )


def _build_example_store(cfg: Any, ws: Any | None) -> Any | None:
    """Build an ExampleStore from ExampleBackendConfig.

    Example stores isolate by ``agent_id`` (not ``principal_id``) — examples
    are coworker-scoped, not per-user.  Uses ``InMemoryExampleStore`` or
    ``LakebaseExampleStore`` — distinct classes from the MemoryStore
    hierarchy (different schema, different tool names).
    """
    if cfg.type == "inmemory":
        from ._example import InMemoryExampleStore  # noqa: PLC0415

        return InMemoryExampleStore()

    if cfg.type == "lakebase":
        if ws is None:
            return None
        from ._wiring import _resolve_env_var  # noqa: PLC0415

        host = _resolve_env_var(cfg.host) if cfg.host else None
        if not host or not cfg.database:
            raise ValueError(
                "example= type='lakebase' requires host (the "
                "Lakebase endpoint) and database."
            )
        if not cfg.embedding_model or cfg.embedding_dim is None:
            raise ValueError(
                "example= type='lakebase' requires embedding_model and embedding_dim."
            )
        from ._example_lakebase import LakebaseExampleStore  # noqa: PLC0415

        return _build_lakebase_vector_store(
            ws, cfg, host, LakebaseExampleStore, "apx_examples"
        )

    raise ValueError(
        f"example= has unknown type {cfg.type!r}. "
        "Known: inmemory, lakebase."
    )


# ---------------------------------------------------------------------------
# Attach helpers
# ---------------------------------------------------------------------------


def _resolve_default_principal(ws: Any | None) -> str | None:
    """Local-dev fallback principal, from the Databricks CLI profile identity.

    A deployed Databricks App gets the per-request OBO principal from the
    ``X-Forwarded-User`` header, so this returns ``None`` there (the per-request
    principal wins). Local ``apx-agent run`` has no OBO header — without a principal
    the memory tools no-op ("No principal_id available"). Resolve the CLI
    profile's current user (``ws.current_user.me()``) as the default so memory
    works in the dev loop. Best-effort; never raises.
    """
    from ._obo import _in_databricks_app  # noqa: PLC0415 (avoid import cycle)

    if ws is None or _in_databricks_app():
        return None
    try:
        return ws.current_user.me().user_name
    except Exception:
        return None


def attach_declared_memory(
    agent: Any,
    config: "AgentConfig",
    ws: Any | None,
) -> None:
    """Build config-declared memory/example tools and register them on the agent.

    Called from ``finalize_agent`` BEFORE ``agent.collect_tools()`` so the
    minted tools appear in both the A2A card and the compiled LangGraph.

    Idempotent via ``_apx_memory_attached`` sentinel.  Code-wired tools win
    on name collision so explicit Python tools retain precedence.
    """
    if getattr(agent, "_apx_memory_attached", False):
        return
    # Nothing declared → nothing to attach (and nothing to warn about), like attach_declared_vector_search.
    if config.memory is None and getattr(agent, "memory_config", None) is None and config.example is None:
        return

    register = getattr(agent, "_register_tool", None)
    if register is None:
        logger.warning(
            "memory=/example= declared on a %s root that has no "
            "_register_tool — skipping (attach on a leaf LlmAgent).",
            type(agent).__name__,
        )
        setattr(agent, "_apx_memory_attached", True)
        return

    existing = {getattr(fn, "__name__", None) for fn in getattr(agent, "_tool_fns", [])}

    # Collect the stores we build so the app lifespan can dispose their Lakebase
    # engines on shutdown (#376). Reset per fresh attach (idempotency).
    declared_stores: list[Any] = []
    agent._declared_stores = declared_stores

    from ._memory_tools import make_memory_tools  # noqa: PLC0415
    from ._example_tools import make_example_tools  # noqa: PLC0415

    # --- memory ---
    # Explicit memory= block wins; else use the agent-carried
    # config (e.g. CoworkerAgent.memory_config). The framework supplies ``ws``.
    mcfg = config.memory if config.memory is not None else getattr(agent, "memory_config", None)
    if mcfg is not None:
        store = None
        try:
            store = _build_memory_store(mcfg, ws)
        except (ValueError, ImportError) as exc:
            logger.warning(
                "memory= build failed — skipping memory tools: %s",
                exc,
            )
        # Managed memory has no runtime auto-create, so probe that the workspace store
        # actually exists/is reachable at boot. A missing or ungranted store
        # drops to degraded (loud /readyz) instead of silently no-op'ing every
        # recall/remember at request time.
        if store is not None and mcfg.type == "managed" and not store.store_exists():
            store = None
        if store is None:
            # A declared memory that produced no store marks the agent degraded
            # so /readyz reports it honestly — for ANY backend type. Previously
            # this only fired for lakebase, so a different type that failed
            # to build would leave /readyz reporting memory="ok" with no store.
            if mcfg.type == "managed":
                logger.warning(
                    "memory= managed store %r not active (missing "
                    "workspace creds or not provisioned). Provision it with "
                    "`apx-agent memory provision --store %s`. Memory tools will be absent.",
                    mcfg.store_name, mcfg.store_name,
                )
                msg = (
                    f"managed memory store {mcfg.store_name!r} not reachable — "
                    f"run `apx-agent memory provision --store {mcfg.store_name}`"
                )
            elif mcfg.type == "lakebase" and ws is None:
                logger.warning(
                    "memory= type=%r requires ws; ws=None at this point "
                    "(deploy with valid Databricks credentials). Memory tools will be absent.",
                    mcfg.type,
                )
                msg = f"{mcfg.type} memory needs a workspace/warehouse — not active"
            else:
                msg = f"{mcfg.type} memory build failed — check logs for details"
            setattr(agent, "_apx_memory_degraded", msg)
        if store is not None:
            declared_stores.append(store)  # dispose its engine on shutdown (#376)
            default_principal = _resolve_default_principal(ws)
            # Expose store + scoping info for the dev UI /_apx/memories endpoint.
            setattr(agent, "_apx_memory_store", store)
            setattr(agent, "_apx_memory_principal", default_principal)
            setattr(agent, "_apx_memory_namespace", mcfg.namespace_default)
            # Read at compile time to inject per-turn recall (#1087).
            setattr(agent, "_apx_memory_config", mcfg)
            # Config path uses the dep-principal mechanism (proved in Phase 0 Task 0.2).
            # _use_dep_principal=True emits tools with a `principal: Dependencies.Principal`
            # dep param (added in Task 1.3, which runs before this task).
            tools = make_memory_tools(
                store=store,
                _use_dep_principal=True,
                default_principal_id=default_principal,
                namespace_default=mcfg.namespace_default,
                tool_prefix=mcfg.tool_prefix,
                include=mcfg.include,  # type: ignore[arg-type]
            )
            for fn in tools:
                nm = getattr(fn, "__name__", None)
                if nm in existing:
                    logger.warning(
                        "memory= declares %r but the agent already wires "
                        "a tool with that name — keeping the code-wired tool, ignoring "
                        "the declared one. Use tool_prefix to mount both.",
                        nm,
                    )
                    continue
                register(fn)
                if nm:
                    existing.add(nm)

    # --- example ---
    if config.example is not None:
        ecfg = config.example
        estore = None
        try:
            estore = _build_example_store(ecfg, ws)
        except (ValueError, ImportError) as exc:
            logger.warning(
                "example= build failed — skipping example tools: %s",
                exc,
            )
        if estore is not None:
            declared_stores.append(estore)  # dispose its engine on shutdown (#376)
            agent_id = ecfg.agent_id or config.name
            example_tools = make_example_tools(
                store=estore,
                agent_id_resolver=lambda aid=agent_id: aid,
                tool_prefix=ecfg.tool_prefix,
                include=ecfg.include,  # type: ignore[arg-type]
            )
            for fn in example_tools:
                nm = getattr(fn, "__name__", None)
                if nm in existing:
                    logger.warning(
                        "example= declares %r but name collision — "
                        "keeping code-wired tool.",
                        nm,
                    )
                    continue
                register(fn)
                if nm:
                    existing.add(nm)

    setattr(agent, "_apx_memory_attached", True)


def purge_declared_memory(agent: Any) -> int | None:
    """Run the declared-retention delete pass on the agent's memory store (#1090).

    Called once at app start (the ``create_app`` and durable-server lifespans), not at
    ``finalize_agent`` — doctor and compile also finalize the agent and must
    never delete rows. Returns rows deleted, or ``None`` when no retention is
    declared or no store was built. A failed pass is logged and boot continues.
    """
    cfg = getattr(agent, "_apx_memory_config", None)
    store = getattr(agent, "_apx_memory_store", None)
    if cfg is None or cfg.retention is None or store is None:
        return None
    try:
        deleted = store.purge_expired(cfg.retention)
    except Exception as exc:
        logger.warning("memory retention delete pass failed — expired rows kept until next start: %s", exc)
        return None
    logger.info("memory retention: deleted %d expired rows from %s", deleted, store.table_name)
    return deleted


def _build_conversation_store(cfg: Any, ws: Any | None) -> Any | None:
    """Build a ConversationStore from SessionBackendConfig. Returns None on failure.

    :param cfg: A ``SessionBackendConfig`` object with ``type``, ``table_name``,
        ``database``, ``host``, ``warehouse_id``, and ``auto_create`` fields.
    :param ws: ``WorkspaceClient`` required for the Lakebase backend.
        ``None`` causes it to return ``None`` with a warning.
    :returns: A :class:`ConversationStore` instance, or ``None`` when the
        backend is unavailable.
    :raises ValueError: If required config fields are missing or the type is unknown.
    """
    if cfg.type == "inmemory":
        from ._conversation import InMemoryConversationStore  # noqa: PLC0415

        return InMemoryConversationStore()

    if cfg.type == "lakebase":
        _warn_lakebase_deprecated("session")
        if ws is None:
            logger.warning(
                "session= type='lakebase' requires ws; "
                "skipping conversation store (deploy with valid Databricks credentials)."
            )
            return None
        if not cfg.host or not cfg.database:
            raise ValueError(
                "session= type='lakebase' requires host (the "
                "Lakebase project endpoint or instance DNS) and database."
            )
        from ._lakebase_engine import build_lakebase_engine  # noqa: PLC0415
        from ._conversation_lakebase import LakebaseConversationStore  # noqa: PLC0415
        from ._wiring import _resolve_env_var  # noqa: PLC0415

        host = _resolve_env_var(cfg.host)
        if not host:
            # cfg.host names an env var that isn't set — infra not configured,
            # not a config mistake. Fail open (mirrors _build_memory_store).
            return None
        engine = build_lakebase_engine(ws=ws, database=cfg.database, host=host)
        base = cfg.table_name or "apx"
        return LakebaseConversationStore(
            engine=engine,
            conversations_table=f"{base}_conversations",
            items_table=f"{base}_conversation_items",
            auto_create=cfg.auto_create,
        )

    raise ValueError(
        f"session= has unknown type {cfg.type!r}. "
        "Known: inmemory, lakebase."
    )


def resolve_conversation_store(
    config: "AgentConfig | None",
    ws: Any | None,
    override: Any | None = None,
    agent: Any | None = None,
) -> Any | None:
    """Return a ConversationStore for this agent, or None.

    Precedence: explicit ``override`` arg > config ``session`` block >
    agent-carried ``session_config`` (e.g. CoworkerAgent) > None.

    :param config: The agent config; its ``session`` block drives backend selection.
    :param ws: ``WorkspaceClient`` for the Lakebase backend. ``None`` downgrades
        those backends to ``None`` with a warning.
    :param override: An explicit :class:`ConversationStore` to use as-is.
        Bypasses all config resolution when not ``None``.
    :param agent: Optional agent; its ``session_config`` is consulted when
        ``config.session`` is absent.
    :returns: A :class:`ConversationStore` instance, or ``None`` when no
        session backend is configured or available.
    """
    if override is not None:
        return override
    config_session = config.session if config is not None else None
    scfg = config_session if config_session is not None else getattr(agent, "session_config", None)
    if scfg is None:
        return None
    try:
        return _build_conversation_store(scfg, ws)
    except (ValueError, ImportError) as exc:
        logger.warning(
            "session= build failed — no conversation store: %s", exc
        )
        return None


def resolve_checkpointer(
    config: "AgentConfig | None",
    ws: Any | None,
    agent: Any | None = None,
    store_override: Any | None = None,
) -> Any | None:
    """Return a durable LangGraph checkpointer for this agent, or ``None``.

    Only a **Lakebase** session backend yields a durable checkpointer (a
    ``PostgresSaver``); for every other backend (inmemory / none) return
    ``None`` so the served agent keeps its in-process ``InMemorySaver`` default.

    A durable checkpointer is what lets a mid-turn approval — checkpoint state,
    not a completed turn the ConversationStore persists — survive a restart. See
    #329 Slice C. Built from the same Lakebase coords as the conversation store.

    :param store_override: The explicit ``conversation_store`` passed to
        ``create_app`` (mirrors ``resolve_conversation_store``'s ``override``).
        When set, the caller owns session state, so return ``None`` rather than
        spinning up an unrequested ``PostgresSaver`` from ``config.session``.

    Degrades to ``None`` (in-process memory) on any failure — a missing
    ``lakebase`` extra or an unreachable Lakebase must not crash startup.
    """
    target = _lakebase_checkpointer_target(config, ws, agent, store_override)
    if target is None:
        return None
    host, database = target
    try:
        from ._checkpoint_lakebase import build_lakebase_checkpointer  # noqa: PLC0415

        return build_lakebase_checkpointer(ws=ws, database=database, host=host)
    except Exception as exc:
        # Broad by design: build eagerly opens a pool and runs .setup(), so this
        # can fail with connection/credential errors, not just import/config ones.
        logger.warning(
            "session= durable checkpointer unavailable — served "
            "agent falls back to in-process memory (approvals won't survive a "
            "restart): %s", exc,
        )
        return None


class _CheckpointerTarget(NamedTuple):
    host: str
    database: str


def _lakebase_checkpointer_target(
    config: "AgentConfig | None",
    ws: Any | None,
    agent: Any | None,
    store_override: Any | None,
) -> "_CheckpointerTarget | None":
    """``(host, database)`` when a durable Lakebase checkpointer SHOULD be built
    for this config/agent, else ``None`` (the in-process default is correct).

    Shared by :func:`resolve_checkpointer` (to build) and the create_app wiring
    (to tell "no durable checkpointer wanted" apart from "wanted one but it
    failed to build" → ``/readyz`` degraded, #490). Returning ``None`` here is
    always a legitimate stateless outcome; a build failure happens *after* this.
    """
    if store_override is not None:
        return None
    config_session = config.session if config is not None else None
    scfg = config_session if config_session is not None else getattr(agent, "session_config", None)
    if scfg is None or scfg.type != "lakebase":
        return None
    # A checkpointer is only compilable for an LlmAgent (compile rejects it for
    # composite topologies). Building one for a Sequential/Loop/Router/Handoff
    # agent would reach the NotImplementedError in _compile and crash every
    # served turn — degrade to stateless instead, matching the InMemory
    # auto-inject guard in chat_agent_for.
    from ._agents import LlmAgent  # noqa: PLC0415

    if agent is not None and not isinstance(agent, LlmAgent):
        logger.warning(
            "session= type='lakebase' is only supported for an "
            "LlmAgent; %s runs stateless (no durable checkpointer).",
            type(agent).__name__,
        )
        return None
    from ._wiring import _resolve_env_var  # noqa: PLC0415

    host = _resolve_env_var(scfg.host) if scfg.host else None
    if ws is None or not host or not scfg.database:
        return None
    _warn_lakebase_deprecated("checkpointer")
    return _CheckpointerTarget(host=host, database=scfg.database)


class DeclaredReplicaBounds(NamedTuple):
    """Declared Apps replica bounds — one opaque min/max pair."""

    min: int
    max: int


def declared_replica_bounds(config: "AgentConfig | None") -> DeclaredReplicaBounds | None:
    """Declared Apps replica bounds, or ``None`` when undeclared."""
    deploy = getattr(config, "deploy", None) if config is not None else None
    if deploy is None:
        return None
    if deploy.instances is not None:
        return DeclaredReplicaBounds(min=deploy.instances, max=deploy.instances)
    if deploy.autoscale is not None:
        return DeclaredReplicaBounds(min=deploy.autoscale.min, max=deploy.autoscale.max)
    return None


def declared_max_replicas(config: "AgentConfig | None") -> int:
    """Max replicas the config declares: ``instances``, else ``autoscale.max``, else 1."""
    bounds = declared_replica_bounds(config)
    return bounds.max if bounds is not None else 1


def session_is_in_memory(
    config: "AgentConfig | None",
    ws: Any | None,
    agent: Any | None = None,
    *,
    trust_declared_lakebase: bool = True,
) -> bool:
    """True when per-turn continuity is process-local (won't span replicas).

    In-memory when the conversation store resolves to ``InMemoryConversationStore``
    (or ``None`` while a session is declared) OR the checkpointer resolves to ``None``
    (LangGraph's in-process ``InMemorySaver``, not a durable ``PostgresSaver``).

    ``trust_declared_lakebase`` is for compile-time (``ws`` is always ``None`` there):
    a declared ``session.type=='lakebase'`` is durable-intent so scaled+lakebase still
    emits. Runtime must pass ``False`` and use the resolved backends — a declared
    lakebase that failed to build a checkpointer is still process-local."""
    from ._conversation import InMemoryConversationStore  # noqa: PLC0415

    config_session = config.session if config is not None else None
    scfg = config_session if config_session is not None else getattr(agent, "session_config", None)
    if trust_declared_lakebase and scfg is not None and scfg.type == "lakebase":
        return False

    store = resolve_conversation_store(config, ws, agent=agent)
    session_declared = scfg is not None
    store_in_memory = isinstance(store, InMemoryConversationStore) or (
        store is None and session_declared
    )
    checkpointer_in_memory = resolve_checkpointer(config, ws, agent=agent) is None
    return store_in_memory or checkpointer_in_memory


def scaled_in_memory(
    config: "AgentConfig | None", ws: Any | None, agent: Any | None = None
) -> bool:
    """The guarded footgun: declared >1 replica AND process-local session state."""
    return declared_max_replicas(config) > 1 and session_is_in_memory(config, ws, agent)


def scaled_in_memory_error(replicas: int) -> str:
    """Fix-naming guardrail message for both catch points (compile + runtime boot)."""
    return (
        f"This app declares {replicas} replicas "
        "([tool.apx.deploy]) but its session state is in-memory (per-process). "
        "Databricks Apps affinity is best-effort, so a turn landing on another replica "
        "silently loses history and any mid-turn approval. Make session state durable by "
        "declaring session= type='lakebase', "
        "or remove the [tool.apx.deploy] scaling block."
    )


def _best_effort_attr_cleanup(
    owner: Any | None, attr: str, method: str, message: str
) -> None:
    """Best-effort close/dispose of a pool-owning attribute; shutdown never raises."""
    obj = getattr(owner, attr, None)
    if obj is not None and hasattr(obj, method):
        try:
            getattr(obj, method)()
        except Exception:
            logger.debug(message, exc_info=True)


def close_checkpointer(checkpointer: Any | None) -> None:
    """Close a durable checkpointer's connection pool on shutdown (#346).

    Only the Lakebase ``PostgresSaver`` owns a pool — its ``.conn``, the
    ``ConnectionPool`` ``build_lakebase_checkpointer`` opened with ``open=True``.
    The in-process default (``None``) owns nothing. A no-op for one-app-per-process
    production (the pool dies with the process), but any path that rebuilds the app
    in one process — tests, multi-app hosting, reloaders — leaks a live pool + its
    connections + its background worker thread each time without this.

    Idempotent and best-effort: shutdown must never raise.
    """
    _best_effort_attr_cleanup(
        checkpointer, "conn", "close", "Checkpointer pool close failed on shutdown"
    )


def dispose_store_engine(store: Any | None) -> None:
    """Dispose a store's SQLAlchemy engine (its connection pool) on shutdown (#376).

    The Lakebase conversation/memory/example stores each build their own
    ``build_lakebase_engine`` pool (with a do_connect OAuth-token listener). #346
    closed the checkpointer pool but left these sibling engines open, so any path
    that rebuilds the app in one process leaks a live pool per cycle. Non-Lakebase
    stores (in-memory) have no ``.engine`` and are a no-op.

    Idempotent and best-effort: shutdown must never raise.
    """
    _best_effort_attr_cleanup(
        store, "engine", "dispose", "Store engine dispose failed on shutdown"
    )


__all__ = [
    "attach_declared_memory",
    "close_checkpointer",
    "declared_max_replicas",
    "declared_replica_bounds",
    "scaled_in_memory",
    "scaled_in_memory_error",
    "session_is_in_memory",
    "dispose_store_engine",
    "purge_declared_memory",
    "resolve_checkpointer",
    "resolve_conversation_store",
]
