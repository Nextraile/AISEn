"""The one place the embedding model is constructed.

Resolves the device (`common.device.resolve_device`), the dtype
(`common.device.resolve_dtype`) and the truncation window
(`SETTINGS.embed_max_seq_length`, clamped to the encoder ceiling read by
`common.model_window`). Imports sentence-transformers lazily so `common/`
stays importable without it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from common.device import concrete_dtype_name, resolve_device, resolve_dtype
from common.model_window import model_windows


@dataclass(frozen=True)
class LoadedModel:
    """A constructed model plus the facts every caller records."""

    model: Any
    device: str
    dtype: str
    window: tuple[int | None, int | None]


def _window_after(model: Any, max_seq_length: int) -> tuple[int | None, int | None]:
    if max_seq_length:
        effective, ceiling = model_windows(model)
        model.max_seq_length = (
            ceiling if ceiling is not None and max_seq_length > ceiling
            else max_seq_length
        )
    return model_windows(model)


def load_embedding_model(
    model_name: str,
    *,
    requested_device: str = "auto",
    requested_dtype: str = "auto",
    max_seq_length: int = 0,
    device: str | None = None,
    torch_module: Any | None = None,
) -> LoadedModel:
    from sentence_transformers import SentenceTransformer

    resolved = device or resolve_device(requested_device, torch_module=torch_module)
    dtype = concrete_dtype_name(requested_dtype, resolved)
    model = SentenceTransformer(
        model_name,
        device=resolved,
        model_kwargs={"torch_dtype": resolve_dtype(dtype, resolved, torch_module)},
    )
    return LoadedModel(
        model=model, device=resolved, dtype=dtype,
        window=_window_after(model, max_seq_length),
    )


def probe_window(model_name: str, *, device: str = "cpu") -> int | None:
    """The effective truncation window, read on `device` with no dtype override."""
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_name, device=device)
    return model_windows(model)[0]
