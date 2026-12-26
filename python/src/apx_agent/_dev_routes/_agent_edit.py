"""Shared agent.py edit pipeline behind the dev-UI mutation routes (#1747).

Five routes edit agent.py through the same sequence — find the file, read it,
run a route-specific AST transform, syntax-check with ``compile``, write it
back and upload it to the workspace. This module owns that sequence so the
syntax check and the write-and-upload that follows it cannot drift apart
between routes. It reports outcomes instead of choosing HTTP responses: each
route keeps its own missing-file response, error texts and write condition.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import Request


class _AgentEditSkip(Exception):
    """A route's transform declines the edit; carries the route's own reply.

    A route raises this from its transform to reproduce an early return (a
    success no-op or an error body the shared pipeline must not choose
    itself). The pipeline propagates it untouched and never writes.
    """

    def __init__(self, response: Any) -> None:
        super().__init__(response)
        self.response = response


@dataclass
class _AgentEditResult:
    """What the pipeline did; the route turns this into its own response."""

    path: Path | None     # None = no agent.py was found at all
    exists: bool = False  # the found path is on disk (setup routes also check this)
    updated: str | None = None  # transform output; None when the pipeline stopped early
    changed: bool = False
    wrote: bool = False   # written back and uploaded


async def _edit_agent_source(
    request: Request,
    transform: Callable[[str], str],
    *,
    require_exists: bool = False,
    write_when_unchanged: bool = False,
    compile_name: str | None = None,
) -> _AgentEditResult:
    """Find agent.py, read it, transform it, syntax-check, write and upload.

    The compile runs even for an unchanged source, and always before any
    write, so a broken edit is never persisted. ``require_exists`` stops
    before the read when the found path is not on disk (the setup routes'
    extra check); without it a missing file surfaces from ``read_text`` exactly
    as it did inline. ``write_when_unchanged`` keeps the tools routes'
    always-write behavior; the setup routes leave it False.

    Outcomes, not responses: a missing file is ``result.path is None`` (plus
    ``result.exists``), a failed compile raises to the route's own handler, a
    declined edit raises :class:`_AgentEditSkip` from ``transform``, and every
    other ``transform`` exception propagates untouched. The two workspace
    helpers are resolved through ``apx_agent._dev`` at call time so tests keep
    patching them there.
    """
    from apx_agent._dev import _find_agent_router_path, _ws_upload_agent_file

    path = _find_agent_router_path()
    if path is None:
        return _AgentEditResult(path=None)
    if require_exists and not path.exists():
        return _AgentEditResult(path=path)
    source = path.read_text()
    updated = transform(source)
    compile(updated, compile_name if compile_name is not None else str(path), "exec")
    changed = updated != source
    wrote = changed or write_when_unchanged
    if wrote:
        path.write_text(updated)
        await _ws_upload_agent_file(request, path, updated)
    return _AgentEditResult(
        path=path, exists=True, updated=updated, changed=changed, wrote=wrote
    )
