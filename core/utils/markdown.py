"""Lazily constructed, thread-local MarkdownIt parser."""

from __future__ import annotations

import threading

_THREAD_LOCAL = threading.local()


def get_markdown():
    """Return a per-thread MarkdownIt instance without importing it at startup."""
    parser = getattr(_THREAD_LOCAL, "parser", None)
    if parser is None:
        from markdown_it import MarkdownIt

        parser = MarkdownIt()
        _THREAD_LOCAL.parser = parser
    return parser
