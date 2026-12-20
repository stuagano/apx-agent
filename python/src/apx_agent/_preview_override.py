"""Shared preview override lookup used by the Genie space and catalog table factories."""

from __future__ import annotations

import json
import os


def _lookup_override(env_name: str, value: str) -> str:
    """Rebind ``value`` through the preview rebind map injected in ``env_name``.

    The map is JSON ``{<main id>: <preview copy id>}``. The factories that
    call this run at import time inside the preview app, so this never
    raises: an unset or empty variable, malformed JSON, a non-object map, a
    missing key, and a non-string or empty mapped value all leave ``value``
    unchanged; a valid override rebinds main's id to its preview copy.
    """
    raw = os.environ.get(env_name)
    if not raw:
        return value
    try:
        mapping = json.loads(raw)
    except ValueError:
        return value
    if not isinstance(mapping, dict):
        return value
    override = mapping.get(value)
    return override if isinstance(override, str) and override else value
