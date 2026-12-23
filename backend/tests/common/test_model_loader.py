"""The one model loader: device, dtype and window resolved in one place.

`sentence-transformers` is replaced through `sys.modules` rather than installed:
the suite must run without torch or a weights download.
"""

import sys
import types

import pytest

from common import model_loader
from common.model_loader import load_embedding_model, probe_window


class FakeAutoModel:
    class Config:
        max_position_embeddings = 512

    config = Config()


class FakeAutoModelCeiling128:
    class Config:
        max_position_embeddings = 128

    config = Config()


class FakeTransformer:
    """Just enough of the surface `model_windows` reads."""

    def __init__(self, name, device=None, model_kwargs=None):
        self.name = name
        self.device = device
        self.model_kwargs = model_kwargs or {}
        self.max_seq_length = 128
        self.auto_model = FakeAutoModel()

    def __getitem__(self, index):
        return self


class FakeTransformerCeiling128(FakeTransformer):
    """The same fake encoder, with a positional budget low enough to clamp to."""

    def __init__(self, name, device=None, model_kwargs=None):
        super().__init__(name, device=device, model_kwargs=model_kwargs)
        self.auto_model = FakeAutoModelCeiling128()


class FakeCuda:
    """The one CUDA fact `resolve_device` reads."""

    def is_available(self):
        return True


class FakeTorch:
    """The dtype attributes `resolve_dtype` reads, plus the CUDA probe."""

    float32 = "torch.float32"
    float16 = "torch.float16"
    bfloat16 = "torch.bfloat16"
    cuda = FakeCuda()


@pytest.fixture
def stubbed(monkeypatch):
    """Install the fake `sentence_transformers`, returning the constructed models."""
    built = []

    def construct(name, device=None, model_kwargs=None):
        model = FakeTransformer(name, device=device, model_kwargs=model_kwargs)
        built.append(model)
        return model

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=construct),
    )
    return built


def test_auto_dtype_on_cpu_is_float32(stubbed):
    # Half precision is slower on a CPU, so `auto` must not pick it there.
    loaded = load_embedding_model(
        "model/x", requested_device="cpu", torch_module=FakeTorch()
    )

    assert loaded.device == "cpu"
    assert loaded.dtype == "float32"
    assert stubbed[0].model_kwargs["torch_dtype"] == "torch.float32"


def test_auto_dtype_on_cuda_is_float16(stubbed):
    # Half the VRAM and the tensor cores: the reason `auto` exists.
    loaded = load_embedding_model(
        "model/x", requested_device="cuda", torch_module=FakeTorch()
    )

    assert loaded.device == "cuda"
    assert loaded.dtype == "float16"
    assert stubbed[0].model_kwargs["torch_dtype"] == "torch.float16"


def test_requested_dtype_name_is_case_and_space_insensitive(stubbed):
    loaded = load_embedding_model(
        "model/x",
        requested_device="cpu",
        requested_dtype=" FLOAT16 ",
        torch_module=FakeTorch(),
    )

    assert loaded.dtype == "float16"
    assert stubbed[0].model_kwargs["torch_dtype"] == "torch.float16"


def test_window_is_clamped_to_the_encoder_ceiling(monkeypatch):
    # Asking for more than the encoder can take would truncate a second time,
    # silently, so the loader clamps and records the window it really used.
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=FakeTransformerCeiling128),
    )
    loaded = load_embedding_model(
        "model/x",
        requested_device="cpu",
        max_seq_length=512,
        torch_module=FakeTorch(),
    )

    assert loaded.model.max_seq_length == 128
    assert loaded.window == (128, 128)


def test_zero_window_keeps_the_models_own(stubbed):
    # `0` is the default and means "do not override"; the model's own 128 stays.
    loaded = load_embedding_model(
        "model/x",
        requested_device="cpu",
        max_seq_length=0,
        torch_module=FakeTorch(),
    )

    assert loaded.model.max_seq_length == 128
    assert loaded.window == (128, 512)


def test_forced_device_skips_the_resolver(stubbed, monkeypatch):
    # `device=` is how a caller says "already decided"; resolving again would
    # let a CPU-only torch build reject a device the caller resolved itself.
    def explode(*args, **kwargs):
        raise AssertionError("a forced device must not be resolved again")

    monkeypatch.setattr(model_loader, "resolve_device", explode)

    loaded = load_embedding_model(
        "model/x", requested_device="cuda", device="cpu", torch_module=FakeTorch()
    )

    assert loaded.device == "cpu"
    assert loaded.dtype == "float32"


def test_probe_window_never_resolves_a_dtype(stubbed, monkeypatch):
    # The normalize stage reads the window on the CPU and has no use for a
    # dtype; resolving one would import torch for nothing.
    def explode(*args, **kwargs):
        raise AssertionError("probe_window must not resolve a dtype")

    monkeypatch.setattr(model_loader, "resolve_dtype", explode)

    assert probe_window("model/x", device="cpu") == 128
    assert stubbed[0].model_kwargs == {}


def test_probe_window_returns_none_when_the_model_reports_no_window(monkeypatch):
    class NoWindow:
        def __init__(self, name, device=None):
            pass

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=NoWindow),
    )

    assert probe_window("model/x") is None
