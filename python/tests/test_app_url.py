"""Edge cases for the shared Databricks Apps URL to app-name parser."""

from __future__ import annotations

from apx_agent._app_url import _url_to_app_name


def test_empty_url_gives_none() -> None:
    assert _url_to_app_name("") is None


def test_non_apps_url_gives_none() -> None:
    assert _url_to_app_name("https://fake.cloud.databricks.com") is None


def test_apps_url_with_workspace_id_suffix_gives_app_name() -> None:
    assert _url_to_app_name("https://my-app-123456789012.cloud.databricksapps.com") == "my-app"


def test_multi_label_name_keeps_everything_before_the_id() -> None:
    assert _url_to_app_name("https://data-agent-123456789012.cloud.databricksapps.com") == "data-agent"


def test_apps_url_without_numeric_suffix_gives_first_label() -> None:
    assert _url_to_app_name("https://my-app.workspace.databricksapps.com") == "my-app"


def test_short_numeric_suffix_is_kept() -> None:
    # 8 digits is not > 8, so the whole first label stays.
    assert _url_to_app_name("https://my-app-12345678.cloud.databricksapps.com") == "my-app-12345678"


def test_nine_digit_suffix_is_stripped() -> None:
    assert _url_to_app_name("https://my-app-123456789.cloud.databricksapps.com") == "my-app"


def test_port_and_path_are_ignored() -> None:
    url = "https://my-app-123456789012.cloud.databricksapps.com:443/invocations"
    assert _url_to_app_name(url) == "my-app"


def test_userinfo_is_ignored() -> None:
    assert _url_to_app_name("https://user:pass@my-app-123456789012.cloud.databricksapps.com") == "my-app"


def test_malformed_url_gives_none() -> None:
    # urlparse raises ValueError on the invalid IPv6 host; the helper returns None.
    assert _url_to_app_name("https://[::1/databricksapps.com") is None


def test_both_callers_use_the_one_definition() -> None:
    # `_remote` re-exports the shared helper; LoopAgent keeps its static method
    # as a thin wrapper, so both old names still resolve.
    from apx_agent._remote import _url_to_app_name as remote_fn
    from apx_agent.workflow.loop_agent import LoopAgent

    assert remote_fn is _url_to_app_name
    assert LoopAgent._url_to_app_name("https://my-app-123456789012.cloud.databricksapps.com") == "my-app"
    assert LoopAgent._url_to_app_name("") is None
