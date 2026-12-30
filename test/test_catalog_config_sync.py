import hashlib
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from pymss import model_download as download
from pymss.model_registry import ModelEntry


OLD = b"inference:\n  batch_size: 4\n"
CURRENT = b"inference:\n  batch_size: 1\n"
CUSTOM = b"inference:\n  batch_size: 2\n"
HTDEMUCS = (
    b"audio: {chunk_size: 485100}\nmodel: htdemucs\nhtdemucs: {channels: 48}\n"
    b"training: {instruments: [drums], channels: 2, samplerate: 44100, segment: 10}\n"
    b"inference: {batch_size: 1}\n"
)
BANDIT_V2 = (
    b"audio: {chunk_size: 384000}\nkwargs: {in_channels: 1, stems: [speech, music, sfx], fs: 44100}\n"
    b"training: {instruments: [speech, music, sfx]}\ninference: {batch_size: 1}\n"
)
APOLLO = (
    b"audio: {chunk_size: 132300}\nmodel: {sr: 44100, win: 20, feature_dim: 256, layer: 6}\n"
    b"training: {instruments: [restored, addition]}\n"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def entry():
    return ModelEntry.from_dict(
        {
            "name": "fixture",
            "relpath": "weights.ckpt",
            "size_bytes": 6,
            "supported": True,
            "config_relpath": "configs/model.yaml",
            "config_sha256": digest(CURRENT),
            "config_size_bytes": len(CURRENT),
            "legacy_config_sha256": [digest(OLD)],
        }
    )


@pytest.fixture
def config(entry, tmp_path):
    path = tmp_path / entry.config_relpath
    path.parent.mkdir()
    path.write_bytes(OLD)
    return path


@pytest.fixture
def transfer(monkeypatch):
    def write(_url, dest, *_args, **_kwargs):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(CURRENT)

    mock = Mock(side_effect=write)
    monkeypatch.setattr(download, "_download_file", mock)
    return mock


def test_sync_compatible_entry_and_mirror(entry, config, tmp_path, transfer):
    @dataclass
    class StudioEntry:
        supported: bool
        config_relpath: str
        config_sha256: str
        config_size_bytes: int
        legacy_config_sha256: list[str]

    studio = StudioEntry(True, entry.config_relpath, digest(CURRENT), len(CURRENT), [digest(OLD)])
    assert download.sync_catalog_config(studio, tmp_path, source="hf-mirror", timeout=7, proxy="") == "updated"
    assert config.read_bytes() == CURRENT
    assert download.sync_catalog_config(entry, tmp_path) == "current"
    transfer.assert_called_once()
    url, staged, size, sha = transfer.call_args.args
    assert url == download.remote_url(entry.config_relpath, source="hf-mirror")
    assert staged != config and not staged.exists()
    assert (size, sha) == (len(CURRENT), digest(CURRENT))
    assert transfer.call_args.kwargs == {"timeout": 7, "retries": 0, "proxy": "", "progress_callback": None}


def test_ineligible_entries_never_download(entry, config, tmp_path, transfer):
    old = ModelEntry.from_dict(
        {"name": entry.name, "relpath": entry.relpath, "supported": True, "config_relpath": entry.config_relpath}
    )
    assert (old.config_sha256, old.config_size_bytes, old.legacy_config_sha256) == ("", 0, ())
    for item in (
        old,
        replace(entry, supported=False),
        replace(entry, config_relpath="../model.yaml"),
        replace(entry, config_relpath=entry.relpath),
        replace(entry, config_sha256="bad"),
    ):
        assert download.sync_catalog_config(item, tmp_path) == "unavailable"
    assert download.sync_catalog_config(replace(entry, legacy_config_sha256=()), tmp_path) == "custom"
    assert config.read_bytes() == OLD
    config.write_bytes(CUSTOM)
    assert download.sync_catalog_config(entry, tmp_path) == "custom"
    assert config.read_bytes() == CUSTOM
    config.unlink()
    assert download.sync_catalog_config(entry, tmp_path) == "missing"
    transfer.assert_not_called()


@pytest.mark.parametrize("payload", [CUSTOM, b"x: [", b"scalar", b"{}"])
def test_invalid_download_preserves_original(entry, config, tmp_path, transfer, payload):
    if payload != CUSTOM:
        entry = replace(entry, config_sha256=digest(payload), config_size_bytes=len(payload))
    def write_invalid(url, dest, *args, **kwargs):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)

    transfer.side_effect = write_invalid
    with pytest.raises(download.DownloadValidationError):
        download.sync_catalog_config(entry, tmp_path)
    assert config.read_bytes() == OLD
    assert list(config.parent.iterdir()) == [config]


