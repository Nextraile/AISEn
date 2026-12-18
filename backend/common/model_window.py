"""The effective truncation window and the encoder's positional budget.

One pair of numbers, four call sites: three model-loading paths in
`ingestion/index/build.py`, `service/main.py`'s `_load_model`, and
`ingestion/normalize/stage.py` and `ingestion/filter/stage.py`. They all need the same answer, so it lives here, in
`common/`, which both images copy -- the serving image ships no `ingestion/`
package.

This module imports no torch (see `common/__init__.py`): the caller constructs
the model and passes it in. It never raises, because the one caller that logs
the pair and the one that serves it from `/ready` must not fail on a model that
lacks an attribute; an unknown value is `None`, which is visible, not fatal.

Measured 2026-12-10 on the pinned `sentence-transformers`:
`type(model[0].auto_model).__name__ == "BertModel"` and
`model[0].auto_model.config.max_position_embeddings == 512`, so the
`model[0].auto_model` path works today. `transformers_model` is tried first only
as future-proofing, not as a fix for a known break.
"""

from __future__ import annotations

from typing import Any

EFFECTIVE_ATTRIBUTE = "max_seq_length"
CEILING_ATTRIBUTE = "max_position_embeddings"


def _positive_int(value: Any) -> int | None:
    """`value` when it is a positive `int`, otherwise `None`.

    `bool` is rejected explicitly even though it subclasses `int`: `True` is not
    a window size, and reporting it as `1` would be a wrong answer rather than
    an unknown one.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _ceiling_tokens(model: Any) -> int | None:
    """The encoder's positional budget, or `None` when it cannot be read.

    `transformers_model` is tried first as future-proofing. The `model[0].auto_model`
    fallback is what works on the pinned version (measured 2026-12-10); every step
    is guarded so a layout this module does not know reports `None` instead of
    raising.
    """
    transformer = getattr(model, "transformers_model", None)
    if not transformer:
        try:
            transformer = model[0].auto_model
        except (TypeError, IndexError, KeyError, AttributeError):
            return None
    if transformer is None:
        return None
    config = getattr(transformer, "config", None)
    return _positive_int(getattr(config, CEILING_ATTRIBUTE, None))


def model_windows(model: Any) -> tuple[int | None, int | None]:
    """`(effective, ceiling)` for `model`: the window `encode()` truncates at, then
    the encoder's positional budget. Either side is `None` when it cannot be read.
    """
    effective = _positive_int(getattr(model, EFFECTIVE_ATTRIBUTE, None))
    return effective, _ceiling_tokens(model)
