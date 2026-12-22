"""Shared CLI validation and backend errors."""

import argparse
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum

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


class PublicNote(StrEnum):
    """Constant diagnostics safe for MCP. Dynamic provider details stay in the CLI."""

    LOCAL = "local working tree"
    LOCAL_DEFS = "local definitions are pattern matches"
    IDL_SEARCH = "Partial IDL search"
    IDL_COVERAGE = "Partial IDL coverage"
    SPEC_COVERAGE = "Partial specification coverage"
    SPEC_UNAVAILABLE = "Specification lookup unavailable"
    OWNERS_PARTIAL = "Partial ownership evidence"
    NO_OWNER = "No applicable owner or reviewer rule found"
    SOURCEGRAPH_PARTIAL = "Sourcegraph returned incomplete results"
    APPROXIMATE = (
        "symbol:, usage:, class: and function: are regex approximations on Sourcegraph"
    )
    SAMPLED = "Search sampled or incomplete. Empty categories are inconclusive."
    WPT_LOCAL = "Checked top-level expectations and the generic baseline only"
    TIMELINE = "Commit mentions and claims do not establish introduction or rollout."
    GITHUB_PARTIAL = "GitHub returned incomplete commit results"
    SEARCHFOX_PARTIAL = "searchfox timed out, results may be partial"
    FIND_PARTIAL = "searchfox timed out, filename results may be partial"
    HISTORY_PARTIAL = "History interrupted after a partial page set"


_fallback = threading.local()


def record_fallback(message: str) -> None:
    notes = _fallback.__dict__.setdefault("items", [])
    if message not in notes:
        notes.append(message)


def take_fallback_notes() -> list[str]:
    """Drain backend notes in the thread that executed the request."""
    return _fallback.__dict__.pop("items", [])


def github_token() -> str | None:
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


def github_incomplete(data: dict) -> bool:
    """A first search page cannot be empty when GitHub reports matches."""
    return bool(data.get("incomplete_results")) or (
        data.get("items") == [] and int(data.get("total_count", 0)) > 0
    )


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
