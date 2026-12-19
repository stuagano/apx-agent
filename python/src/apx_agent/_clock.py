"""Shared private UTC timestamp and hex id helpers used by A2A, sub-agent tasks and the workflow engines."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex
