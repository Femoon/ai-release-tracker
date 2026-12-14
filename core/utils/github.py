"""Conditional GETs for public release sources. Never use stale data on failure."""

from collections import OrderedDict
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

import requests

from core.atomic import atomic_write
from core.utils.http import http_get

CACHE_DIR = Path(__file__).resolve().parents[2] / "output" / "github_cache"

MAX_CACHE_BYTES = 64 * 1024 * 1024

_MEM_LOCK = threading.Lock()
# Maps (cache_dir, digest) -> (mtime_ns, size, etag, last_modified, encoding, fetched_at, body)
_MEM_CACHE: OrderedDict[
    tuple[str, str],
    tuple[int, int, str | None, str | None, str | None, float | None, bytes],
] = OrderedDict()
_MEM_BYTES = 0


def clear_memory_cache() -> None:
    """Clear the in-process ETag/Last-Modified body cache."""
    global _MEM_BYTES
    with _MEM_LOCK:
        _MEM_CACHE.clear()
        _MEM_BYTES = 0


def _mem_get(path: Path) -> tuple[str | None, str | None, str | None, float | None, bytes] | None:
    cache_key = (str(path.parent), path.name)
    with _MEM_LOCK:
        entry = _MEM_CACHE.get(cache_key)
    if entry is None:
        return None
    cached_mtime, cached_size, etag, last_modified, encoding, fetched_at, body = entry
    try:
        stat = path.stat()
    except OSError:
        _mem_delete(path)
        return None
    if stat.st_mtime_ns != cached_mtime or stat.st_size != cached_size:
        _mem_delete(path)
        return None
    with _MEM_LOCK:
        if cache_key in _MEM_CACHE:
            _MEM_CACHE.move_to_end(cache_key)
    return etag, last_modified, encoding, fetched_at, body


def _mem_put(
    path: Path,
    etag: str | None,
    last_modified: str | None,
    encoding: str | None,
    fetched_at: float | None,
    body: bytes,
    *,
    stat_result: os.stat_result | None = None,
) -> None:
    global _MEM_BYTES
    if len(body) >= MAX_CACHE_BYTES:
        return
    if stat_result is None:
        try:
            stat_result = path.stat()
        except OSError:
            return
    cache_key = (str(path.parent), path.name)
    with _MEM_LOCK:
        old = _MEM_CACHE.pop(cache_key, None)
        if old is not None:
            _MEM_BYTES -= len(old[6])
        _MEM_CACHE[cache_key] = (
            stat_result.st_mtime_ns,
            stat_result.st_size,
            etag,
            last_modified,
            encoding,
            fetched_at,
            body,
        )
        _MEM_BYTES += len(body)
        while _MEM_BYTES > MAX_CACHE_BYTES and _MEM_CACHE:
            _, evicted = _MEM_CACHE.popitem(last=False)
            _MEM_BYTES -= len(evicted[6])


def _mem_delete(path: Path) -> None:
    global _MEM_BYTES
    cache_key = (str(path.parent), path.name)
    with _MEM_LOCK:
        old = _MEM_CACHE.pop(cache_key, None)
        if old is not None:
            _MEM_BYTES -= len(old[6])


def _trim_cache():
    """Bound old tag/page entries. Concurrent eviction only costs a cache miss."""
    entries = []
    for path in CACHE_DIR.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", path.name):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime_ns, path, stat.st_size))
    total = sum(size for _, _, size in entries)
    if total > MAX_CACHE_BYTES:
        for _, path, size in sorted(entries):
            path.unlink(missing_ok=True)
            _mem_delete(path)
            total -= size
            if total <= MAX_CACHE_BYTES:
                break


