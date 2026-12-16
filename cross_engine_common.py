"""Shared CLI validation and backend errors."""

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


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
