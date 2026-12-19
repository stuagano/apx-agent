"""apx-agent migrate — Supervisor Agent and Knowledge Assistant migration (epic #1513).

Read-only export of Agent Bricks agents: each export is a normalized,
JSON-ready dict captured from the source agent with GET calls only, because a
migration must never change the source.

Each `apx-agent migrate` subcommand keeps its logic in its own module here.
"""

from .ka import export_knowledge_assistant

__all__ = ["export_knowledge_assistant"]
