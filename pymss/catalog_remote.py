"""Remote incremental updates for the packaged model catalog.

The packaged ``model_catalog.json`` is always available, but long-lived
installations can pick up catalog updates without reinstalling the package.
Resolution order at startup is:

1. a fresh local cache (no network),
2. a conditional download of the remote catalog (``remote``),
3. a stale local cache,
4. the packaged catalog (``builtin``).

Every network and cache failure degrades silently. Startup must never block on
errors or surface them to users.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

LOGGER = logging.getLogger(__name__)

MS_REPO = "pymss-project/pymss-models"
MS_BASE_URL = f"https://www.modelscope.cn/models/{MS_REPO}/resolve/master"
CATALOG_URL = f"{MS_BASE_URL}/catalog.json"

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "pymss"
CATALOG_FILENAME = "catalog.json"
META_FILENAME = "catalog.meta.json"
# Top-level ISO-8601 timestamp of the catalog content; orders downloaded
# catalogs against the packaged one.
REVISION_KEY = "updated_at"
NEWER_VERSION_REASON = "This model requires a newer version of pymss."

DEFAULT_TTL_SECONDS = 86400.0
CONNECT_TIMEOUT_SECONDS = 3.0
READ_TIMEOUT_SECONDS = 5.0
STARTUP_DEADLINE_SECONDS = 8.0
MAX_REDIRECTS = 3
_BODY_CHUNK = 64 * 1024
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_TRUTHY = {"1", "true", "yes", "on"}
_USER_AGENT = "pymss"


@dataclass(frozen=True)
class HttpResponse:
    """A minimal HTTP response captured by the transport layer."""

    status: int
    headers: dict
    body: bytes


@dataclass(frozen=True)
class CatalogResponse:
    """Parsed result of requesting the remote catalog."""

    status: int
    data: dict | None
    raw: bytes | None
    headers: dict
    unchanged: bool


@dataclass(frozen=True)
class CacheEntry:
    """A validated local cache entry and its sidecar metadata."""

    data: dict
    raw: bytes
    meta: dict


def _catalog_url() -> str:
    value = os.environ.get("PYMSS_CATALOG_URL")
    return value.strip() if value and value.strip() else CATALOG_URL


def _cache_dir() -> Path:
    value = os.environ.get("PYMSS_CATALOG_CACHE_DIR")
    if value and value.strip():
        return Path(value).expanduser()
    return DEFAULT_CACHE_DIR


def _ttl_seconds() -> float:
    raw = os.environ.get("PYMSS_CATALOG_TTL")
    if raw is None:
        return DEFAULT_TTL_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TTL_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TTL_SECONDS
    return value


def _offline() -> bool:
    return os.environ.get("PYMSS_CATALOG_OFFLINE", "").strip().lower() in _TRUTHY


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _header(headers, name):
    if not headers:
        return None
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return value
    return None


def _is_valid_catalog(data) -> bool:
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return False
    # ModelEntry needs a name and relpath for every item; reject payloads that
    # would raise later while building registry entries. Relative paths decide
    # where downloads are written, so any unsafe path rejects the whole catalog.
    return all(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and _is_safe_relpath(item.get("relpath"))
        and _is_safe_relpath(item.get("config_relpath", ""), allow_empty=True)
        and isinstance(item.get("auxiliary_relpaths", []), list)
        and all(_is_safe_relpath(path) for path in item.get("auxiliary_relpaths", []))
        for item in data["models"]
    )


def _is_safe_relpath(value, allow_empty: bool = False) -> bool:
    """Accept only plain forward-slash paths that stay inside the model root."""
    if not isinstance(value, str):
        return False
    if not value:
        return allow_empty
    if "\\" in value or ":" in value or value.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _proxy_for(url: str) -> str | None:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    for entry in no_proxy.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return None
        name = entry.lstrip(".").split(":")[0]
        if host == name or host.endswith("." + name):
            return None
    for key in (f"{parts.scheme}_proxy", f"{parts.scheme.upper()}_PROXY"):
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()
    return None


def _http_get(url: str, headers: dict, deadline: float) -> HttpResponse | None:
    """Perform one GET, including redirects, within the absolute deadline.

    ``deadline`` is a :func:`time.monotonic` value. Direct connections use a
    3 second connect timeout and a 5 second read timeout. Proxy users fall back
    to :mod:`urllib` with the remaining budget. Network failures return
    ``None``; they never raise.
    """

    try:
        if _proxy_for(url) is not None:
            return _urllib_get(url, headers, deadline)
        return _direct_get(url, headers, deadline)
    except Exception as exc:  # noqa: BLE001 - startup must never fail on network
        LOGGER.debug("catalog request failed: %s", exc)
        return None


def _urllib_get(url: str, headers: dict, deadline: float) -> HttpResponse | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=max(0.1, remaining)) as response:  # noqa: S310
            return HttpResponse(
                response.status,
                {str(k).lower(): v for k, v in response.headers.items()},
                response.read(),
            )
    except urllib.error.HTTPError as error:
        try:
            body = error.read() or b""
        except Exception:  # noqa: BLE001
            body = b""
        try:
            error.close()
        except Exception:  # noqa: BLE001
            pass
        response_headers = error.headers.items() if error.headers is not None else ()
        return HttpResponse(error.code, {str(k).lower(): v for k, v in response_headers}, body)


def _direct_get(url: str, headers: dict, deadline: float) -> HttpResponse | None:
    redirects = 0
    current = url
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        parts = urllib.parse.urlsplit(current)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
        connect_timeout = min(CONNECT_TIMEOUT_SECONDS, remaining)
        read_timeout = min(READ_TIMEOUT_SECONDS, remaining)
        connection_class = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        connection = connection_class(parts.hostname, parts.port, timeout=connect_timeout)
        try:
            connection.request("GET", path, headers=headers)
            if connection.sock is not None:
                connection.sock.settimeout(read_timeout)
            response = connection.getresponse()
            response_headers = {str(k).lower(): v for k, v in response.getheaders()}
            if response.status in _REDIRECT_STATUSES and redirects < MAX_REDIRECTS:
                location = response.getheader("Location")
                if location:
                    redirects += 1
                    current = urllib.parse.urljoin(current, location)
                    continue
            if response.status != 200:
                return HttpResponse(response.status, response_headers, b"")
            chunks = []
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("catalog download exceeded its deadline")
                if connection.sock is not None:
                    connection.sock.settimeout(min(READ_TIMEOUT_SECONDS, remaining))
                chunk = response.read(_BODY_CHUNK)
                if not chunk:
                    break
                chunks.append(chunk)
            return HttpResponse(response.status, response_headers, b"".join(chunks))
        finally:
            connection.close()


def http_request_json(url: str, headers: dict, deadline: float) -> CatalogResponse | None:
    """Request a JSON catalog and validate its shape.

    Returns a :class:`CatalogResponse` for ``200`` and ``304`` responses, and
    ``None`` for every other status, transport failure, or invalid payload.
    """

    response = _http_get(url, headers, deadline)
    if response is None:
        return None
    if response.status == 304:
        return CatalogResponse(304, None, None, response.headers, True)
    if response.status != 200:
        return None
    try:
        data = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not _is_valid_catalog(data):
        return None
    return CatalogResponse(200, data, response.body, response.headers, False)


def fetch_remote_catalog(meta: dict | None, deadline: float) -> CatalogResponse | None:
    """Fetch the remote catalog, adding conditional headers when available."""

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    if isinstance(meta, dict):
        etag = meta.get("etag")
        last_modified = meta.get("last_modified")
        if etag:
            headers["If-None-Match"] = str(etag)
        if last_modified:
            headers["If-Modified-Since"] = str(last_modified)
    return http_request_json(_catalog_url(), headers, deadline)


def _cache_age_seconds(entry: CacheEntry, cache_dir: Path) -> float:
    fetched_at = _parse_iso(entry.meta.get("fetched_at"))
    if fetched_at is None:
        try:
            fetched_at = datetime.fromtimestamp((cache_dir / CATALOG_FILENAME).stat().st_mtime, tz=timezone.utc)
        except OSError:
            return math.inf
    return max(0.0, (datetime.now(timezone.utc) - fetched_at).total_seconds())


def _is_fresh(entry: CacheEntry, cache_dir: Path, ttl: float) -> bool:
    return _cache_age_seconds(entry, cache_dir) < ttl


def _load_cache(cache_dir: Path) -> CacheEntry | None:
    catalog_path = cache_dir / CATALOG_FILENAME
    try:
        raw = catalog_path.read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not _is_valid_catalog(data):
        return None
    meta: dict = {}
    try:
        loaded = json.loads((cache_dir / META_FILENAME).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            meta = loaded
    except (OSError, ValueError):
        pass
    return CacheEntry(data=data, raw=raw, meta=meta)


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _write_cache(cache_dir: Path, raw: bytes, meta: dict) -> None:
    """Persist the raw catalog and sidecar metadata atomically.

    Cache IO failures (read-only cache directories, full disks, ...) are
    swallowed; the caller still gets the freshly fetched data.
    """

    try:
        _atomic_write(cache_dir / CATALOG_FILENAME, raw)
        _atomic_write(
            cache_dir / META_FILENAME,
            json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except Exception as exc:  # noqa: BLE001 - cache failures are non-fatal
        LOGGER.debug("catalog cache write failed: %s", exc)


def _refresh_meta(cache_dir: Path, meta: dict | None) -> dict:
    refreshed = dict(meta or {})
    refreshed.setdefault("url", _catalog_url())
    refreshed["fetched_at"] = _now_iso()
    try:
        _atomic_write(
            cache_dir / META_FILENAME,
            json.dumps(refreshed, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except Exception as exc:  # noqa: BLE001 - cache failures are non-fatal
        LOGGER.debug("catalog cache metadata refresh failed: %s", exc)
    return refreshed


def _build_meta(url: str, raw: bytes, data: dict, headers: dict) -> dict:
    return {
        "url": url,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "etag": _header(headers, "etag"),
        "last_modified": _header(headers, "last-modified"),
        "fetched_at": _now_iso(),
        "version": data.get("schema_version"),
    }


def _state(source: str, meta: dict | None, data: dict) -> dict:
    return {
        "source": source,
        "fetched_at": meta.get("fetched_at") if isinstance(meta, dict) else None,
        "version": data.get("schema_version") if isinstance(data, dict) else None,
    }


def _is_older_than(data: dict, builtin: dict) -> bool:
    """Whether ``data`` predates the packaged catalog by ``updated_at``.

    A packaged catalog without a revision accepts any downloaded catalog; a
    downloaded catalog without one never replaces a revisioned package.
    """
    builtin_revision = _parse_iso(builtin.get(REVISION_KEY))
    if builtin_revision is None:
        return False
    revision = _parse_iso(data.get(REVISION_KEY))
    return revision is None or revision < builtin_revision


def _mark_unknown_model_types(data: dict, supported_model_types: frozenset) -> dict:
    """Flag entries whose ``model_type`` this installation cannot run."""
    models = [
        {**item, "supported": False, "unsupported_reason": NEWER_VERSION_REASON}
        if item.get("supported", True) and item.get("model_type") not in supported_model_types
        else item
        for item in data["models"]
    ]
    return {**data, "models": models}


def resolve_catalog(builtin_loader, supported_model_types=None):
    """Resolve the catalog used by this process.

    Downloaded catalogs (remote or cached) are used only when they are not
    older than the packaged catalog. Their entries with a ``model_type``
    outside ``supported_model_types`` are reported as unsupported.

    Args:
        builtin_loader: Zero-argument callable returning the packaged catalog
            dictionary.
        supported_model_types: Model types this installation can run. Defaults
            to the model types present in the packaged catalog.

    Returns:
        tuple[dict, dict]: The resolved catalog data and a ``catalog_state``
        mapping with ``source``, ``fetched_at``, and ``version``.
    """

    cache_dir = _cache_dir()
    ttl = _ttl_seconds()
    url = _catalog_url()
    builtin = builtin_loader()
    if supported_model_types is None:
        supported_model_types = {item.get("model_type") for item in builtin["models"]}
    supported_model_types = frozenset(supported_model_types)

    def adopt(data: dict, source: str, meta: dict | None):
        # A downloaded catalog older than the package is still cached, so its
        # conditional headers and TTL keep avoiding redundant downloads.
        if _is_older_than(data, builtin):
            return builtin, _state("builtin", None, builtin)
        return _mark_unknown_model_types(data, supported_model_types), _state(source, meta, data)

    cached = _load_cache(cache_dir)
    if cached is not None and cached.meta.get("url") and cached.meta.get("url") != url:
        # The cache belongs to a different configured source.
        cached = None

    if cached is not None and _is_fresh(cached, cache_dir, ttl):
        return adopt(cached.data, "cache", cached.meta)

    if not _offline():
        deadline = time.monotonic() + STARTUP_DEADLINE_SECONDS
        result = None
        try:
            result = fetch_remote_catalog(cached.meta if cached is not None else None, deadline)
        except Exception as exc:  # noqa: BLE001 - network failures are non-fatal
            LOGGER.debug("catalog fetch failed: %s", exc)
        if result is not None:
            if result.unchanged and cached is not None:
                refreshed = _refresh_meta(cache_dir, cached.meta)
                return adopt(cached.data, "cache", refreshed)
            if result.status == 200 and result.data is not None:
                raw = result.raw
                if raw is None:
                    raw = json.dumps(result.data, ensure_ascii=False).encode("utf-8")
                meta = _build_meta(url, raw, result.data, result.headers)
                _write_cache(cache_dir, raw, meta)
                return adopt(result.data, "remote", meta)

    if cached is not None:
        return adopt(cached.data, "cache", cached.meta)
    return builtin, _state("builtin", None, builtin)
