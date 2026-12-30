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
    raw = b"model: {band_SR: [0.2, 0.8]}\naudio: {chunk_size: 128}\ntraining: {instruments: [vocals]}\n"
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
        assert report.count("config_sha256, config_size_bytes") == 2
        assert "legacy_config_sha256" not in report
        return
    after = json.loads(catalog.read_bytes())["models"]
    for before, model in zip(models, after, strict=True):
        expected = before.copy()
        if not flags:
            expected.update(config_size_bytes=len(raw), config_sha256=hashlib.sha256(raw).hexdigest())
        weight = tmp_path / model["relpath"]
        if weight.exists():
            expected.update(size_bytes=weight.stat().st_size)
            expected["target_stem"] = "vocals"
            if not flags:
                expected.update(sha256=hashlib.sha256(weight.read_bytes()).hexdigest())
        assert model == expected


@pytest.mark.parametrize("compute_hash", [True, False])
def test_same_stem_yaml_replaces_shared_path(tmp_path, monkeypatch, compute_hash):
    monkeypatch.setattr(builder, "CATALOG_PATH", tmp_path / "catalog.json")
    models = []
    for name in ("dual", "v2"):
        weight = tmp_path / f"{name}.ckpt"
        weight.write_bytes(b"weights")
        weight.with_suffix(".yaml").write_text(f"name: {name}")
        models.append(dict(
            name=weight.name, relpath=weight.name, config_relpath="dual.yaml",
            config_sha256="a" * 64, config_size_bytes=100, legacy_config_sha256=["b" * 64],
        ))
    catalog = {"models": models}
    entries, _ = builder.scan(tmp_path, catalog, {}, "", "", compute_hash)
    builder.merge_into_catalog(catalog, entries, {}, False)
    for model in models:
        config = (tmp_path / model["name"]).with_suffix(".yaml")
        assert model["config_relpath"] == config.name
        if config.name == "dual.yaml":
            assert model["legacy_config_sha256"] == ["b" * 64]
        else:
            assert "legacy_config_sha256" not in model
        if compute_hash:
            assert model["config_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
            assert model["config_size_bytes"] == config.stat().st_size
        elif config.name == "dual.yaml":
            assert (model["config_sha256"], model["config_size_bytes"]) == ("a" * 64, 100)
        else:
            assert "config_sha256" not in model and "config_size_bytes" not in model


@pytest.mark.parametrize("compute_hash", [True, False])
@pytest.mark.parametrize("new", [b"model: {}\n", b"model: {}\r\ninference: {batch_size: 1}\r\n"])
def test_partial_rescan_preserves_shared_history(tmp_path, compute_hash, new):
    old = b"model: {}\r\n"
    previous = hashlib.sha256(old).hexdigest()
    current = hashlib.sha256(new).hexdigest()
    (tmp_path / "shared.yaml").write_bytes(new)
    (tmp_path / "a.ckpt").write_bytes(b"weights")
    models = [
        dict(name=f"{name}.ckpt", relpath=f"{name}.ckpt", config_relpath="shared.yaml",
             config_sha256=previous, config_size_bytes=len(old))
        for name in ("a", "b")
    ]
    models[1]["legacy_config_sha256"] = ["b" * 64, previous, current]
    catalog = {"models": models}
    published = {"models": [models[0].copy()]}
    for _ in range(2):
        entries, _ = builder.scan(tmp_path, catalog, {}, "", "", compute_hash)
        builder.merge_into_catalog(catalog, entries, {}, True, published_catalog=published)
    if compute_hash:
        assert all(m["config_sha256"] == current for m in models)
        assert models[0]["legacy_config_sha256"] == [previous]
        assert models[1]["legacy_config_sha256"] == ["b" * 64, previous]
    else:
        assert [m["config_sha256"] for m in models] == [previous, previous]
        assert "legacy_config_sha256" not in models[0]
        assert models[1]["legacy_config_sha256"] == ["b" * 64, previous, current]


def test_direct_merge_archives_only_published_catalog_digests():
    previous, intermediate, current = [hashlib.sha256(value).hexdigest() for value in (b"old", b"middle", b"last")]
    row = dict(name="m.ckpt", relpath="m.ckpt", config_relpath="m.yaml", config_sha256=previous)
    catalog = {"models": [row]}
    published = {"models": [row.copy(), {"config_relpath": "other.yaml", "config_sha256": "e" * 64}]}
    for digest in [intermediate, current, current]:
        incoming = dict(row, config_sha256=digest, config_size_bytes=5, legacy_config_sha256=["f" * 64])
        builder.merge_into_catalog(catalog, [incoming], {}, True, published_catalog=published)
    assert row["legacy_config_sha256"] == [previous]
    assert row["config_sha256"] == current


@pytest.mark.parametrize("published", [
    {"records": []},
    {"models": ["test"]},
    {"models": [{"config_relpath": "a.yaml", "config_sha256": "invalid"}]},
    {"models": [{"config_relpath": "a.yaml", "config_sha256": "a" * 64, "legacy_config_sha256": "b" * 64}]},
])
def test_invalid_published_snapshot_fails_before_mutating_catalog(published):
    catalog = {"models": []}
    with pytest.raises(ValueError, match="published"):
        builder.merge_into_catalog(catalog, [{"name": "a.ckpt"}], {}, True, published_catalog=published)
    assert catalog == {"models": []}


def test_local_rescans_never_authorize_an_unpublished_edit(tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    monkeypatch.setattr(builder, "CATALOG_PATH", path)
    monkeypatch.setattr(sys, "argv", ["builder", "scan", str(tmp_path)])
    yaml_file = tmp_path / "m.yaml"
    (tmp_path / "m.ckpt").write_bytes(b"weight")
    row = dict(name="m.ckpt", relpath="m.ckpt", config_relpath="m.yaml", model_type="bs_roformer",
               supported=True, legacy_config_sha256=["a" * 64])
    path.write_text(json.dumps({"models": [row]}))
    for value in (1, 7, 1):
        yaml_file.write_text("model: {dim: 128, depth: 4}\naudio: {chunk_size: 128}\ntraining: {instruments: [vocals]}\n"
                             f"inference: {{batch_size: {value}}}\n")
        assert builder.main() == 0
    saved = json.loads(path.read_bytes())["models"][0]
    assert saved["legacy_config_sha256"] == ["a" * 64]
    assert saved["config_sha256"] == hashlib.sha256(yaml_file.read_bytes()).hexdigest()


@pytest.mark.parametrize("bad_yaml", ["model: [", "audio: {chunk_size: 64}", "model:", "[]"])
def test_invalid_shared_config_blocks_the_entire_scan(tmp_path, monkeypatch, capsys, bad_yaml):
    path = tmp_path / "catalog.json"
    monkeypatch.setattr(builder, "CATALOG_PATH", path)
    monkeypatch.setattr(sys, "argv", ["builder", "scan", str(tmp_path)])
    rows = [dict(name=name, relpath=name, config_relpath="shared.yaml", model_type="scnet",
                 supported=True, config_sha256="a" * 64) for name in ("a.ckpt", "b.ckpt")]
    original = json.dumps({"models": rows}).encode()
    path.write_bytes(original)
    (tmp_path / "b.ckpt").write_bytes(b"weight")
    (tmp_path / "shared.yaml").write_text(bad_yaml)
    assert builder.main() == 1
    assert "shared.yaml" in capsys.readouterr().err
    assert path.read_bytes() == original


def test_htdemucs_string_architecture_and_published_baseline(tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    published = tmp_path / "published.json"
    monkeypatch.setattr(builder, "CATALOG_PATH", path)
    (tmp_path / "drums.th").write_bytes(b"weights")
    config = tmp_path / "drums.yaml"
    config.write_bytes(b"audio: {chunk_size: 485100}\nmodel: htdemucs\nhtdemucs: {channels: 48}\n"
                       b"training: {instruments: [drums, bass], channels: 2, samplerate: 44100, segment: 11}\n")
    path.write_text(json.dumps({"models": [{"name": "other.ckpt", "relpath": "other.ckpt"}]}))
    published.write_text(json.dumps({"models": [{"config_relpath": "drums.yaml", "config_sha256": "b" * 64}]}))
    monkeypatch.setattr(sys, "argv", ["builder", "scan", str(tmp_path), "--published-catalog", str(published)])
    assert builder.main() == 0
    entry = json.loads(path.read_bytes())["models"][-1]
    assert entry["model_type"] == entry["architecture"] == "htdemucs"
    assert entry["supported"] and entry["target_stem"] == "drums/bass"
    assert entry["legacy_config_sha256"] == ["b" * 64]
