"""Tests for `common.model_window.model_windows`.

Stub objects only: no real embedding model is imported or downloaded. The
stubs mirror the attribute layout the function reads, so a missing or malformed
attribute is proven to report `None` rather than raise.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from common.model_window import model_windows


class _WithItem:
    """A stub whose `model[0].auto_model.config` carries the ceiling."""

    def __init__(self, ceiling: object, effective: int | None = 128) -> None:
        if effective is not None:
            self.max_seq_length = effective
        self._ceiling = ceiling

    def __getitem__(self, index: int) -> object:
        if index != 0:
            raise IndexError(index)
        config = SimpleNamespace(max_position_embeddings=self._ceiling)
        return SimpleNamespace(auto_model=SimpleNamespace(config=config))


class _IndexRaises:
    """A stub whose `model[0]` raises `IndexError`."""

    max_seq_length = 128

    def __getitem__(self, index: int) -> object:
        raise IndexError(index)


def test_full_stub_reports_both_numbers() -> None:
    assert model_windows(_WithItem(514)) == (128, 514)


def test_transformers_model_takes_precedence_over_the_item_path() -> None:
    stub = _WithItem(514)
    stub.transformers_model = SimpleNamespace(
        config=SimpleNamespace(max_position_embeddings=384)
    )
    assert model_windows(stub) == (128, 384)


def test_object_without_getitem_reports_no_ceiling() -> None:
    assert model_windows(SimpleNamespace(max_seq_length=128)) == (128, None)


def test_getitem_raising_index_error_reports_no_ceiling() -> None:
    assert model_windows(_IndexRaises()) == (128, None)


@pytest.mark.parametrize("ceiling", [True, " 512", 0, -1])
def test_non_positive_or_non_int_ceiling_reports_none(ceiling: object) -> None:
    assert model_windows(_WithItem(ceiling)) == (128, None)


def test_config_without_effective_reports_only_the_ceiling() -> None:
    assert model_windows(_WithItem(512, effective=None)) == (None, 512)


def test_none_model_reports_nothing() -> None:
    assert model_windows(None) == (None, None)