def _load(path: Path):
    mem_hit = _mem_get(path)
    if mem_hit is not None:
        return mem_hit
    try:
        # Read bytes and fstat the exact descriptor to avoid filename races.
        with open(path, "rb") as handle:
            stat_result = os.fstat(handle.fileno())
            raw = handle.read()
        checksum, data = raw.split(b"\n", 1)
        if hashlib.sha256(data).hexdigest().encode() != checksum:
            return None
        meta, body = data.split(b"\n", 1)
        parsed = json.loads(meta)
        if len(parsed) == 2:
            etag, encoding = parsed
            last_modified, fetched_at = None, None
        elif len(parsed) == 3:
            etag, encoding, last_modified = parsed
            fetched_at = None
        else:
            etag, encoding, last_modified, fetched_at = parsed[:4]
        _mem_put(
            path,
            etag,
            last_modified,
            encoding,
            fetched_at,
            body,
            stat_result=stat_result,
        )
        return etag, last_modified, encoding, fetched_at, body
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        print("GitHub 缓存不可读，重新获取")
        return None


def github_get(
    url,
    *,
    prefer_last_modified: bool = False,
    max_age_seconds: float | None = None,
    **kwargs,
):
    # Only scheduled workers share the cache. Manual runs always fetch fresh data.
    if not os.getenv("_TRACKER_RUN_DIR"):
        return http_get(url, **kwargs)

    headers = dict(kwargs.get("headers", {}))
    # Include pagination, representation and authentication scope in the key.
    # Only its digest is persisted, never the headers or credentials.
    key = json.dumps([url, kwargs.get("params"), headers], sort_keys=True)
    path = CACHE_DIR / hashlib.sha256(key.encode()).hexdigest()
    cached = _load(path)
    expired = False
    if cached and max_age_seconds is not None:
        cached_fetched_at = cached[3]
        now = time.time()
        expired = (
            cached_fetched_at is None
            or (now - cached_fetched_at) >= max_age_seconds
            or cached_fetched_at > now + 60.0
        )

    sent_validator = False
    if cached and not expired:
        cached_etag, cached_last_modified, _, _, _ = cached
        if prefer_last_modified and cached_last_modified:
            headers["If-Modified-Since"] = cached_last_modified
            kwargs["headers"] = headers
            sent_validator = True
        elif cached_etag:
            headers["If-None-Match"] = cached_etag
            kwargs["headers"] = headers
            sent_validator = True
        elif cached_last_modified:
            headers["If-Modified-Since"] = cached_last_modified
            kwargs["headers"] = headers
            sent_validator = True

    start = time.monotonic()
    try:
        response = http_get(url, **kwargs)
    except requests.RequestException as exc:
        print(f"GitHub {type(exc).__name__} elapsed={time.monotonic()-start:.3f}s")
        raise
    status = response.status_code
    print(f"GitHub HTTP {status} bytes={len(response.content)} elapsed={time.monotonic()-start:.3f}s")
    if status == 304:
        if not cached or not sent_validator:
            raise requests.RequestException("GitHub returned 304 without a valid conditional request")
        # Only the transport layer sees 304. All validation, comparison and
        # retries (including failed deliveries) run on the original body.
        response.status_code = 200
        response.reason = "OK"
        response.encoding = cached[2]
        response._content = cached[4]
    elif status == 200:
        etag = response.headers.get("ETag")
        last_modified = response.headers.get("Last-Modified")
        fetched_at = time.time()
        try:
            cacheable = "no-store" not in response.headers.get("Cache-Control", "").lower()
            if (etag or last_modified) and cacheable and 0 < len(response.content) < MAX_CACHE_BYTES:
                meta = json.dumps([etag, response.encoding, last_modified, fetched_at]).encode()
                data = meta + b"\n" + response.content
                checksum = hashlib.sha256(data).hexdigest().encode()
                atomic_write(path, checksum + b"\n" + data, durable=False)
                _mem_put(path, etag, last_modified, response.encoding, fetched_at, response.content)
                _trim_cache()
            elif cached:
                path.unlink(missing_ok=True)
                _mem_delete(path)
        except OSError as exc:
            print(f"GitHub 缓存更新失败，继续使用本次响应: {exc}")
    return response
