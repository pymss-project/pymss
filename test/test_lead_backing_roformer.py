from __future__ import annotations

import logging

import numpy as np
import pytest
import torch
import yaml

from pymss import MSSeparator
from pymss.utils import get_model_from_config


def _config():
    return {
        "audio": {"chunk_size": 128, "sample_rate": 8000, "num_channels": 2},
        "model": {
            "dim": 8,
            "depth": 2,
            "stereo": True,
            "num_stems": 1,
            "time_transformer_depth": 1,
            "freq_transformer_depth": 1,
            "num_bands": 8,
            "dim_head": 4,
            "heads": 2,
            "attn_dropout": 0.0,
            "ff_dropout": 0.0,
            "flash_attn": True,
            "sample_rate": 8000,
            "stft_n_fft": 16,
            "stft_hop_length": 4,
            "stft_win_length": 16,
            "stft_normalized": False,
            "mask_estimator_depth": 2,
            "pool": [1, 2],
            "merged_bands_from": [None, 4],
            "time_window": [4, None],
            "time_heads": [1, 2],
            "ff_hidden": [16, 32],
            "mask_hidden": 16,
            "band_map": [True, False],
            "detail": [None, ["d"]],
            "mask_rank": 4,
            "mask_pool": 2,
            "split_hidden": 12,
        },
        "training": {
            "instruments": ["vocals", "backing", "other"],
            "target_instrument": "vocals",
            "use_amp": False,
        },
        "inference": {"dim_t": 33},
    }


@pytest.fixture
def lead_backing_files(tmp_path):
    config = _config()
    config_path = tmp_path / "kara2.yaml"
    model_path = tmp_path / "kara2.ckpt"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    model, _ = get_model_from_config(
        "mel_band_roformer", config_path, {"mlp_hidden_layers": 1, "zero_dc": False}
    )
    generator = torch.Generator().manual_seed(42)
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.normal_(mean=0.0, std=0.02, generator=generator)
    torch.save(model.state_dict(), model_path)
    return model_path, config_path


def _stereo_audio(length=640):
    wave = (np.sin(np.linspace(0, 8 * np.pi, length)) * 0.2).astype(np.float32)
    return np.stack([wave, wave * 0.5], axis=0)


def test_separator_uses_four_model_stems_instead_of_target_residual(lead_backing_files):
    model_path, config_path = lead_backing_files
    audio = _stereo_audio()
    logger = logging.getLogger(__name__)

    with MSSeparator(
        "mel_band_roformer",
        model_path,
        config_path,
        device="cpu",
        store_dirs={},
        logger=logger,
    ) as separator:
        assert type(separator.model).__name__ == "LeadBackingRoformer"
        assert separator.config.training.instruments == [
            "vocals",
            "backing",
            "lead",
            "instrumental",
        ]
        assert separator.config.training.target_instrument is None

        results = separator.separate(audio, pbar=False)
        assert list(results) == ["vocals", "backing", "lead", "instrumental"]
        for stem in results.values():
            assert stem.shape == (audio.shape[1], 2)
            assert np.isfinite(stem).all()
        np.testing.assert_allclose(results["vocals"] + results["instrumental"], audio.T, atol=1e-6)
        np.testing.assert_allclose(results["lead"] + results["backing"], results["vocals"], atol=1e-6)

        selected = separator.separate(audio, pbar=False, stems=["backing", "instrumental"])
        assert list(selected) == ["backing", "instrumental"]
        for stem in selected:
            np.testing.assert_allclose(selected[stem], results[stem], atol=1e-6)
