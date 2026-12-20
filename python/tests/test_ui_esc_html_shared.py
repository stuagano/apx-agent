"""Both dev UI pages embed the one shared escHtml helper (#1579)."""

from apx_agent._ui_edit import _ESC_HTML_JS, _render_edit_ui
from apx_agent._ui_setup import _render_setup_ui


def test_both_pages_embed_the_shared_esc_html_helper():
    pages = {
        "edit": _render_edit_ui("agent = 1\n"),
        "setup": _render_setup_ui({}),
    }
    for name, html in pages.items():
        assert _ESC_HTML_JS in html, f"{name} page missing the shared escHtml text"
        assert html.count("function escHtml(s) {") == 1, f"{name} page defines escHtml more than once"
