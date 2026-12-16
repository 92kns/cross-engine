"""Shared CLI validation and backend errors."""

import argparse
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

VERSION = "0.3.0"
DEFAULT_ENGINES = ("gecko", "blink", "webkit")
ENGINES = (*DEFAULT_ENGINES, "chromium")
REPOS = {
    "gecko": "mozilla-firefox/firefox",
    "webkit": "WebKit/WebKit",
    "blink": "chromium/chromium",
    "chromium": "chromium/chromium",
}
MODES = (
    "bugs",
    "timeline",
    "owners",
    "diff",
    "interop",
    "perf",
    "defs",
    "find",
    "flag",
    "news",
    "history",
    "idl",
    "spec",
    "wpt",
    "brief",
)
ONLINE_ONLY = {"interop", "timeline", "bugs", "history"}


_fallback = threading.local()


def record_fallback(message: str) -> None:
    notes = _fallback.__dict__.setdefault("items", [])
    if message not in notes:
        notes.append(message)


def take_fallback_notes() -> list[str]:
    """Drain mirror diagnostics in the thread that executed the request."""
    return _fallback.__dict__.pop("items", [])


def github_token() -> str | None:
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


_partial = ContextVar[list[str] | None]("partial", default=None)


@contextmanager
def capture_partial():
    reasons = []
    token = _partial.set(reasons)
    try:
        yield reasons
    finally:
        _partial.reset(token)


def mark_partial(reason: str) -> None:
    reasons = _partial.get()
    if reasons is not None and reason not in reasons:
        reasons.append(reason)


@dataclass
class Diagnostics:
    backend: str
    fallback: bool = False
    index_last_fetched: str | None = None


_diagnostics = ContextVar[Diagnostics | None]("diagnostics", default=None)


@contextmanager
def capture_diagnostics(backend: str) -> Iterator[Diagnostics]:
    """Collect routing and freshness for one probe, including failed requests."""
    diagnostics = Diagnostics(backend)
    token = _diagnostics.set(diagnostics)
    try:
        yield diagnostics
    finally:
        _diagnostics.reset(token)


def record_backend(backend: str, *, fallback: bool) -> None:
    if diagnostics := _diagnostics.get():
        diagnostics.backend = backend
        diagnostics.fallback = fallback


def record_index_fetch(timestamp: str) -> None:
    if diagnostics := _diagnostics.get():
        diagnostics.index_last_fetched = timestamp


class RemoteFileNotFound(RuntimeError):
    """The source host returned a 404 for a requested file."""


def positive_limit(value: str) -> int:
    limit = int(value)
    if limit < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return limit