@pytest.mark.parametrize("status", ["missing", "custom"])
def test_recheck_before_replace(entry, config, tmp_path, transfer, status):
    def edit(url, dest, *args, **kwargs):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(CURRENT)
        if status == "missing":
            config.unlink()
        else:
            config.write_bytes(CUSTOM)

    transfer.side_effect = edit
    assert download.sync_catalog_config(entry, tmp_path) == status
    if status == "missing":
        assert not config.exists()
    else:
        assert config.read_bytes() == CUSTOM


def test_busy_retry_reuses_only_verified_staging_and_rechecks_local_changes(entry, config, tmp_path, transfer):
    staging = tmp_path / "staging"
    for _ in range(2):
        assert download.prepare_catalog_config(entry, tmp_path, staging) == ("prepared", digest(OLD))
    transfer.assert_called_once()
    (staging / entry.config_relpath).write_bytes(CUSTOM)
    assert download.prepare_catalog_config(entry, tmp_path, staging) == ("prepared", digest(OLD))
    assert transfer.call_count == 2
    config.write_bytes(CUSTOM)
    assert download.prepare_catalog_config(entry, tmp_path, staging) == ("custom", None)
    assert config.read_bytes() == CUSTOM


def test_publication_replaces_from_the_target_directory(entry, config, tmp_path, transfer, monkeypatch):
    staging = tmp_path / "staging"
    status, original = download.prepare_catalog_config(entry, tmp_path, staging)
    assert status == "prepared"
    replace_file = download.os.replace

    def same_directory_only(src, dst):
        assert src.parent == dst.parent == config.parent
        replace_file(src, dst)

    monkeypatch.setattr(download.os, "replace", same_directory_only)
    assert download.publish_catalog_config(entry, tmp_path, staging, original) == "updated"
    assert config.read_bytes() == CURRENT


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("mode", [0o640, 0o644])
def test_sync_preserves_config_permissions(entry, config, tmp_path, transfer, mode):
    config.chmod(mode)
    assert download.sync_catalog_config(entry, tmp_path) == "updated"
    assert stat.S_IMODE(config.stat().st_mode) == mode


def test_publication_revalidates_structure_for_current_catalog(entry, config, tmp_path, transfer):
    staging = tmp_path / "staging"
    status, original = download.prepare_catalog_config(entry, tmp_path, staging)
    assert status == "prepared"
    # The digest still matches, but a new model declaration requires more fields.
    changed = replace(entry, model_type="bs_roformer")
    with pytest.raises(download.DownloadValidationError, match="model must be a mapping"):
        download.publish_catalog_config(changed, tmp_path, staging, original)
    assert config.read_bytes() == OLD
    assert list(config.parent.iterdir()) == [config]
    transfer.assert_called_once()


def test_download_failure_cleans_staging_files(entry, config, tmp_path, transfer):
    def fail(url, dest, *args, **kwargs):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.with_suffix(".yaml.part").touch()
        dest.with_suffix(".yaml.part.aria2").touch()
        raise download.DownloadError("offline")

    transfer.side_effect = fail
    with pytest.raises(download.DownloadError, match="offline"):
        download.sync_catalog_config(entry, tmp_path)
    assert config.read_bytes() == OLD
    assert list(config.parent.iterdir()) == [config]


