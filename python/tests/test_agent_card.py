"""Edge cases for the shared agent-card URL suffix helper."""

from __future__ import annotations

from apx_agent._agent_card import _AGENT_CARD_SUFFIX, _strip_agent_card_suffix


def test_suffix_constant() -> None:
    assert _AGENT_CARD_SUFFIX == "/.well-known/agent.json"


def test_url_with_suffix_is_stripped() -> None:
    assert (
        _strip_agent_card_suffix("https://fake.cloud.databricks.com/.well-known/agent.json")
        == "https://fake.cloud.databricks.com"
    )


def test_url_without_suffix_is_unchanged() -> None:
    assert (
        _strip_agent_card_suffix("https://fake.cloud.databricks.com/invocations")
        == "https://fake.cloud.databricks.com/invocations"
    )


def test_url_with_trailing_slashes_after_the_suffix_is_stripped() -> None:
    assert (
        _strip_agent_card_suffix("https://fake.cloud.databricks.com/.well-known/agent.json///")
        == "https://fake.cloud.databricks.com"
    )


def test_trailing_slash_without_suffix_is_removed() -> None:
    assert (
        _strip_agent_card_suffix("https://fake.cloud.databricks.com/")
        == "https://fake.cloud.databricks.com"
    )


def test_partial_suffix_is_kept() -> None:
    assert (
        _strip_agent_card_suffix("https://fake.cloud.databricks.com/.well-known/agent.json/extra")
        == "https://fake.cloud.databricks.com/.well-known/agent.json/extra"
    )


def test_both_callers_use_the_one_definition() -> None:
    # The two copies of the constant are gone; both callers import the shared
    # helper, so no module-level `_AGENT_CARD_SUFFIX` remains in either.
    import apx_agent._apps_authorization as auth
    import apx_agent._doctor as doctor

    assert not hasattr(auth, "_AGENT_CARD_SUFFIX")
    assert not hasattr(doctor, "_AGENT_CARD_SUFFIX")
    assert _strip_agent_card_suffix("https://fake.cloud.databricks.com/.well-known/agent.json") == (
        "https://fake.cloud.databricks.com"
    )
