"""apx-agent migrate — read-only export of Agent Bricks agents.

Each export is a normalized, JSON-ready dict captured from the source agent
with GET calls only: a migration must never change the source.
"""

from .ka import export_knowledge_assistant

__all__ = ["export_knowledge_assistant"]
