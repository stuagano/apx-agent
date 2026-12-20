"""Shared Lakebase row tags/metadata/embedding parser used by the example and memory row converters."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass
class _RowColumns:
    """The three Lakebase columns every row converter parses the same way."""

    tags: tuple[str, ...]
    metadata: dict[str, Any]
    embedding: tuple[float, ...] | None


def _parse_row_columns(row: Mapping[str, Any]) -> _RowColumns:
    """Parse the ``tags``, ``metadata`` and ``embedding`` columns of a SQL row.

    Handles all the DB-type → Python-type quirks: pgvector strings, JSONB
    coming back as a string from psycopg, TEXT[] arrays.
    """
    tags_raw = row.get("tags")
    if tags_raw is None:
        tags: tuple[str, ...] = ()
    elif isinstance(tags_raw, (list, tuple)):
        tags = tuple(str(t) for t in tags_raw)
    else:
        # Unusual driver shape — best-effort
        tags = (str(tags_raw),) if tags_raw else ()

    metadata_raw = row.get("metadata")
    if metadata_raw is None:
        metadata: dict[str, Any] = {}
    elif isinstance(metadata_raw, str):
        try:
            metadata = json.loads(metadata_raw)
        except json.JSONDecodeError:
            metadata = {}
    elif isinstance(metadata_raw, dict):
        metadata = dict(metadata_raw)
    else:
        metadata = {}

    embedding_raw = row.get("embedding")
    embedding: tuple[float, ...] | None
    if embedding_raw is None:
        embedding = None
    elif isinstance(embedding_raw, str):
        # pgvector returns '[v1,v2,...]'
        stripped = embedding_raw.strip().strip("[]")
        if not stripped:
            embedding = ()
        else:
            embedding = tuple(float(v) for v in stripped.split(","))
    elif isinstance(embedding_raw, (list, tuple)):
        embedding = tuple(float(v) for v in embedding_raw)
    else:
        embedding = None

    return _RowColumns(tags=tags, metadata=metadata, embedding=embedding)
