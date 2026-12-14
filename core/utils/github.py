"""Conditional GETs for public release sources. Never use stale data on failure."""

import hashlib
import json
import os
import re
import time
from pathlib import Path

import requests

from core.atomic import atomic_write

CACHE_DIR = Path(__file__).resolve().parents[2] / "output" / "github_cache"

MAX_CACHE_BYTES = 64 * 1024 * 1024


def _trim_cache():
    """Bound old tag/page entries. Concurrent eviction only costs a cache miss."""
    entries = []
    for path in CACHE_DIR.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", path.name):
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        entries.append((stat.st_mtime_ns, path, stat.st_size))
    total = sum(size for _, _, size in entries)
    if total > MAX_CACHE_BYTES:
        for _, path, size in sorted(entries):
            path.unlink(missing_ok=True)
            total -= size
            if total <= MAX_CACHE_BYTES:
                break


def _load(path):
    try:
        # Bind the validator and the original response bytes together.
        checksum, data = path.read_bytes().split(b"\n", 1)
        if hashlib.sha256(data).hexdigest().encode() != checksum:
            return None
        meta, body = data.split(b"\n", 1)
        etag, encoding = json.loads(meta)
        return etag, encoding, body
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        print("GitHub 缓存不可读，重新获取")
        return None


def github_get(url, **kwargs):
    # Only scheduled workers share the cache. Manual runs always fetch fresh data.
    if not os.getenv("_TRACKER_RUN_DIR"):
        return requests.get(url, **kwargs)

    headers = dict(kwargs.get("headers", {}))
    # Include pagination, representation and authentication scope in the key.
    # Only its digest is persisted, never the headers or credentials.
    key = json.dumps([url, kwargs.get("params"), headers], sort_keys=True)
    path = CACHE_DIR / hashlib.sha256(key.encode()).hexdigest()
    cached = _load(path)
    if cached:
        headers["If-None-Match"] = cached[0]
        kwargs["headers"] = headers

    start = time.monotonic()
    try:
        response = requests.get(url, **kwargs)
    except requests.RequestException as exc:
        print(f"GitHub {type(exc).__name__} elapsed={time.monotonic()-start:.3f}s")
        raise
    status = response.status_code
    print(f"GitHub HTTP {status} bytes={len(response.content)} elapsed={time.monotonic()-start:.3f}s")
    if status == 304:
        if not cached:
            raise requests.RequestException("GitHub returned 304 without a cached body")
        # Only the transport layer sees 304. All validation, comparison and
        # retries (including failed deliveries) run on the original body.
        response.status_code = 200
        response.reason = "OK"
        response.encoding = cached[1]
        response._content = cached[2]
    elif status == 200:
        etag = response.headers.get("ETag")
        try:
            cacheable = "no-store" not in response.headers.get("Cache-Control", "").lower()
            if etag and cacheable and 0 < len(response.content) < MAX_CACHE_BYTES:
                meta = json.dumps([etag, response.encoding]).encode()
                data = meta + b"\n" + response.content
                checksum = hashlib.sha256(data).hexdigest().encode()
                atomic_write(path, checksum + b"\n" + data, durable=False)
                _trim_cache()
            elif cached:
                path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"GitHub 缓存更新失败，继续使用本次响应: {exc}")
    return response
