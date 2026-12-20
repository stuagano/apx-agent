"""The Hub and Probe dev UI pages share one ``esc`` JavaScript helper (#1581)."""

from __future__ import annotations

import textwrap

from apx_agent._ui_hub import render_hub_ui
from apx_agent._ui_nav import _ESC_JS
from apx_agent._ui_probe import _render_probe_ui


def test_hub_and_probe_render_the_shared_esc_helper():
    hub = render_hub_ui()
    probe = _render_probe_ui()
    # Both pages interpolate the one shared definition, each at its own indent.
    assert _ESC_JS in hub
    assert textwrap.indent(_ESC_JS, "  ") in probe
    # ...and each page still defines esc exactly once.
    assert hub.count("const esc = (s)") == 1
    assert probe.count("const esc = (s)") == 1
