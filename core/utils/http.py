"""Shared pooled HTTP helpers with transparent compatibility for test mocks."""

from __future__ import annotations

import threading

import requests
from requests.adapters import HTTPAdapter

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post

_POOL_LOCK = threading.Lock()
_ADAPTER: HTTPAdapter | None = None
_THREAD_LOCAL = threading.local()


def _shared_adapter() -> HTTPAdapter:
    global _ADAPTER
    if _ADAPTER is None:
        with _POOL_LOCK:
            if _ADAPTER is None:
                _ADAPTER = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    return _ADAPTER


def get_session() -> requests.Session:
    """Return a thread-local Session backed by a process-wide connection pool."""
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        adapter = _shared_adapter()
        session = requests.Session()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _THREAD_LOCAL.session = session
    return session


def reset_sessions() -> None:
    """Close and clear pooled adapters (useful in tests or graceful shutdown)."""
    global _ADAPTER
    with _POOL_LOCK:
        if _ADAPTER is not None:
            _ADAPTER.close()
            _ADAPTER = None
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is not None:
        _THREAD_LOCAL.session = None


def http_get(url: str, **kwargs) -> requests.Response:
    """Perform a pooled GET unless tests have patched requests.get."""
    if requests.get is not _ORIG_REQUESTS_GET:
        return requests.get(url, **kwargs)
    return get_session().get(url, **kwargs)


def http_post(url: str, **kwargs) -> requests.Response:
    """Perform a pooled POST unless tests have patched requests.post."""
    if requests.post is not _ORIG_REQUESTS_POST:
        return requests.post(url, **kwargs)
    return get_session().post(url, **kwargs)
