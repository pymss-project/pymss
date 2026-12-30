"""Check catalog YAML without importing the inference stack or loading weights."""

from pathlib import Path

import yaml


class CatalogLoader(yaml.SafeLoader):
    """Official MSST files use tuples for frequency bands and STFT settings."""


CatalogLoader.add_constructor("tag:yaml.org,2002:python/tuple", lambda loader, node: tuple(loader.construct_sequence(node)))


def load_catalog_yaml(path: Path) -> dict:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=CatalogLoader)
    except (UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid YAML: {path.name}") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError(f"expected a non-empty YAML mapping: {path.name}")
    return data


def validate_catalog_config(config: dict, model_type: str | None) -> None:
    """Validate required constructor inputs, leaving optional training settings alone."""
    def section(name):
        value = config.get(name)
        if not isinstance(value, dict):
            raise ValueError(f"{name} must be a mapping")
        return value

    def positive_ints(name, *keys):
        values = section(name)
        for key in keys:
            value = values.get(key)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name}.{key} must be a positive integer")

    def positive_number(name, key):
        value = section(name).get(key)
        if type(value) not in (int, float) or not 0 < value < float("inf"):
            raise ValueError(f"{name}.{key} must be a positive number")

    def stems(name, key):
        names = section(name).get(key)
        if not isinstance(names, (list, tuple)) or not names or not all(isinstance(s, str) and s.strip() for s in names):
            raise ValueError(f"{name}.{key} must be a non-empty list of names")

    for key in ("audio", "training", "inference"):
        if key in config and model_type not in {"legacy_demucs", "legacy_tasnet"}:
            section(key)

    if model_type == "htdemucs":
        if config.get("model") != "htdemucs":
            raise ValueError("expected model: htdemucs")
        section("htdemucs")
        positive_ints("training", "channels", "samplerate")
        positive_number("training", "segment")
    elif model_type == "bandit_v2":
        positive_ints("kwargs", "in_channels")
        stems("kwargs", "stems")
    elif model_type == "bandit":
        positive_ints("model", "in_channel")
        stems("model", "stems")
        if not config["model"].get("band_specs"):
            raise ValueError("missing model.band_specs")
    elif model_type == "mdx23c":
        positive_ints("audio", "num_channels", "dim_f")
        positive_ints("model", "num_subbands", "num_scales", "num_channels")
    elif model_type in {"bs_roformer", "bs_conformer", "bs_roformer_hyperace", "mel_band_roformer", "mel_band_conformer"}:
        positive_ints("model", "dim", "depth")
    elif model_type == "apollo":
        positive_ints("model", "sr", "feature_dim", "layer")
        positive_number("model", "win")
    elif model_type == "scnet":
        section("model")
    else:
        # VR and legacy models build their runtime settings from other sources.
        return

    # A truncated file can retain the entire constructor section while losing
    # the audio and output metadata that MSSeparator needs after construction.
    section("audio")
    stems("training", "instruments")
