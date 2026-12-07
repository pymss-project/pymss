from __future__ import annotations

import copy
import hashlib
import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import pymss.catalog_remote as catalog_remote
import pymss.model_registry as model_registry


def _model(name):
    return {
        "name": name,
        "aliases": [name],
        "model_type": "test",
        "architecture": "test",
        "supported": True,
        "unsupported_reason": "",
        "relpath": f"{name}.ckpt",
        "config_relpath": "",
        "auxiliary_relpaths": [],
        "size_bytes": 1,
        "primary_category": "vocal",
        "primary_category_cn": "",
        "secondary_category": "test",
        "secondary_category_cn": "",
        "target_stem": "",
        "sort_key": "",
    }


BUILTIN_CATALOG = {"schema_version": 1, "models": [_model("builtin_model")]}
CACHED_CATALOG = {"schema_version": 1, "models": [_model("cached_model")]}
OTHER_CACHED_CATALOG = {"schema_version": 1, "models": [_model("other_cached_model")]}
REMOTE_CATALOG = {"schema_version": 1, "models": [_model("remote_model")]}


def _builtin_loader():
    return copy.deepcopy(BUILTIN_CATALOG)


def _iso_ago(*, hours=0, minutes=0, seconds=0):
    moment = datetime.now(timezone.utc) - timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return moment.replace(microsecond=0).isoformat()


