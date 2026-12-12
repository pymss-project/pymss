from types import SimpleNamespace

import numpy as np
import pytest
import torch

from pymss import utils
from pymss.config import AttrDict


@pytest.fixture(params=["cpu", "cuda", "mps_control_flow"])
def overlap_device(request, monkeypatch):
    if request.param == "cuda":
        if not torch.cuda.is_available():
            pytest.skip("CUDA is unavailable")
        return "cuda"
    if request.param == "mps_control_flow":
        # Exercise the per-chunk MPS path with CPU tensor storage, without claiming MPS kernel coverage.
        monkeypatch.setattr(utils, "device_profile", lambda device: SimpleNamespace(device_type="mps"))
    return "cpu"


@pytest.mark.parametrize("counter_value", [1.0, 2.0, 0.0])
def test_finalize_cleans_nonfinite_values(counter_value):
    samples = torch.tensor([float("nan"), float("inf"), -float("inf"), 0.5, -2.0, 0.0])
    result = samples.repeat(2, 2, 1)
    counter = torch.full((1, 1, samples.numel()), counter_value)
    with np.errstate(divide="ignore", invalid="ignore"):
        expected = np.nan_to_num(result.numpy() / counter_value, nan=0.0)

    actual = utils._finalize_overlap(result, counter, samples.numel(), 0)

    assert actual.dtype == np.float32
    assert np.isfinite(actual).all()
    np.testing.assert_array_equal(actual, expected)


def test_finalize_preserves_border_crop_and_finite_samples():
    result = torch.arange(80, dtype=torch.float32).reshape(2, 2, 20)
    counter = torch.ones(1, 1, 20)

    expected = result[..., 4:16].numpy().copy()

    actual = utils._finalize_overlap(result, counter, 12, 4)

    np.testing.assert_array_equal(actual, expected)


@pytest.mark.parametrize("length", [8, 33])
@pytest.mark.parametrize("overlap", [0, 8])
@pytest.mark.parametrize("invalid", [False, True])
def test_demix_handles_short_and_nonoverlapping_outputs(overlap_device, length, overlap, invalid):
    class Model(torch.nn.Module):
        def forward(self, audio):
            output = audio.clone()
            if invalid:
                output[..., 0] = float("nan")
                output[..., 1] = float("inf")
            return output

    config = AttrDict({
        "audio": {"chunk_size": 16},
        "training": {"instruments": ["vocals"], "target_instrument": None, "use_amp": False},
        "inference": {"batch_size": 1, "overlap_size": overlap},
    })
    mix = torch.from_numpy(np.random.default_rng(12).normal(size=(2, length)).astype(np.float32))

    actual = utils.demix_track(config, Model(), mix, overlap_device, pbar=False)["vocals"]

    assert actual.shape == (2, length)
    assert actual.dtype == np.float32
    assert np.isfinite(actual).all()
    if not invalid:
        np.testing.assert_allclose(actual, mix.numpy(), rtol=1e-6, atol=1e-6)


@pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA is unavailable")
def test_demix_device_memory_does_not_grow_with_track_length():
    chunk_size = 4096
    config = AttrDict({
        "audio": {"chunk_size": chunk_size},
        "training": {"instruments": ["vocals", "other"], "target_instrument": None, "use_amp": False},
        "inference": {"batch_size": 2, "overlap_size": chunk_size // 2},
    })

    class Model(torch.nn.Module):
        def forward(self, audio):
            return torch.stack([audio * 0.25, audio * 0.75], dim=1)

    def peak_memory(chunks):
        mix = torch.from_numpy(np.random.default_rng(12).normal(size=(2, chunk_size * chunks)).astype(np.float32))
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
        before = torch.cuda.memory_allocated()
        actual = utils.demix_track(config, Model(), mix, "cuda", pbar=False)
        np.testing.assert_allclose(actual["vocals"], mix.numpy() * 0.25, atol=1e-6)
        np.testing.assert_allclose(actual["other"], mix.numpy() * 0.75, atol=1e-6)
        return torch.cuda.max_memory_allocated() - before

    assert peak_memory(800) == peak_memory(8)
