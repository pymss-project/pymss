import hashlib
import json

import pytest
import yaml

from tools.batch_config_migration import migrate, rewrite


def test_preserve_bytes_and_only_edit_inference():
    raw = (
        "\ufeff# 音频\r\ntraining: {batch_size: 8}\r\nfreq: !!python/tuple [1, 2]\r\n"
        "inference:\r\n  batch_size: 16  # default\r\n  gain: 1e-4"
    ).encode()
    old, updated = rewrite(raw)
    assert old == 16
    assert updated == raw.replace(b"16", b"1")
    assert rewrite(updated) == (1, updated)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"inference: {dim_t: 1101}", b"inference: {batch_size: 1, dim_t: 1101}"),
        (b"inference:\r\n    x: 2", b"inference:\r\n    batch_size: 1\r\n    x: 2"),
    ],
)
def test_missing_key(raw, expected):
    assert rewrite(raw) == (None, expected)


@pytest.mark.parametrize(
    "raw",
    [
        b"inference: {batch_size: true}",
        b"inference: {batch_size: 4, batch_size: 2}",
        b"inference: {batch_size: 4}\nextra: !!python/object:builtins.object {}",
        b"inference: &params {batch_size: 2}\ntraining: *params",
        b"training: {batch_size: 4}",
    ],
)
def test_ambiguous_or_unsafe_input(raw):
    with pytest.raises((ValueError, yaml.YAMLError)):
        rewrite(raw)


def test_catalog_and_shared_paths(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    output = tmp_path / "out"
    catalog = tmp_path / "catalog.json"
    models = []
    for i, (kind, path, supported) in enumerate(
        [
            ("vr", "a.yaml", True),
            ("vr", "a.yaml", True),
            ("scnet", "b.yaml", True),
            ("legacy_demucs", "c.yaml", True),
            ("vr", "d.yaml", False),
            ("scnet", "missing.yaml", True),
            ("vr", "../bad.yaml", True),
        ]
    ):
        models.append(dict(name=str(i), model_type=kind, config_relpath=path, supported=supported))
    models[0]["legacy_config_sha256"] = ["a" * 64]
    catalog.write_text(json.dumps({"models": models}))
    raw = b"inference: {batch_size: 2}"
    updated = raw.replace(b"2", b"1")
    for key in "acd":
        (source / f"{key}.yaml").write_bytes(raw)
    (source / "b.yaml").write_bytes(b"model: {}\naudio: {chunk_size: 128}\ntraining: {instruments: [stem]}\n" + updated)
    summary = migrate(catalog, source, output)
    assert summary["changed"] == summary["unchanged"] == 1
    assert summary["skipped"] == summary["review"] == 2
    assert (source / "a.yaml").read_bytes() == raw
    assert sorted(p.name for p in (output / "candidate").iterdir()) == ["a.yaml", "b.yaml"]
    assert not (output / "catalog.json").exists()
    catalog.write_text(json.dumps({"models": models[:5]}))
    output = tmp_path / "verified"
    migrate(catalog, source, output)
    staged_catalog = json.loads((output / "catalog.json").read_bytes())
    assert staged_catalog["updated_at"]
    staged = staged_catalog["models"]
    assert staged[2:] == models[2:5]
    for before, after in zip(models[:2], staged[:2]):
        assert after["legacy_config_sha256"] == before.get("legacy_config_sha256", []) + [hashlib.sha256(raw).hexdigest()]
        assert after["config_sha256"] == hashlib.sha256(updated).hexdigest()
        assert after["config_size_bytes"] == len(updated)
    with pytest.raises(FileExistsError):
        migrate(catalog, source, source)


def test_incomplete_model_config_never_generates_migration_history(tmp_path):
    catalog = tmp_path / "catalog.json"
    model = dict(name="test", model_type="bs_roformer", config_relpath="test.yaml", supported=True)
    catalog.write_text(json.dumps({"models": [model]}))
    (tmp_path / "test.yaml").write_text("audio: {chunk_size: 128}\ninference: {batch_size: 4}\n")
    output = tmp_path / "out"
    assert migrate(catalog, tmp_path, output)["review"] == 1
    assert not (output / "catalog.json").exists()
    assert not (output / "candidate/test.yaml").exists()


@pytest.mark.parametrize("value", ["null", "[1, 2]", "false", "auto"])
def test_legacy_non_mapping_inference_is_skipped(tmp_path, value):
    catalog = tmp_path / "catalog.json"
    model = dict(name="legacy", model_type="legacy_demucs", supported=True, config_relpath="legacy.yaml")
    catalog.write_text(json.dumps({"models": [model]}))
    (tmp_path / "legacy.yaml").write_text(f"inference: {value}")
    output = tmp_path / "out"
    summary = migrate(catalog, tmp_path, output)
    assert summary["skipped"] == 1 and not summary["review"]
    record = json.loads((output / "config_batch_migration.json").read_bytes())["records"][0]
    assert record["old_batch_size"] is record["new_batch_size"] is None
    assert json.loads((output / "catalog.json").read_bytes())["models"] == [model]