def _write_cache(
    cache_dir: Path,
    data: dict,
    *,
    fetched_at=None,
    etag='"etag-v1"',
    last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data).encode("utf-8")
    (cache_dir / catalog_remote.CATALOG_FILENAME).write_bytes(raw)
    meta = {
        "url": catalog_remote.CATALOG_URL,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "etag": etag,
        "last_modified": last_modified,
        "fetched_at": fetched_at or _iso_ago(),
        "version": data.get("schema_version"),
    }
    (cache_dir / catalog_remote.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    return raw


@pytest.fixture(autouse=True)
def clear_registry_caches(monkeypatch):
    # Registry-level tests must not depend on the revision or content of the
    # packaged catalog.
    monkeypatch.setattr(model_registry, "_load_builtin_catalog", _builtin_loader)
    model_registry.load_model_catalog.cache_clear()
    model_registry._model_index.cache_clear()
    yield
    model_registry.load_model_catalog.cache_clear()
    model_registry._model_index.cache_clear()


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    target = tmp_path / "catalog-cache"
    monkeypatch.setenv("PYMSS_CATALOG_CACHE_DIR", str(target))
    monkeypatch.delenv("PYMSS_CATALOG_OFFLINE", raising=False)
    monkeypatch.delenv("PYMSS_CATALOG_TTL", raising=False)
    monkeypatch.delenv("PYMSS_CATALOG_URL", raising=False)
    return target


def _catalog_response(status, data=None, raw=None, headers=None, unchanged=False):
    return catalog_remote.CatalogResponse(status, data, raw, headers or {}, unchanged)


def test_fresh_cache_skips_network(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG)

    def fail_fetch(*args, **kwargs):
        raise AssertionError("network must not be touched for a fresh cache")

    monkeypatch.setattr(catalog_remote, "fetch_remote_catalog", fail_fetch)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert [item["name"] for item in data["models"]] == ["cached_model"]
    assert state["source"] == "cache"
    assert state["version"] == 1
    assert state["fetched_at"] is not None


def test_registry_loads_cached_catalog_and_exposes_state(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG)
    monkeypatch.setattr(catalog_remote, "http_request_json", lambda *args, **kwargs: pytest.fail("no network"))

    catalog = model_registry.load_model_catalog()

    assert isinstance(catalog["models"][0], model_registry.ModelEntry)
    assert catalog["models"][0].name == "cached_model"
    assert catalog["catalog_state"]["source"] == "cache"
    assert catalog["catalog_state"]["version"] == 1
    assert model_registry.get_catalog_state() == catalog["catalog_state"]
    assert model_registry.catalog_state() == catalog["catalog_state"]


def test_stale_cache_downloads_remote_catalog_and_updates_cache(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))
    remote_raw = json.dumps(REMOTE_CATALOG).encode("utf-8")
    seen = {}

    def fake_http(url, headers, deadline):
        seen["url"] = url
        seen["headers"] = dict(headers)
        return _catalog_response(200, REMOTE_CATALOG, remote_raw, {"ETag": '"etag-v2"'})

    monkeypatch.setattr(catalog_remote, "http_request_json", fake_http)

    catalog = model_registry.load_model_catalog()

    assert seen["url"] == catalog_remote.CATALOG_URL
    assert catalog["catalog_state"]["source"] == "remote"
    assert catalog["catalog_state"]["version"] == 1
    assert [entry.name for entry in catalog["models"]] == ["remote_model"]

    assert (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes() == remote_raw
    meta = json.loads((cache_dir / catalog_remote.META_FILENAME).read_text(encoding="utf-8"))
    assert meta["sha256"] == hashlib.sha256(remote_raw).hexdigest()
    assert meta["etag"] == '"etag-v2"'
    assert meta["version"] == 1
    assert catalog["catalog_state"]["fetched_at"] == meta["fetched_at"]


def test_stale_cache_not_modified_reuses_cache_and_refreshes_meta(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))
    original_raw = (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes()
    original_meta = json.loads((cache_dir / catalog_remote.META_FILENAME).read_text(encoding="utf-8"))
    seen = {}

    def fake_http(url, headers, deadline):
        seen["headers"] = dict(headers)
        return _catalog_response(304, None, None, {}, unchanged=True)

    monkeypatch.setattr(catalog_remote, "http_request_json", fake_http)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert seen["headers"]["If-None-Match"] == '"etag-v1"'
    assert seen["headers"]["If-Modified-Since"] == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert [item["name"] for item in data["models"]] == ["cached_model"]
    assert state["source"] == "cache"

    refreshed_meta = json.loads((cache_dir / catalog_remote.META_FILENAME).read_text(encoding="utf-8"))
    assert refreshed_meta["fetched_at"] != original_meta["fetched_at"]
    assert refreshed_meta["etag"] == original_meta["etag"]
    assert state["fetched_at"] == refreshed_meta["fetched_at"]
    assert (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes() == original_raw


@pytest.mark.parametrize("error", [urllib.error.URLError("offline"), TimeoutError("slow")])
def test_network_failure_uses_stale_cache_silently(cache_dir, monkeypatch, capsys, error):
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))

    def fail_http(*args, **kwargs):
        raise error

    monkeypatch.setattr(catalog_remote, "http_request_json", fail_http)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert [item["name"] for item in data["models"]] == ["cached_model"]
    assert state["source"] == "cache"
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_offline_env_uses_stale_cache_without_network(cache_dir, monkeypatch):
    monkeypatch.setenv("PYMSS_CATALOG_OFFLINE", "1")
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))

    def fail_fetch(*args, **kwargs):
        raise AssertionError("network must not be touched in offline mode")

    monkeypatch.setattr(catalog_remote, "fetch_remote_catalog", fail_fetch)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert [item["name"] for item in data["models"]] == ["cached_model"]
    assert state["source"] == "cache"


def test_offline_without_cache_uses_builtin(cache_dir, monkeypatch):
    monkeypatch.setenv("PYMSS_CATALOG_OFFLINE", "1")

    def fail_fetch(*args, **kwargs):
        raise AssertionError("network must not be touched in offline mode")

    monkeypatch.setattr(catalog_remote, "fetch_remote_catalog", fail_fetch)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert [item["name"] for item in data["models"]] == ["builtin_model"]
    assert state == {"source": "builtin", "fetched_at": None, "version": 1}


def test_ttl_override_keeps_cache_fresh(cache_dir, monkeypatch):
    monkeypatch.setenv("PYMSS_CATALOG_TTL", "7200")
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(minutes=90))

    def fail_fetch(*args, **kwargs):
        raise AssertionError("90 minute old cache is fresh with a 2 hour TTL")

    monkeypatch.setattr(catalog_remote, "fetch_remote_catalog", fail_fetch)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert state["source"] == "cache"
    assert [item["name"] for item in data["models"]] == ["cached_model"]


def test_ttl_override_expires_cache(cache_dir, monkeypatch):
    monkeypatch.setenv("PYMSS_CATALOG_TTL", "60")
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(minutes=90))
    remote_raw = json.dumps(REMOTE_CATALOG).encode("utf-8")

    def fake_http(url, headers, deadline):
        return _catalog_response(200, REMOTE_CATALOG, remote_raw, {})

    monkeypatch.setattr(catalog_remote, "http_request_json", fake_http)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert state["source"] == "remote"
    assert [item["name"] for item in data["models"]] == ["remote_model"]


