"""The shared Annotated-marker check behind the FastAPI and state dependency helpers."""

from __future__ import annotations

from typing import Annotated

from fastapi import params

from apx_agent._inspection import _is_fastapi_dependency, _is_state_dependency
from apx_agent._state_marker import _STATE_DEP


def test_non_annotated_annotation_is_rejected_by_both():
    assert _is_fastapi_dependency(str) is False
    assert _is_state_dependency(str) is False


def test_depends_metadata_matches_the_fastapi_check_only():
    annotation = Annotated[str, params.Depends()]
    assert _is_fastapi_dependency(annotation) is True
    assert _is_state_dependency(annotation) is False


def test_state_marker_matches_the_state_check_only():
    annotation = Annotated[str, _STATE_DEP]
    assert _is_state_dependency(annotation) is True
    assert _is_fastapi_dependency(annotation) is False


def test_unrelated_metadata_matches_neither_check():
    annotation = Annotated[str, "unrelated"]
    assert _is_fastapi_dependency(annotation) is False
    assert _is_state_dependency(annotation) is False
