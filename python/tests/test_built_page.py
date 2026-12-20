"""Tests for the shared built-page serving helper of the Topology/Discover dev UI routes."""

from __future__ import annotations

from pathlib import Path

from fastapi.responses import FileResponse, HTMLResponse

from apx_agent._built_page import _built_page_response


def _notice(ui_name: str) -> bytes:
    return (
        f"{ui_name} UI not built — run ".encode("utf-8")
        + b"<code>cd python/dev-ui/topology &amp;&amp; npm run build</code>."
    )


def test_existing_page_is_served_as_html(tmp_path: Path) -> None:
    page = tmp_path / "index.html"
    page.write_text("<html>topology</html>", encoding="utf-8")

    response = _built_page_response(page, "Topology")

    assert isinstance(response, FileResponse)
    assert response.status_code == 200
    assert response.media_type == "text/html"


def test_missing_page_returns_the_503_notice(tmp_path: Path) -> None:
    response = _built_page_response(tmp_path / "discover.html", "Discover")

    assert isinstance(response, HTMLResponse)
    assert response.status_code == 503
    assert response.body == _notice("Discover")


def test_each_ui_name_lands_in_its_own_notice(tmp_path: Path) -> None:
    topology = _built_page_response(tmp_path / "index.html", "Topology")
    discover = _built_page_response(tmp_path / "discover.html", "Discover")

    assert isinstance(topology, HTMLResponse)
    assert topology.body == _notice("Topology")
    assert isinstance(discover, HTMLResponse)
    assert discover.body == _notice("Discover")
