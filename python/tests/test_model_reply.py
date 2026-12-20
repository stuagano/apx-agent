"""Edge cases for the shared chat-completion reply-text helper (#1548)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from apx_agent._model_reply import _model_reply_text


def _resp(content) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def test_no_choices_attribute_returns_empty() -> None:
    assert _model_reply_text(SimpleNamespace()) == ""


def test_empty_choices_returns_empty() -> None:
    assert _model_reply_text(SimpleNamespace(choices=[])) == ""


def test_choice_without_message_returns_empty() -> None:
    assert _model_reply_text(SimpleNamespace(choices=[SimpleNamespace()])) == ""


def test_none_content_returns_empty() -> None:
    assert _model_reply_text(_resp(None)) == ""


def test_empty_content_returns_empty() -> None:
    assert _model_reply_text(_resp("")) == ""


def test_surrounding_whitespace_is_stripped() -> None:
    assert _model_reply_text(_resp("  \n {\"a\": 1} \n ")) == '{"a": 1}'


def test_fenced_content_drops_fence_lines() -> None:
    assert _model_reply_text(_resp('```json\n{"a": 1}\n```')) == '{"a": 1}'


def test_fenced_without_closing_fence_keeps_body() -> None:
    assert _model_reply_text(_resp('```json\n{"a": 1}')) == '{"a": 1}'


def test_fence_without_newline_raises_index_error() -> None:
    # Preserved quirk: an opening fence with no newline has nothing to strip,
    # so the split raises; callers catch it in their broad except.
    with pytest.raises(IndexError):
        _model_reply_text(_resp('```{"a": 1}```'))


def test_both_callers_use_the_shared_helper() -> None:
    from apx_agent import _ui_grounding
    from apx_agent._dev_routes import setup

    assert setup._model_reply_text is _model_reply_text
    assert _ui_grounding._model_reply_text is _model_reply_text
