"""Shared serving of a built Topology-bundle page for the dev UI routes."""

from __future__ import annotations

from pathlib import Path

from apx_agent._dev import FileResponse, HTMLResponse


def _built_page_response(page: Path, ui_name: str) -> HTMLResponse | FileResponse:
    """Serve a built bundle page, or the 503 "not built" notice when it is missing."""
    if not page.exists():
        return HTMLResponse(
            f"{ui_name} UI not built — run "
            "<code>cd python/dev-ui/topology &amp;&amp; npm run build</code>.",
            status_code=503,
        )
    return FileResponse(page, media_type="text/html")
