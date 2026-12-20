"""Shared Databricks Apps URL to app-name parser used by remote resolution and LoopAgent sub-agent dispatch."""

from __future__ import annotations

from urllib.parse import urlparse


def _url_to_app_name(url: str) -> str | None:
    """Extract Databricks App name from URL.

    Pattern: ``https://<app-name>-<workspace-id>.cloud.databricksapps.com``
    or:      ``https://<app-name>.workspace.databricksapps.com``

    Returns None if the URL is not a Databricks Apps URL.
    """
    if not url or "databricksapps.com" not in url:
        return None
    try:
        host = urlparse(url).hostname or ""
        parts = host.split(".")
        if parts:
            name_with_id = parts[0]
            segments = name_with_id.split("-")
            for i in range(len(segments) - 1, 0, -1):
                if segments[i].isdigit() and len(segments[i]) > 8:
                    return "-".join(segments[:i])
            return name_with_id
    except Exception:
        pass
    return None
