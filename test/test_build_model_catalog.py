import hashlib
import json
import sys
from unittest.mock import Mock

import pytest

from tools import build_model_catalog as builder


@pytest.mark.parametrize("weights", [("dual",), ("v2",), ("dual", "v2")])
@pytest.mark.parametrize("flags", [[], ["--check"], ["--no-hash"]])
def test_shared_scnet_config(tmp_path, monkeypatch, capsys, weights, flags):
    folder = tmp_path / "spatial" / "phantom_center_wide"
    folder.mkdir(parents=True)
    config = folder / "gilliaan_scnet_centerwide_dual.yaml"
    raw = b"model: {band_SR: [0.2, 0.8]}\n"
    config.write_bytes(raw)
    models = []
    for variant in ("dual", "v2"):
        path = folder / f"gilliaan_scnet_centerwide_{variant}.ckpt"
        if variant in weights:
            path.write_bytes(variant.encode())
        models.append(
            dict(
                name=path.name,
                relpath=path.relative_to(tmp_path).as_posix(),
                config_relpath=config.relative_to(tmp_path).as_posix(),
                config_size_bytes=10,
                config_sha256="a" * 64,
                legacy_config_sha256=["b" * 64],
            )
        )
    catalog = tmp_path / "catalog.json"
    original = json.dumps({"models": models}).encode()
    catalog.write_bytes(original)
    monkeypatch.setattr(builder, "CATALOG_PATH", catalog)
    monkeypatch.setattr(sys, "argv", ["build_model_catalog", "scan", str(tmp_path), *flags])
    digest = Mock(wraps=builder.sha256_file)
    monkeypatch.setattr(builder, "sha256_file", digest)
    assert builder.main() == 0
    assert digest.call_count == (0 if flags == ["--no-hash"] else len(weights) + 1)
    if flags == ["--check"]:
        assert catalog.read_bytes() == original
        report = capsys.readouterr().out
        assert report.count("config_sha256") == report.count("config_size_bytes") == 2
        return
    after = json.loads(catalog.read_bytes())["models"]
    for before, model in zip(models, after, strict=True):
        expected = before.copy()
        if not flags:
            expected.update(config_size_bytes=len(raw), config_sha256=hashlib.sha256(raw).hexdigest())
        weight = tmp_path / model["relpath"]
        if weight.exists():
            expected.update(size_bytes=weight.stat().st_size)
            if not flags:
                expected.update(sha256=hashlib.sha256(weight.read_bytes()).hexdigest())
        assert model == expected


def test_same_stem_yaml_replaces_shared_path(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "CATALOG_PATH", tmp_path / "catalog.json")
    models = []
    for name in ("dual", "v2"):
        weight = tmp_path / f"{name}.ckpt"
        weight.write_bytes(b"weights")
        weight.with_suffix(".yaml").write_text(f"name: {name}")
        models.append(dict(name=weight.name, relpath=weight.name, config_relpath="dual.yaml"))
    catalog = {"models": models}
    entries, _ = builder.scan(tmp_path, catalog, {}, "", "", True)
    builder.merge_into_catalog(catalog, entries, {}, False)
    for model in models:
        config = (tmp_path / model["name"]).with_suffix(".yaml")
        assert model["config_relpath"] == config.name
        assert model["config_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
        assert model["config_size_bytes"] == config.stat().st_size