@pytest.mark.parametrize("force", [False, True])
def test_unusable_config_link_stops_before_any_download(entry, config, tmp_path, transfer, monkeypatch, force):
    weight = tmp_path / entry.relpath
    files = [(entry.relpath, weight), (entry.config_relpath, config)]
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, files))
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == config)
    config.unlink()
    with pytest.raises(download.DownloadValidationError, match="symlink"):
        download.download_model(entry.name, force=force)
    config.touch()
    with pytest.raises(download.DownloadValidationError, match="symlink"):
        download.download_model(entry.name, force=force)
    transfer.assert_not_called()
    config.write_bytes(CUSTOM)
    result = download.download_model(entry.name, force=force)
    assert result["skipped"] == [str(config)]
    assert config.read_bytes() == CUSTOM
    transfer.assert_called_once()


@pytest.mark.parametrize("model_type, damaged", [
    ("bs_roformer", b"audio: {chunk_size: 352800}"),
    ("bs_roformer", b"model: {dim: 128}"),
    ("bs_roformer", b"audio: {chunk_size: 128}\nmodel: {dim: 128, depth: 4}"),
    ("htdemucs", HTDEMUCS.split(b"training:")[0] + b"training:\n"),
    ("htdemucs", HTDEMUCS.replace(b"samplerate: 44100, ", b"")),
    ("htdemucs", HTDEMUCS.replace(b"[drums]", b"[]")),
    ("htdemucs", HTDEMUCS.replace(b"segment: 10", b"segment: 0")),
    ("bandit_v2", b"kwargs:\n"),
    ("bandit_v2", b"kwargs: {in_channels: 1}"),
    ("bandit_v2", b"kwargs: {in_channels: 1, stems: speech}"),
    ("apollo", APOLLO.replace(b"win: 20", b"win: 0")),
])
def test_sync_rejects_broken_config_even_with_matching_catalog_hash(entry, config, tmp_path, model_type, damaged):
    entry = replace(entry, model_type=model_type, config_sha256=digest(damaged), config_size_bytes=len(damaged))
    staging = tmp_path / "staging"
    candidate = staging / entry.config_relpath
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(damaged)
    with pytest.raises(download.DownloadValidationError, match="model.yaml"):
        download.prepare_catalog_config(entry, tmp_path, staging)
    assert config.read_bytes() == OLD


@pytest.mark.parametrize("model_type, damaged, fixed", [
    ("htdemucs", HTDEMUCS.replace(b"samplerate: 44100, ", b""), HTDEMUCS),
    ("htdemucs", HTDEMUCS.split(b"training:")[0] + b"training:\n", HTDEMUCS),
    ("bandit_v2", b"kwargs:\n", BANDIT_V2),
    ("apollo", APOLLO.replace(b"win: 20, ", b""), APOLLO),
])
def test_force_repairs_incomplete_sections(entry, config, tmp_path, monkeypatch, model_type, damaged, fixed):
    entry = replace(entry, model_type=model_type, config_sha256=digest(fixed), config_size_bytes=len(fixed))
    config.write_bytes(damaged)
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, [(entry.config_relpath, config)]))
    mirror = tmp_path / "mirror"
    remote = mirror / entry.config_relpath
    remote.parent.mkdir(parents=True)
    remote.write_bytes(fixed)
    monkeypatch.setattr(download, "ARIA2C_PATH", None)
    result = download.download_model(entry.name, tmp_path, endpoint=mirror.as_uri(), force=True, proxy="")
    assert result["downloaded"] == [str(config)]
    assert config.read_bytes() == fixed
    assert [p.read_bytes() for p in config.parent.glob("*.bak")] == [damaged]


