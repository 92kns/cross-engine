"""Shared result types, backend contract and independent engine execution."""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Protocol

from cross_engine_common import capture_partial, take_fallback_notes

SCHEMA_VERSION = 1
BACKEND_ERRORS = (
    RuntimeError,
    ValueError,
    OSError,
    HTTPException,
    KeyError,
    TypeError,
    AttributeError,
    IndexError,
    OverflowError,
)
DOC_BUILD = re.compile(
    r"\.(md|rst)$|(^|/)docs?/|(^|/)(BUILD\.gn|moz\.build|CMakeLists\.txt)$"
    r"|\.(gni|configure|xcconfig|cmake|mozbuild)$"
)


@dataclass
class Row:
    engine: str
    path: str
    line: int  # 0 for file-name matches
    text: str
    url: str
    source: str
    kind: str | None = None
    vendored: bool = False
    extra: dict | None = None  # mode-specific fields, e.g. a flag's status

    def as_dict(self) -> dict:
        d = {
            "engine": self.engine,
            "path": self.path,
            "line": self.line,
            "text": self.text,
            "url": self.url,
            "source": self.source,
        }
        if self.kind:
            d["kind"] = self.kind
        if self.extra:
            d.update(self.extra)
        return d

    def location(self) -> str:
        return f"{self.path}:{self.line}" if self.line else self.path


@dataclass
class EngineResult:
    engine: str
    rows: list[Row] = field(default_factory=list)
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    summary: str = ""  # one-line verdict, e.g. for --wpt
    start: list[str] = field(default_factory=list)  # docs/build hits (search)
    data: dict = field(default_factory=dict)  # mode-specific, e.g. IDL members

    @property
    def complete(self) -> bool:
        """Provider coverage is independent of display notes and row limits."""
        return (
            self.error is None
            and not self.data.get("partial")
            and not self.data.get("spec_partial")
        )

    def incomplete(self, reason: str) -> None:
        self.data["partial"] = True
        if reason not in self.notes:
            self.notes.append(reason)


def guarded(engine: str, job: Callable[[], EngineResult]) -> EngineResult:
    """Contain provider faults at the worker boundary, including nested calls."""
    try:
        with capture_partial() as reasons:
            result = job()
        for reason in reasons:
            result.incomplete(reason)
        return result
    except TimeoutError:
        return EngineResult(engine, error="timed out")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        return EngineResult(
            engine, error=f"invalid provider response ({type(exc).__name__})"
        )
    except BACKEND_ERRORS as exc:
        return EngineResult(engine, error=str(exc) or type(exc).__name__)
    except Exception as exc:
        return EngineResult(
            engine, error=f"unexpected backend failure ({type(exc).__name__})"
        )


@dataclass(frozen=True)
class Query:
    text: str
    mode: str  # "term", "phrase" or "regex"
    case: bool = False
    portable: bool = False  # internally generated, ripgrep-compatible pattern


class Backend(Protocol):
    """An engine bound to one request's search scope. File paths are repo-relative."""

    @property
    def engine(self) -> str: ...
    @property
    def path(self) -> str: ...
    @property
    def user_path(self) -> str | None: ...
    @property
    def capabilities(self) -> frozenset[str]: ...
    def scoped(self, path: str) -> "Backend": ...
    def search(
        self, q: Query, limit: int, defs: bool = False, show_all: bool = True
    ) -> EngineResult: ...
    def find(self, name: str, limit: int, show_all: bool = True) -> EngineResult: ...
    def read(self, path: str, ref: str | None = None) -> list[str]: ...
    def list_dir(self, path: str, ref: str | None = None) -> list[tuple[str, str]]: ...
    def idl_hits(self, name: str, limit: int) -> EngineResult: ...
    def history(
        self, path: str, since: str, limit: int, term: str = ""
    ) -> list[Row]: ...


@dataclass(frozen=True)
class Request:
    mode: str
    raw: str
    query: Query
    limit: int
    show_all: bool
    since: str = ""
    cache: bool = False
    run_ids: tuple[int, ...] = ()


def compare(
    backends: list[Backend],
    request: Request,
    execute: Callable[[Backend, Request], EngineResult],
) -> list[EngineResult]:
    """Keep results ordered even when engines finish out of order."""
    with ThreadPoolExecutor(max_workers=len(backends)) as pool:
        return list(
            pool.map(
                lambda backend: guarded(
                    backend.engine, lambda: execute(backend, request)
                ),
                backends,
            )
        )


def run_engine(
    job: Callable[[], EngineResult], engine: str, limit: int, show_all: bool
) -> EngineResult:
    """Run one engine's job, turn failures into an error, and trim the rows."""
    take_fallback_notes()  # drop leftovers from this pool thread
    res = guarded(engine, job)
    fallback = take_fallback_notes()
    if fallback:
        res.notes += fallback
        for r in res.rows:
            if r.source == "grimoire":
                r.source = "github-mirror"
    if not show_all:
        kept = [r for r in res.rows if not r.vendored]
        hidden = len(res.rows) - len(kept)
        res.rows = kept
        if hidden:
            res.notes.append(
                f"hid {hidden} third-party, vendored or tooling matches (--all)"
            )
    # Docs and build files are the best entry points for "how does X work",
    # but they rarely rank first. Collect them before trimming.
    for r in res.rows:
        if (
            r.line
            and DOC_BUILD.search(r.path)
            and not re.match(r"\.|.*/\.", r.path)  # skip .agents/, .github/, ...
            and r.path not in res.start
        ):
            res.start.append(r.path)
    res.start = res.start[:3]
    res.rows = res.rows[:limit]
    return res


# Vendored code and benchmark copies that drown out engine code in compare.
VENDORED_PATH = re.compile(
    r"(^|/)third_party/(?!blink/)"
    r"|^(Source/ThirdParty|PerformanceTests|Websites)/"
    r"|^__GENERATED__/"
    r"|^\."  # tooling and agent docs: .agents/, .github/, ...
)


def is_vendored(path: str) -> bool:
    return bool(VENDORED_PATH.search(path))