@pytest.mark.parametrize("raw", ["abc", "", "0", "-5", "nan", "inf"])
def test_invalid_ttl_values_fall_back_to_default(monkeypatch, raw):
    monkeypatch.setenv("PYMSS_CATALOG_TTL", raw)
    assert catalog_remote._ttl_seconds() == catalog_remote.DEFAULT_TTL_SECONDS


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, b"{not valid json"),
        (200, b'{"schema_version": 1}'),
        (200, b'{"models": "not-a-list"}'),
        (200, b'{"models": ["not-a-model"]}'),
        (404, b""),
        (500, b"server error"),
    ],
)
def test_invalid_remote_payload_does_not_corrupt_cache(cache_dir, monkeypatch, status, body):
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))
    original_raw = (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes()
    original_meta = (cache_dir / catalog_remote.META_FILENAME).read_text(encoding="utf-8")

    def fake_get(url, headers, deadline):
        return catalog_remote.HttpResponse(status, {}, body)

    monkeypatch.setattr(catalog_remote, "_http_get", fake_get)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert [item["name"] for item in data["models"]] == ["cached_model"]
    assert state["source"] == "cache"
    assert (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes() == original_raw
    assert (cache_dir / catalog_remote.META_FILENAME).read_text(encoding="utf-8") == original_meta


def test_cache_write_failure_still_returns_fetched_data(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG, fetched_at=_iso_ago(hours=48))
    remote_raw = json.dumps(REMOTE_CATALOG).encode("utf-8")

    def fake_http(url, headers, deadline):
        return _catalog_response(200, REMOTE_CATALOG, remote_raw, {"ETag": '"etag-v2"'})

    monkeypatch.setattr(catalog_remote, "http_request_json", fake_http)

    def fail_replace(src, dst):
        raise PermissionError("cache directory is read-only")

    monkeypatch.setattr(catalog_remote.os, "replace", fail_replace)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert state["source"] == "remote"
    assert [item["name"] for item in data["models"]] == ["remote_model"]
    # The failed write left the old cache untouched.
    assert (cache_dir / catalog_remote.CATALOG_FILENAME).read_bytes() != remote_raw
    assert [item["name"] for item in json.loads((cache_dir / catalog_remote.CATALOG_FILENAME).read_text())["models"]] == [
        "cached_model"
    ]


def test_registry_cache_clear_reloads_catalog(cache_dir, monkeypatch):
    _write_cache(cache_dir, CACHED_CATALOG)
    assert model_registry.load_model_catalog()["models"][0].name == "cached_model"

    _write_cache(cache_dir, OTHER_CACHED_CATALOG)
    model_registry.load_model_catalog.cache_clear()

    assert model_registry.load_model_catalog()["models"][0].name == "other_cached_model"


def test_expired_deadline_makes_no_request(monkeypatch):
    monkeypatch.setattr(catalog_remote, "_proxy_for", lambda url: None)
    calls = []

    class NoConnection:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("no connection expected")

    monkeypatch.setattr(catalog_remote.http.client, "HTTPSConnection", NoConnection)
    monkeypatch.setattr(catalog_remote.http.client, "HTTPConnection", NoConnection)

    assert catalog_remote._http_get("https://example.invalid/catalog.json", {}, time.monotonic() - 1) is None
    assert calls == []


def _remote_returns(monkeypatch, data):
    raw = json.dumps(data).encode("utf-8")
    calls = []

    def fake_http(url, headers, deadline):
        calls.append(dict(headers))
        return _catalog_response(200, data, raw, {"ETag": '"etag-r"'})

    monkeypatch.setattr(catalog_remote, "http_request_json", fake_http)
    return calls


@pytest.mark.parametrize(
    "field, value",
    [
        ("relpath", "../outside.ckpt"),
        ("relpath", "/abs/model.ckpt"),
        ("relpath", "C:/model.ckpt"),
        ("relpath", r"dir\model.ckpt"),
        ("relpath", "dir//model.ckpt"),
        ("config_relpath", "../outside.yaml"),
        ("auxiliary_relpaths", ["ok.bin", "../outside.bin"]),
    ],
)
def test_catalog_with_unsafe_paths_is_rejected(field, value):
    item = _model("bad_model")
    item[field] = value
    assert not catalog_remote._is_valid_catalog({"schema_version": 1, "models": [item]})


def test_unsafe_remote_catalog_falls_back_to_builtin(cache_dir, monkeypatch):
    item = _model("bad_model")
    item["relpath"] = "../../escape.ckpt"
    raw = json.dumps({"schema_version": 1, "models": [item]}).encode("utf-8")
    monkeypatch.setattr(catalog_remote, "_http_get", lambda *args: catalog_remote.HttpResponse(200, {}, raw))

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert state["source"] == "builtin"
    assert [entry["name"] for entry in data["models"]] == ["builtin_model"]
    assert not (cache_dir / catalog_remote.CATALOG_FILENAME).exists()


def test_remote_older_than_builtin_is_cached_but_not_used(cache_dir, monkeypatch):
    builtin = {**BUILTIN_CATALOG, "updated_at": "2026-12-01T00:00:00+00:00"}
    remote = {**REMOTE_CATALOG, "updated_at": "2026-11-01T00:00:00+00:00"}
    calls = _remote_returns(monkeypatch, remote)

    data, state = catalog_remote.resolve_catalog(lambda: copy.deepcopy(builtin))
    assert state["source"] == "builtin"
    assert [entry["name"] for entry in data["models"]] == ["builtin_model"]
    assert (cache_dir / catalog_remote.CATALOG_FILENAME).exists()

    data, state = catalog_remote.resolve_catalog(lambda: copy.deepcopy(builtin))
    assert state["source"] == "builtin"
    assert len(calls) == 1


@pytest.mark.parametrize("remote_revision, expected", [
    (None, "builtin_model"),
    ("2026-12-01T00:00:00Z", "remote_model"),
    ("2026-12-02T00:00:00+00:00", "remote_model"),
])
def test_remote_revision_is_compared_with_builtin(cache_dir, monkeypatch, remote_revision, expected):
    builtin = {**BUILTIN_CATALOG, "updated_at": "2026-12-01T00:00:00+00:00"}
    remote = dict(REMOTE_CATALOG)
    if remote_revision is not None:
        remote["updated_at"] = remote_revision
    _remote_returns(monkeypatch, remote)

    data, _ = catalog_remote.resolve_catalog(lambda: copy.deepcopy(builtin))

    assert [entry["name"] for entry in data["models"]] == [expected]


def test_builtin_without_revision_accepts_remote(cache_dir, monkeypatch):
    _remote_returns(monkeypatch, REMOTE_CATALOG)

    data, state = catalog_remote.resolve_catalog(_builtin_loader)

    assert state["source"] == "remote"
    assert [entry["name"] for entry in data["models"]] == ["remote_model"]


def test_unknown_model_types_are_marked_unsupported(cache_dir, monkeypatch):
    future = {**_model("future_model"), "model_type": "future_arch"}
    _remote_returns(monkeypatch, {"schema_version": 1, "models": [_model("remote_model"), future]})

    data, _ = catalog_remote.resolve_catalog(_builtin_loader)
    by_name = {entry["name"]: entry for entry in data["models"]}
    assert by_name["remote_model"]["supported"] is True
    assert by_name["future_model"]["supported"] is False
    assert by_name["future_model"]["unsupported_reason"] == catalog_remote.NEWER_VERSION_REASON

    data, _ = catalog_remote.resolve_catalog(_builtin_loader, supported_model_types={"future_arch"})
    by_name = {entry["name"]: entry for entry in data["models"]}
    assert by_name["remote_model"]["supported"] is False
    assert by_name["future_model"]["supported"] is True


def test_registry_marks_model_types_outside_known_set(cache_dir, monkeypatch):
    remote = {"schema_version": 1, "models": [{**_model("remote_model"), "model_type": "bs_roformer"},
                                              {**_model("future_model"), "model_type": "future_arch"}]}
    _remote_returns(monkeypatch, remote)

    catalog = model_registry.load_model_catalog()
    support = {entry.name: entry.supported for entry in catalog["models"]}

    assert support == {"remote_model": True, "future_model": False}