@pytest.mark.parametrize("content", [OLD, CUSTOM])
def test_normal_download_preserves_existing_configs(entry, config, tmp_path, transfer, monkeypatch, content):
    config.write_bytes(content)
    weight = tmp_path / entry.relpath
    files = [(entry.relpath, weight), (entry.config_relpath, config)]
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, files))
    for force in (False, True):
        result = download.download_model(entry.name, force=force)
        assert result["downloaded"] == [str(weight)]
        assert result["skipped"] == [str(config)]
        assert transfer.call_args.args[2:] == (entry.size_bytes, "")
        assert config.read_bytes() == content


@pytest.mark.parametrize(
    "options,expected", [
        ({"source": "huggingface"}, (len(CURRENT), digest(CURRENT))),
        ({"endpoint": "https://example.invalid"}, (None, "")),
        ({"verify": False}, (None, "")),
        ({"verify_remote": True}, (len(OLD), digest(OLD))),
    ],
)
def test_new_config_respects_download_verification(entry, config, tmp_path, transfer, monkeypatch, options, expected):
    config.unlink()
    weight = tmp_path / entry.relpath
    weight.write_bytes(b"weight")
    files = [(entry.relpath, weight), (entry.config_relpath, config)]
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, files))
    index = {entry.config_relpath: {"Size": len(OLD), "Sha256": digest(OLD)}}
    monkeypatch.setattr(download, "fetch_modelscope_file_index", lambda **kwargs: index)
    assert download.download_model(entry.name, **options)["downloaded"] == [str(config)]
    transfer.assert_called_once()
    assert transfer.call_args.args[1:] == (config, *expected)


def test_config_history_is_immutable_and_does_not_split_strings(entry):
    assert entry.legacy_config_sha256 == (digest(OLD),)
    malformed = ModelEntry.from_dict({"name": "m", "relpath": "m.pt", "legacy_config_sha256": digest(OLD)})
    assert malformed.legacy_config_sha256 == ()


@pytest.mark.parametrize("broken", [b"x", b"inference: [", b"{}"])
def test_only_explicit_force_repairs_invalid_yaml_and_keeps_original(entry, config, tmp_path, transfer, monkeypatch, broken):
    config.write_bytes(broken)
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, [(entry.config_relpath, config)]))
    assert download.download_model(entry.name)["skipped"] == [str(config)]
    assert not list(config.parent.glob("*.bak"))
    assert download.download_model(entry.name, force=True)["downloaded"] == [str(config)]
    assert config.read_bytes() == CURRENT
    assert [file.read_bytes() for file in config.parent.glob("*.bak")] == [broken]
    transfer.assert_called_once()


def test_force_repairs_audio_only_htdemucs_config(tmp_path, transfer):
    name = "HTDemucs4_FT_drums.th"
    entry, files = download.files_for_model(name, tmp_path)
    config = tmp_path / entry.config_relpath
    config.parent.mkdir(parents=True)
    transfer.side_effect = lambda _url, dest, *_args, **_kwargs: dest.write_bytes(
        HTDEMUCS if dest == config else b"weights"
    )
    broken = b"audio: {chunk_size: 485100}"
    config.write_bytes(broken)
    assert download.download_model(name, tmp_path)["skipped"] == [str(config)]
    assert config.read_bytes() == broken
    assert not list(config.parent.glob("*.bak"))
    result = download.download_model(name, tmp_path, force=True)
    assert result["downloaded"] == [str(path) for _, path in files]
    assert config.read_bytes() == HTDEMUCS
    assert [path.read_bytes() for path in config.parent.glob("*.bak")] == [broken]
    assert download.download_model(name, tmp_path, force=True)["skipped"] == [str(config)]


