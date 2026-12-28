"""LakebaseMemoryStore — Postgres-backed durable memory over Databricks Lakebase.

Lakebase is Databricks' managed Postgres, offering:

  * Low per-operation latency (Postgres point lookups).
  * pgvector semantic recall in SQL (no client-side ranking).
  * Good fit for high-frequency interactive recall.

Mirrors the design of :mod:`apx_agent._session_lakebase` — same SQLAlchemy
``Engine``-in-constructor pattern, same lazy DDL via ``_ensure_schema``, same
raw ``text()`` SQL. The store stays narrow: SQL only. Token rotation,
connection pooling, and OAuth wiring are the caller's responsibility.

Schema (created on first use when ``auto_create=True``)::

    CREATE EXTENSION IF NOT EXISTS vector;
    CREATE TABLE IF NOT EXISTS {table} (
        id           TEXT PRIMARY KEY,
        principal_id TEXT NOT NULL,
        namespace    TEXT NOT NULL DEFAULT 'default',
        content      TEXT NOT NULL,
        tags         TEXT[] NOT NULL DEFAULT '{}',
        importance   REAL NOT NULL DEFAULT 0.5,
        embedding    vector({dim}),
        metadata     JSONB NOT NULL DEFAULT '{}',
        created_at   DOUBLE PRECISION,
        updated_at   DOUBLE PRECISION
    );
    CREATE INDEX IF NOT EXISTS {table}_principal_idx ON {table} (principal_id);
    CREATE INDEX IF NOT EXISTS {table}_embedding_idx ON {table}
        USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

Requires the ``lakebase`` extra::

    pip install 'apx-agent[lakebase]'
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypeVar

from ._lakebase_engine import _import_sqlalchemy_or_raise
from ._lakebase_row import _parse_row_columns
from ._memory import (
    EmbeddingFn,
    Memory,
    MemoryFilter,
    RecallOptions,
    RecallResult,
    apply_patch,
    iso_now,
    materialize_memory,
)
from ._memory import iso_to_epoch as _iso_to_epoch
from ._memory import validate_table_name as _validate_table_name

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from ._models import MemoryRetention


_SQLALCHEMY_MISSING = (
    "LakebaseMemoryStore requires SQLAlchemy. "
    "Install with: pip install 'apx-agent[lakebase]'"
)


def _require_sqlalchemy() -> Any:
    return _import_sqlalchemy_or_raise(_SQLALCHEMY_MISSING)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _epoch_to_iso(seconds: float | None) -> str:
    """Convert UNIX epoch seconds to ISO-8601. Returns now-ISO on garbage."""
    if seconds is None or seconds <= 0:
        return iso_now()
    dt = datetime.fromtimestamp(float(seconds), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _vector_literal(embedding: Sequence[float] | None) -> str | None:
    """Serialize an embedding as a pgvector textual literal: ``'[v1,v2,...]'``.

    Returns ``None`` when the embedding itself is ``None``. The caller binds
    this through a parameter and casts to ``::vector`` in SQL.
    """
    if embedding is None:
        return None
    return "[" + ",".join(repr(float(v)) for v in embedding) + "]"


def _init_pgvector_store(
    store: Any,
    *,
    engine: "Engine",
    embedding_fn: EmbeddingFn,
    embedding_dim: int,
    table_name: str,
    auto_create: bool,
    ensure_extension: bool,
) -> None:
    """Shared constructor body for LakebaseMemoryStore / LakebaseExampleStore.

    Validates the embedding args, the ``table_name`` (safe-identifier
    allowlist — the name is interpolated into DDL, so an unchecked one risks
    SQL injection) and the SQLAlchemy import, then sets the common instance
    fields. Validation errors name ``type(store).__name__`` so each store
    keeps its own wording.
    """
    cls_name = type(store).__name__
    if embedding_fn is None:
        raise ValueError(f"{cls_name} requires an `embedding_fn`.")
    if embedding_dim is None or int(embedding_dim) <= 0:
        raise ValueError(f"{cls_name} requires a positive `embedding_dim`.")
    _validate_table_name(table_name)
    _require_sqlalchemy()
    store.engine = engine
    store._embedding_fn = embedding_fn
    store.embedding_dim = int(embedding_dim)
    store.table_name = table_name
    store._auto_create = auto_create
    store._ensure_extension = ensure_extension
    store._created = False


def _run_schema_ddl(store: Any, table_statements: list[str]) -> None:
    """Run a store's lazy pgvector DDL once per instance.

    Shared by :class:`LakebaseMemoryStore` and :class:`LakebaseExampleStore`:
    skips when ``store._created`` is set or ``auto_create`` is off, prepends
    the optional ``CREATE EXTENSION IF NOT EXISTS vector``, executes the
    statements in one transaction, and latches ``store._created`` only after
    the DDL succeeds — a transient or permission failure is logged as a
    warning and retried on the next operation instead of permanently
    no-opping schema creation.
    """
    if store._created or not store._auto_create:
        return
    statements: list[str] = []
    if store._ensure_extension:
        statements.append("CREATE EXTENSION IF NOT EXISTS vector")
    statements.extend(table_statements)
    sa = _require_sqlalchemy()
    try:
        with store.engine.begin() as conn:
            for stmt in statements:
                conn.execute(sa.text(stmt))
        store._created = True
    except Exception as e:
        # Log under the store's own module logger so the record's name and
        # text stay exactly as they were when each store had its own copy.
        logging.getLogger(type(store).__module__).warning(
            "%s: DDL on %s failed: %s — "
            "subsequent reads/writes may fail until the table exists.",
            type(store).__name__, store.table_name, e,
        )


_M = TypeVar("_M")
_R = TypeVar("_R")


def _tags_overlap_clause(
    tags: Sequence[str] | None,
) -> tuple[str, dict[str, Any]] | None:
    """The shared pgvector tags-overlap filter, or ``None`` when no tags."""
    if not tags:
        return None
    return ("tags && CAST(:tags AS TEXT[])", {"tags": list(tags)})


def _add_batch_rows(
    store: Any,
    items: Sequence[Mapping[str, Any]],
    *,
    text_field: str,
    materialize: Callable[..., _M],
) -> list[_M]:
    """Shared ``add_batch`` pipeline of the Lakebase pgvector stores.

    Returns ``[]`` for an empty batch without touching the database, then
    ensures the schema, embeds every item's ``text_field`` in one
    ``_embedding_fn`` call, materializes each item with its embedding,
    inserts via the store's ``_insert_rows``, and returns the materialized
    rows. ``materialize`` is the store-specific row builder
    (``materialize_example`` / ``materialize_memory``).
    """
    if len(items) == 0:
        return []
    store._ensure_schema()
    embeddings = store._embedding_fn([str(i[text_field]) for i in items])
    out = [materialize(raw, embedding=emb) for raw, emb in zip(items, embeddings)]
    store._insert_rows(out)
    return out


def _query_list_rows(
    store: Any,
    *,
    owner_clause: str,
    owner_params: dict[str, Any],
    clauses: Sequence[tuple[str, dict[str, Any]] | None],
    columns_sql: str,
    row_mapper: Callable[[Mapping[str, Any]], _M],
) -> list[_M]:
    """Shared filtered-``list`` scaffolding of the Lakebase pgvector stores.

    Assembles ``WHERE`` from the owner clause plus the given optional clauses
    in order (``None`` entries — the tags-overlap filter when no tags were
    given — are skipped), appends ``ORDER BY updated_at DESC LIMIT :limit``,
    and lets infrastructure errors propagate: a swallowed error would read as
    "no rows" to recall and prompt assembly, so ``[]`` is reserved for a
    genuinely empty result set. (H21, #380)
    """
    store._ensure_schema()
    sa = _require_sqlalchemy()
    where_clauses = [owner_clause]
    params: dict[str, Any] = dict(owner_params)
    for entry in clauses:
        if entry is None:
            continue
        where_clauses.append(entry[0])
        params.update(entry[1])
    sql = sa.text(
        f"SELECT {columns_sql} "
        f"FROM {store.table_name} "
        f"WHERE {' AND '.join(where_clauses)} "
        f"ORDER BY updated_at DESC "
        f"LIMIT :limit"
    )
    with store.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().all()
    return [row_mapper(dict(r)) for r in rows]


def _query_similar_rows(
    store: Any,
    *,
    query_emb: Sequence[float] | None,
    owner_clause: str,
    owner_params: dict[str, Any],
    clauses: Sequence[tuple[str, dict[str, Any]] | None],
    columns_sql: str,
    score_alias: str,
    row_mapper: Callable[[Mapping[str, Any]], _M],
    result_builder: Callable[[_M, float], _R],
) -> list[_R]:
    """Shared pgvector similarity query of the Lakebase pgvector stores.

    Ensures the schema, assembles ``WHERE`` from the owner clause plus the
    given optional clauses in order (``None`` entries — the tags-overlap
    filter when no tags were given — are skipped) plus
    ``embedding IS NOT NULL``, then runs ``SELECT <columns>, 1 - (embedding
    <=> CAST(:query_vec AS vector)) AS <score_alias> ... ORDER BY embedding
    <=> CAST(:query_vec AS vector) ASC LIMIT :k``. Pops the score column
    from each row, maps the rest with ``row_mapper`` and wraps it via
    ``result_builder(mapped, score)``. Lets infrastructure errors propagate:
    a swallowed error would read as "no rows" to recall and prompt assembly,
    so ``[]`` is reserved for a genuinely empty result set. (H21, #380)
    """
    store._ensure_schema()
    sa = _require_sqlalchemy()
    where_clauses = [owner_clause]
    params: dict[str, Any] = dict(owner_params)
    params["query_vec"] = _vector_literal(query_emb)
    for entry in clauses:
        if entry is None:
            continue
        where_clauses.append(entry[0])
        params.update(entry[1])
    # Skip rows without embeddings — they cannot be ranked.
    where_clauses.append("embedding IS NOT NULL")
    sql = sa.text(
        f"SELECT {columns_sql}, "
        f" 1 - (embedding <=> CAST(:query_vec AS vector)) AS {score_alias} "
        f"FROM {store.table_name} "
        f"WHERE {' AND '.join(where_clauses)} "
        f"ORDER BY embedding <=> CAST(:query_vec AS vector) ASC "
        f"LIMIT :k"
    )
    with store.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().all()
    results: list[_R] = []
    for r in rows:
        d = dict(r)
        score = float(d.pop(score_alias, 0.0) or 0.0)
        results.append(result_builder(row_mapper(d), score))
    return results


def _row_to_memory(row: Mapping[str, Any]) -> Memory:
    """Convert a SQL row to a :class:`Memory`.

    Column quirks (pgvector strings, JSONB coming back as a string from
    psycopg, TEXT[] arrays) are parsed once by ``_parse_row_columns``; epoch
    timestamps are converted here.
    """
    parsed = _parse_row_columns(row)
    return Memory(
        id=str(row["id"]),
        principal_id=str(row["principal_id"]),
        namespace=str(row.get("namespace") or "default"),
        content=str(row.get("content") or ""),
        tags=parsed.tags,
        importance=float(row.get("importance") or 0.0),
        embedding=parsed.embedding,
        metadata=parsed.metadata,
        created_at=_epoch_to_iso(row.get("created_at")),
        updated_at=_epoch_to_iso(row.get("updated_at")),
    )


# ---------------------------------------------------------------------------
# LakebaseMemoryStore
# ---------------------------------------------------------------------------


class LakebaseMemoryStore:
    """:class:`MemoryStore` backed by a Lakebase (or any Postgres) instance.

    Uses pgvector for semantic recall — ``embedding <=> :q::vector`` returns
    cosine distance, and ``score = 1 - distance`` gives a 0..1 similarity.

    Args:
        engine: SQLAlchemy ``Engine`` connected to the Lakebase instance. The
            caller is responsible for token rotation — typically a
            ``do_connect`` event listener that mints fresh OAuth tokens.
        embedding_fn: Required batched embedding function. Called on
            :meth:`add` (per content), :meth:`add_batch` (in one call), and
            :meth:`recall` (per query). Constructor raises ``ValueError`` if
            omitted.
        embedding_dim: Required dimensionality of ``embedding_fn``'s output.
            Wired into the ``vector(N)`` column type. Must match the function.
        table_name: Table name for rows. Defaults to ``"apx_memories"``.
            Validated against an allowlist of safe identifier characters
            (alnum, underscore, dot), so it can include a schema prefix.
        auto_create: When ``True`` (default), runs the DDL block on first use.
        ensure_extension: When ``True`` (default), the DDL block also runs
            ``CREATE EXTENSION IF NOT EXISTS vector``. Set ``False`` when the
            caller's role lacks the privilege.

    Example::

        from sqlalchemy import create_engine, event
        from databricks.sdk import WorkspaceClient
        from apx_agent import LakebaseMemoryStore

        ws = WorkspaceClient()
        engine = create_engine("postgresql+psycopg://user@host/agentdb")

        @event.listens_for(engine, "do_connect")
        def add_oauth_token(_dialect, _record, _args, kwargs):
            cred = ws.database.generate_database_credential(
                instance_names=["my-lakebase-instance"], request_id="apx-memory",
            )
            kwargs["password"] = cred.token

        store = LakebaseMemoryStore(
            engine=engine, embedding_fn=my_embedder, embedding_dim=1024,
        )
    """

    engine: "Engine"
    _embedding_fn: EmbeddingFn
    embedding_dim: int
    table_name: str
    _auto_create: bool
    _ensure_extension: bool
    _created: bool

    def __init__(
        self,
        *,
        engine: "Engine",
        embedding_fn: EmbeddingFn,
        embedding_dim: int,
        table_name: str = "apx_memories",
        auto_create: bool = True,
        ensure_extension: bool = True,
    ) -> None:
        """Construct the store. Raises ``ValueError`` on missing required args."""
        _init_pgvector_store(
            self,
            engine=engine,
            embedding_fn=embedding_fn,
            embedding_dim=embedding_dim,
            table_name=table_name,
            auto_create=auto_create,
            ensure_extension=ensure_extension,
        )

    # -- DDL ----------------------------------------------------------------

    def _ensure_schema(self) -> None:
        """Run the table + index DDL once per instance (see ``_run_schema_ddl``)."""
        table = self.table_name
        _run_schema_ddl(
            self,
            [
                f"CREATE TABLE IF NOT EXISTS {table} ("
                f"  id TEXT PRIMARY KEY,"
                f"  principal_id TEXT NOT NULL,"
                f"  namespace TEXT NOT NULL DEFAULT 'default',"
                f"  content TEXT NOT NULL,"
                f"  tags TEXT[] NOT NULL DEFAULT '{{}}',"
                f"  importance REAL NOT NULL DEFAULT 0.5,"
                f"  embedding vector({self.embedding_dim}),"
                f"  metadata JSONB NOT NULL DEFAULT '{{}}',"
                f"  created_at DOUBLE PRECISION,"
                f"  updated_at DOUBLE PRECISION"
                f")",
                f"CREATE INDEX IF NOT EXISTS {table}_principal_idx "
                f"ON {table} (principal_id)",
                f"CREATE INDEX IF NOT EXISTS {table}_embedding_idx "
                f"ON {table} USING ivfflat (embedding vector_cosine_ops) "
                f"WITH (lists = 100)",
            ],
        )

    # -- MemoryStore protocol ----------------------------------------------

    def add(self, memory: Mapping[str, Any]) -> Memory:
        """Insert one memory; returns the materialized row."""
        self._ensure_schema()
        embedding = self._embedding_fn([str(memory["content"])])[0]
        materialized = materialize_memory(memory, embedding=embedding)
        self._insert_rows([materialized])
        return materialized

    def add_batch(self, memories: Sequence[Mapping[str, Any]]) -> list[Memory]:
        """Insert many memories in one round-trip."""
        return _add_batch_rows(
            self, memories, text_field="content", materialize=materialize_memory
        )

    def _insert_rows(self, rows: Sequence[Memory]) -> None:
        """Execute the per-row UPSERT SQL for a batch of materialized rows."""
        sa = _require_sqlalchemy()
        sql = sa.text(
            f"INSERT INTO {self.table_name} "
            f"(id, principal_id, namespace, content, tags, importance, "
            f" embedding, metadata, created_at, updated_at) "
            f"VALUES (:id, :principal_id, :namespace, :content, :tags, "
            f"        :importance, CAST(:embedding AS vector), "
            f"        CAST(:metadata AS jsonb), :created_at, :updated_at) "
            f"ON CONFLICT (id) DO UPDATE SET "
            f"  principal_id = EXCLUDED.principal_id, "
            f"  namespace = EXCLUDED.namespace, "
            f"  content = EXCLUDED.content, "
            f"  tags = EXCLUDED.tags, "
            f"  importance = EXCLUDED.importance, "
            f"  embedding = EXCLUDED.embedding, "
            f"  metadata = EXCLUDED.metadata, "
            f"  updated_at = EXCLUDED.updated_at"
        )
        with self.engine.begin() as conn:
            for m in rows:
                conn.execute(sql, self._row_params(m))

    def _row_params(self, m: Memory) -> dict[str, Any]:
        """Build the bind params for an insert/update of one :class:`Memory`."""
        return {
            "id": m.id,
            "principal_id": m.principal_id,
            "namespace": m.namespace,
            "content": m.content,
            # SQLAlchemy + psycopg handles list[str] -> TEXT[] directly.
            "tags": list(m.tags),
            "importance": m.importance,
            "embedding": _vector_literal(m.embedding),
            "metadata": json.dumps(dict(m.metadata), default=str),
            "created_at": _iso_to_epoch(m.created_at),
            "updated_at": _iso_to_epoch(m.updated_at),
        }

    def get(self, memory_id: str) -> Memory | None:
        """Return the memory with ``memory_id``, or ``None`` if genuinely missing.

        Infra errors propagate — a transient failure must not masquerade as
        "not found" (which callers like update/delete/forget read as a genuine
        miss). ``None`` is reserved for a real empty result. (H21: same posture
        as ``list``/``recall``.)
        """
        self._ensure_schema()
        sa = _require_sqlalchemy()
        sql = sa.text(
            f"SELECT id, principal_id, namespace, content, tags, importance, "
            f" embedding, metadata, created_at, updated_at "
            f"FROM {self.table_name} WHERE id = :id LIMIT 1"
        )
        with self.engine.connect() as conn:
            row = conn.execute(sql, {"id": memory_id}).mappings().first()
        if row is None:
            return None
        return _row_to_memory(dict(row))

    def update(self, memory_id: str, patch: Mapping[str, Any]) -> Memory | None:
        """Apply ``patch`` and return the updated row, or ``None`` if missing."""
        existing = self.get(memory_id)
        if existing is None:
            return None
        updated = apply_patch(existing, patch)
        if "content" in patch:
            new_emb = self._embedding_fn([str(patch["content"])])[0]
            updated = Memory(
                id=updated.id,
                principal_id=updated.principal_id,
                namespace=updated.namespace,
                content=updated.content,
                tags=updated.tags,
                importance=updated.importance,
                embedding=tuple(float(v) for v in new_emb),
                metadata=updated.metadata,
                created_at=updated.created_at,
                updated_at=updated.updated_at,
            )
        if not self._update_row(updated):
            # The row was deleted between the get() above and this UPDATE — a
            # conditional UPDATE affects 0 rows rather than re-inserting it, so
            # a concurrent forget() is not silently undone (#485).
            return None
        return updated

    def _update_row(self, m: Memory) -> bool:
        """UPDATE an EXISTING row by id; ``True`` when a row was updated.

        Unlike :meth:`_insert_rows` (an upsert used by ``add``), this never
        re-creates a row, so an update racing a concurrent delete touches 0 rows
        and reports ``False`` instead of resurrecting the deleted memory.
        """
        sa = _require_sqlalchemy()
        sql = sa.text(
            f"UPDATE {self.table_name} SET "
            f"  principal_id = :principal_id, namespace = :namespace, "
            f"  content = :content, tags = :tags, importance = :importance, "
            f"  embedding = CAST(:embedding AS vector), "
            f"  metadata = CAST(:metadata AS jsonb), updated_at = :updated_at "
            f"WHERE id = :id"
        )
        with self.engine.begin() as conn:
            result = conn.execute(sql, self._row_params(m))
        rowcount = getattr(result, "rowcount", -1)
        return rowcount is None or rowcount > 0

    def delete(self, memory_id: str) -> bool:
        """Delete the row; returns ``True`` on hit, ``False`` on miss.

        Infra errors propagate — ``False`` means the row wasn't there, never
        "the delete failed" (which a caller would misread as "already gone").
        """
        self._ensure_schema()
        sa = _require_sqlalchemy()
        sql = sa.text(
            f"DELETE FROM {self.table_name} WHERE id = :id"
        )
        with self.engine.begin() as conn:
            result = conn.execute(sql, {"id": memory_id})
        rowcount = getattr(result, "rowcount", -1)
        return rowcount is None or rowcount > 0

    def purge_expired(self, retention: "MemoryRetention", now: float | None = None) -> int:
        """Delete rows older than their namespace's declared retention (#1090).

        Age is ``now - updated_at`` in seconds. A listed namespace uses its own
        days; every other namespace uses ``default_days``, or is kept when that
        is unset. Returns the number of rows deleted.
        """
        self._ensure_schema()
        sa = _require_sqlalchemy()
        current = time.time() if now is None else now
        deleted = 0
        with self.engine.begin() as conn:
            for namespace, days in sorted(retention.namespaces.items()):
                result = conn.execute(
                    sa.text(f"DELETE FROM {self.table_name} WHERE namespace = :ns AND updated_at < :cutoff"),
                    {"ns": namespace, "cutoff": current - days * 86400},
                )
                deleted += max(result.rowcount, 0)
            if retention.default_days is not None:
                params: dict[str, Any] = {"cutoff": current - retention.default_days * 86400}
                where = "updated_at < :cutoff"
                if retention.namespaces:
                    names = sorted(retention.namespaces)
                    params.update({f"ns{i}": n for i, n in enumerate(names)})
                    where += " AND namespace NOT IN (" + ", ".join(f":ns{i}" for i in range(len(names))) + ")"
                result = conn.execute(sa.text(f"DELETE FROM {self.table_name} WHERE {where}"), params)
                deleted += max(result.rowcount, 0)
        return deleted

    def list(self, filter: MemoryFilter) -> list[Memory]:
        """Return rows matching ``filter``, sorted by ``updated_at`` desc."""
        clauses: list[tuple[str, dict[str, Any]] | None] = []
        if filter.namespace is not None:
            clauses.append(("namespace = :namespace", {"namespace": filter.namespace}))
        clauses.append(_tags_overlap_clause(filter.tags))
        if filter.min_importance is not None:
            clauses.append((
                "importance >= :min_importance",
                {"min_importance": float(filter.min_importance)},
            ))
        return _query_list_rows(
            self,
            owner_clause="principal_id = :principal_id",
            owner_params={
                "principal_id": filter.principal_id,
                "limit": filter.limit,
            },
            clauses=clauses,
            columns_sql=(
                "id, principal_id, namespace, content, tags, importance, "
                "embedding, metadata, created_at, updated_at"
            ),
            row_mapper=_row_to_memory,
        )

    def recall(self, opts: RecallOptions) -> list[RecallResult]:
        """pgvector recall: ``embedding <=> :q::vector`` returns cosine distance.

        ``score = 1 - distance``; results are ordered ascending by distance
        (i.e. most-similar first), then capped at ``k``.
        """
        self._ensure_schema()
        query_emb = self._embedding_fn([opts.query])[0]
        # Validate dimensionality up front (mirrors the TS store): a
        # mismatch must raise here rather than surface as a swallowed DB
        # error → []. (M30)
        if query_emb is None or len(query_emb) != self.embedding_dim:
            raise ValueError(
                f"LakebaseMemoryStore.recall: embedder returned "
                f"{0 if query_emb is None else len(query_emb)} dims, "
                f"expected {self.embedding_dim}."
            )
        clauses: list[tuple[str, dict[str, Any]] | None] = []
        if opts.namespace is not None:
            clauses.append(("namespace = :namespace", {"namespace": opts.namespace}))
        clauses.append(_tags_overlap_clause(opts.tags))
        if opts.min_importance is not None:
            clauses.append((
                "importance >= :min_importance",
                {"min_importance": float(opts.min_importance)},
            ))
        return _query_similar_rows(
            self,
            query_emb=query_emb,
            owner_clause="principal_id = :principal_id",
            owner_params={"principal_id": opts.principal_id, "k": opts.k},
            clauses=clauses,
            columns_sql=(
                "id, principal_id, namespace, content, tags, importance, "
                "embedding, metadata, created_at, updated_at"
            ),
            score_alias="score",
            row_mapper=_row_to_memory,
            result_builder=lambda memory, score: RecallResult(
                memory=memory, score=score
            ),
        )


__all__ = ["LakebaseMemoryStore"]
