"""Supervisor Agent and Knowledge Assistant migration (epic #1513).

Each `apx-agent migrate` subcommand keeps its logic in its own module here;
this package stays import-free so sibling commands can land without
touching each other.
"""