@pytest.mark.parametrize("model_type, content", [
    ("htdemucs", HTDEMUCS),
    ("bs_roformer", b"defaults: &defaults {model: {dim: 128, depth: 4}}\n<<: *defaults\n"
                    b"audio: {chunk_size: 128}\ntraining: {instruments: [vocals]}"),
    ("vr", b"band: {1: {sr: 44100}}"),
    ("legacy_demucs", b"models: [custom]"),
    ("bandit_v2", BANDIT_V2),
    ("apollo", APOLLO.replace(b"win: 20", b"win: 22.5")),
])
def test_force_preserves_model_specific_configs(entry, config, tmp_path, transfer, monkeypatch, model_type, content):
    entry = replace(entry, model_type=model_type)
    config.write_bytes(content)
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, [(entry.config_relpath, config)]))
    assert download.download_model(entry.name, tmp_path, force=True)["skipped"] == [str(config)]
    assert config.read_bytes() == content
    transfer.assert_not_called()


@pytest.mark.parametrize("force,content", [(False, b""), (True, b""), (True, b"inference: [")])
def test_download_preserves_registered_config(entry, config, tmp_path, transfer, monkeypatch, force, content):
    from types import SimpleNamespace
    from pymss import user_models

    config.write_bytes(content)
    monkeypatch.setattr(user_models, "list_user_models", lambda: [SimpleNamespace(config_path=str(config))])
    monkeypatch.setattr(download, "files_for_model", lambda *_: (entry, [(entry.config_relpath, config)]))
    assert download.download_model(entry.name, tmp_path, force=force)["skipped"] == [str(config)]
    assert config.read_bytes() == content
    assert not list(config.parent.glob("*.bak"))
    transfer.assert_not_called()


def test_sync_with_local_mirror_uses_real_downloader(entry, config, tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    published = mirror / entry.config_relpath
    published.parent.mkdir(parents=True)
    published.write_bytes(CURRENT)
    monkeypatch.setattr(download, "ARIA2C_PATH", None)
    assert download.sync_catalog_config(entry, tmp_path, endpoint=mirror.as_uri(), proxy="") == "updated"
    assert config.read_bytes() == CURRENT
    assert list(config.parent.iterdir()) == [config]


def test_cli_sync_config_uses_local_mirror_and_preserves_edits(entry, config, tmp_path, monkeypatch):
    from pymss import cli

    mirror = tmp_path / "mirror"
    published = mirror / entry.config_relpath
    published.parent.mkdir(parents=True)
    published.write_bytes(CURRENT)
    monkeypatch.setattr(cli, "get_model_entry", lambda name: entry)
    monkeypatch.setattr(download, "ARIA2C_PATH", None)
    args = cli.build_parser().parse_args([
        "sync-config", entry.name, "--model-dir", str(tmp_path), "--endpoint", mirror.as_uri(),
    ])
    assert args.func(args) == 0
    assert config.read_bytes() == CURRENT
    config.write_bytes(CUSTOM)
    assert args.func(args) == 0
    assert config.read_bytes() == CUSTOM
    assert not (tmp_path / entry.relpath).exists()


def test_user_registration_protects_referenced_catalog_yaml(entry, config, tmp_path, monkeypatch, transfer):
    from types import SimpleNamespace
    from pymss import user_models

    references = [SimpleNamespace(config_path=str(config))]
    monkeypatch.setattr(user_models, "list_user_models", lambda: references)
    assert download.sync_catalog_config(entry, tmp_path) == "custom"
    transfer.assert_not_called()
    references.clear()
    staging = tmp_path / "staging"
    status, original = download.prepare_catalog_config(entry, tmp_path, staging)
    assert status == "prepared"
    assert config.read_bytes() == OLD
    references.append(SimpleNamespace(config_path=str(config)))
    assert download.publish_catalog_config(entry, tmp_path, staging, original) == "custom"
    assert config.read_bytes() == OLD


def test_publication_rechecks_staged_content_without_network(entry, config, tmp_path, transfer):
    staging = tmp_path / "staging"
    status, original = download.prepare_catalog_config(entry, tmp_path, staging)
    assert status == "prepared"
    (staging / entry.config_relpath).write_bytes(CUSTOM)
    with pytest.raises(download.DownloadValidationError):
        download.publish_catalog_config(entry, tmp_path, staging, original)
    assert config.read_bytes() == OLD
    transfer.assert_called_once()
