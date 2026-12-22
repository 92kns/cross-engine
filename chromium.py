# Based on chromium-search (https://github.com/jclay/chromium-search).
# Copyright (c) 2026 Joel Clay. MIT License, see LICENSE.
"""Chromium backend for cross-engine (public mirrors of chromium/src).

Search and find use Sourcegraph's github.com/chromium/chromium. cat, ls and log
use GitHub's chromium/chromium.

Run it as `cross-engine chromium ...` or `cross-engine blink ...`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Generator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, TextIO

import webkit
from cross_engine_cache import cached_file
from cross_engine_common import (
    PublicNote,
    github_token,
    mark_partial,
    positive_limit,
    record_fallback,
    take_fallback_notes,
)

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass
class MatchRange:
    start: int
    end: int


@dataclass
class SnippetLine:
    line_text: str
    line_number: int
    ranges: list[MatchRange] = field(default_factory=list)


@dataclass
class Snippet:
    lines: list[SnippetLine] = field(default_factory=list)


@dataclass
class FileResult:
    path: str
    snippets: list[Snippet] = field(default_factory=list)


@dataclass
class SearchResult:
    files: list[FileResult] = field(default_factory=list)
    estimated_result_count: str = "0"


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

# Directory prefix for the running CLI command. Context-local, so parallel
# commands don't share it.
_path_prefix = ContextVar("chromium_path_prefix", default="")


def path_prefix() -> str:
    return _path_prefix.get()


# ---------------------------------------------------------------------------
# Search and find (Sourcegraph)
# ---------------------------------------------------------------------------

MIRROR_GITHUB = "chromium/chromium"
MIRROR_SG_REPO = "github.com/chromium/chromium"
SOURCE = "github-mirror"


_TOKEN = re.compile(r'(-?[a-z]+):("[^"]*"|\S+)|"([^"]*)"|(\S+)')
APPROXIMATE = {"symbol", "usage", "class", "function"}
_DEF_KEYWORDS = r"(class|struct|union|enum|interface|dictionary|namespace|callback)"


def _definition_regex(name: str) -> str:
    n = re.escape(name)
    leaf = re.escape(name.rsplit("::", 1)[-1])
    return (
        rf"(\b{_DEF_KEYWORDS}\s+(\w+\s+)?{n}\b[^;]*$|^#define\s+{n}\b"
        rf"|^[^\s#/][^;]*\b{n}\s*\([^;]*$|\b{n}::{leaf}\s*\()"
    )


def translate_query(query: str) -> tuple[str, bool]:
    """Code search query -> (Sourcegraph regexp query, case-sensitive forced)."""
    parts: list[str] = []
    force_case = False
    for m in _TOKEN.finditer(query):
        field_, value, quoted, bare = m.groups()
        if field_:
            value = value.strip('"')
            if field_ == "symbol":
                parts.append(_definition_regex(value))
                force_case = True
            elif field_ == "usage":
                parts.append(rf"\b{re.escape(value)}\b")
                force_case = True
            elif field_ == "class":
                parts.append(rf"\b(class|struct)\s+(\w+\s+)?{re.escape(value)}\b")
                force_case = True
            elif field_ == "function":
                parts.append(_definition_regex(value))
                force_case = True
            elif field_ in ("pcre", "content"):
                parts.append(value)
            else:
                parts.append(f"{field_}:{value}")
        elif quoted is not None:
            parts.append(re.escape(quoted).replace("\\ ", " "))
        elif bare in ("OR", "AND", "NOT", "(", ")"):
            parts.append(bare.lower())
        else:
            parts.append(bare)
    return " ".join(parts), force_case


def _sg_query(query: str, extra: str, count: int) -> str:
    body, force_case = translate_query(query)
    parts = [f"repo:^{re.escape(MIRROR_SG_REPO)}$", extra]
    if path_prefix():
        parts.append(f"file:^{re.escape(path_prefix())}")
    if force_case and "case:" not in body:
        parts.append("case:yes")
    parts += [body, f"count:{count}"]
    return " ".join(p for p in parts if p)


def _sg_stream(query: str, display: int, context_lines: int) -> webkit.StreamResult:
    """Sourcegraph search, retried once: unindexed chromium searches sometimes
    time out cold and succeed in ~10s on the next try."""
    res = webkit.stream_search(
        query, display=display, context_lines=context_lines, repo=MIRROR_SG_REPO
    )
    if not res.matches and res.partial:
        res = webkit.stream_search(
            query, display=display, context_lines=context_lines, repo=MIRROR_SG_REPO
        )
    if res.partial:
        mark_partial(PublicNote.SOURCEGRAPH_PARTIAL)
    return res


def search_all(
    query: str, limit: int = 25, context_lines: int = 1
) -> Generator[SearchResult]:
    n = max(limit * 3, 30)
    if any(m[1] in APPROXIMATE for m in _TOKEN.finditer(query)):
        record_fallback(PublicNote.APPROXIMATE)
    res = _sg_stream(_sg_query(query, "patterntype:regexp", n), n, context_lines)
    for alert in res.alerts:
        record_fallback(alert)
    files = []
    for m in res.matches:
        if m.get("type") != "content":
            continue
        wf = webkit.parse_content(m)
        files.append(
            FileResult(
                path=wf.path,
                snippets=[
                    Snippet(
                        lines=[
                            SnippetLine(
                                line_text=ln.line_text,
                                line_number=ln.line_number,
                                ranges=[MatchRange(r.start, r.end) for r in ln.ranges],
                            )
                            for ln in sn.lines
                        ]
                    )
                    for sn in wf.snippets
                ],
            )
        )
    yield SearchResult(files=files, estimated_result_count=str(res.match_count))


def find_files(query: str, limit: int) -> list[str]:
    """File paths matching a suggest-style query (filters plus a name)."""
    filters, names = [], []
    for tok in query.split():
        (filters if re.match(r"-?[a-z]+:", tok) else names).append(tok)
    name = " ".join(names)
    pattern = re.escape(name) if name else ""
    q = _sg_query(" ".join([*filters, pattern]), "type:path patterntype:regexp", 200)
    res = _sg_stream(q, 200, 0)
    for alert in res.alerts:
        record_fallback(alert)
    paths = [m["path"] for m in res.matches if m.get("type") == "path"]
    low = name.lower()

    def rank(p: str) -> tuple[int, int]:
        base = p.rsplit("/", 1)[-1].lower()
        return (0 if base.startswith(low) else 1 if low in base else 2, len(p))

    return sorted(dict.fromkeys(paths), key=rank)[:limit]


# ---------------------------------------------------------------------------
# Files, listings and history (GitHub)
# ---------------------------------------------------------------------------


def _short_ref(ref: str) -> str:
    return ref.removeprefix("refs/heads/").removeprefix("refs/tags/") or "main"


def fetch_file_contents(path: str, ref: str = "refs/heads/main") -> list[str]:
    path = webkit._safe_path(path)
    data = webkit._github_raw(path, webkit._safe_ref(ref or "main"), MIRROR_GITHUB)
    if data is None:
        raise RuntimeError("could not reach raw.githubusercontent.com")
    return webkit.decode_text(data, path)


def _github_api(url: str) -> Any:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "cross-engine"}
    # Optional: a token raises the limit from 60 to 5000 requests an hour.
    token = github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise RuntimeError(
                "GitHub API rate limit hit (60 an hour without GITHUB_TOKEN)"
            ) from exc
        raise


# GitHub's contents API silently stops here.
LISTING_CAP = 1000


def _entry_type(entry: dict[str, Any]) -> str:
    # Listings report submodules as files that have no download URL.
    if entry["type"] == "file" and not entry.get("download_url"):
        return "submodule"
    return entry["type"]


def fetch_directory(path: str, ref: str = "refs/heads/main") -> list[tuple[str, str]]:
    """Return (name, type) for each immediate child of a directory."""
    path = path.strip("/")
    if path:
        path = webkit._safe_path(path)
    ref = webkit._safe_ref(_short_ref(ref))
    url = (
        f"https://api.github.com/repos/{MIRROR_GITHUB}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"
    )
    try:
        data = _github_api(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"Directory not found: {path or '/'} at {ref}") from exc
        raise RuntimeError(f"GitHub returned {exc.code} {exc.reason}") from exc
    if not isinstance(data, list):
        if data.get("type") == "submodule":
            raise RuntimeError(
                f"{path} is a submodule; its files aren't in chromium/src"
            )
        raise RuntimeError(f"Not a directory: {path} (use cat)")
    if len(data) >= LISTING_CAP:
        note = f"GitHub lists at most {LISTING_CAP} entries; this listing is cut off"
        record_fallback(note)
        mark_partial(note)
    return [(e["name"], _entry_type(e)) for e in data]


_TRAILER = re.compile(r"^(Cr-Commit-Position|Reviewed-on):\s*(.+)$", re.M)


def fetch_history(path: str, ref: str, limit: int) -> list[dict[str, Any]]:
    """Commits that touched a path, newest first."""
    first = min(max(limit, 1), 100)
    # GitHub 500s when walking chromium's history for a quiet path takes too
    # long; smaller pages finish in time.
    sizes = [first] + [n for n in (30, 10) if n < first]
    for i, size in enumerate(sizes):
        params = {"sha": _short_ref(ref), "per_page": str(size)}
        if path.strip("/"):
            params["path"] = path.strip("/")
        url = (
            f"https://api.github.com/repos/{MIRROR_GITHUB}/commits?"
            f"{urllib.parse.urlencode(params)}"
        )
        try:
            items = _github_api(url)
            break
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and i < len(sizes) - 1:
                mark_partial("GitHub history retried with a shorter page")
                continue
            if exc.code in (404, 422):
                raise RuntimeError(f"No history for {path} at {ref}") from exc
            raise RuntimeError(f"GitHub returned {exc.code} {exc.reason}") from exc
    out = []
    for it in items:
        c = it["commit"]
        msg = c.get("message", "")
        out.append(
            {
                "commitId": it["sha"],
                "commitTime": c["committer"]["date"],
                "author": {"name": c["author"]["name"]},
                "commitMessage": msg,
                "metadata": dict(_TRAILER.findall(msg)),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Styling helpers
# ---------------------------------------------------------------------------

_force_no_color = False


def set_no_color(value: bool) -> None:
    global _force_no_color
    _force_no_color = value


def colors_enabled() -> bool:
    return _is_tty() and "NO_COLOR" not in os.environ and not _force_no_color


def _is_tty() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


_ANSI: dict[str, str] = {
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "cyan": "\033[36m",
    "yellow": "\033[33m",
    "reset": "\033[0m",
}


def style(text: str, *styles: str) -> str:
    if not colors_enabled():
        return text
    prefix = "".join(_ANSI.get(s, "") for s in styles)
    return f"{prefix}{text}{_ANSI['reset']}" if prefix else text


# ---------------------------------------------------------------------------
# Spinner
# ---------------------------------------------------------------------------

BRAILLE = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


class Spinner:
    def __init__(self, message: str, stream: TextIO = sys.stderr) -> None:
        self._message = message
        self._stream = stream
        self._active = False
        self._thread: threading.Thread | None = None

    def start(self) -> Spinner:
        if not (hasattr(self._stream, "isatty") and self._stream.isatty()):
            return self
        self._active = True
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._thread.start()
        return self

    def _spin(self) -> None:
        i = 0
        while self._active:
            self._stream.write(f"\r{BRAILLE[i % len(BRAILLE)]} {self._message}")
            self._stream.flush()
            i += 1
            time.sleep(0.08)

    def stop(self) -> None:
        self._active = False
        if self._thread:
            self._thread.join()
        if hasattr(self._stream, "isatty") and self._stream.isatty():
            self._stream.write("\r\033[2K")
            self._stream.flush()


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def file_url(path: str) -> str:
    return f"https://source.chromium.org/chromium/chromium/src/+/main:{path}"


def line_url(path: str, line: int) -> str:
    return f"{file_url(path)};l={line}"


def highlight_line(line: SnippetLine) -> str:
    if not colors_enabled() or not line.ranges:
        return line.line_text
    result = ""
    pos = 0
    for r in line.ranges:
        result += line.line_text[pos : r.start]
        result += style(line.line_text[r.start : r.end], "bold", "red")
        pos = r.end
    result += line.line_text[pos:]
    return result


def count_matches(results: list[SearchResult]) -> int:
    count = 0
    for r in results:
        for f in r.files:
            for s in f.snippets:
                count += sum(1 for ln in s.lines if ln.ranges)
    return count


def format_grouped(
    results: list[SearchResult],
    context: bool,
    limit: int,
) -> str:
    lines: list[str] = []
    match_count = 0

    for result in results:
        for file in result.files:
            file_lines: list[str] = []
            file_has_output = False
            prev_snippet_end = -1

            for snippet in file.snippets:
                has_match = any(ln.ranges for ln in snippet.lines)
                if not has_match:
                    continue

                if (
                    prev_snippet_end >= 0
                    and snippet.lines
                    and snippet.lines[0].line_number > prev_snippet_end + 1
                ):
                    file_lines.append(style("    ...", "dim"))

                for ln in snippet.lines:
                    if ln.ranges:
                        if match_count >= limit:
                            break
                        match_count += 1
                        num = style(str(ln.line_number).rjust(5), "dim")
                        file_lines.append(f"{num}:  {highlight_line(ln)}")
                        file_has_output = True
                    elif context:
                        num = style(str(ln.line_number).rjust(5), "dim")
                        file_lines.append(style(f"{num}   {ln.line_text}", "dim"))

                if snippet.lines:
                    prev_snippet_end = snippet.lines[-1].line_number

                if match_count >= limit:
                    break

            if file_has_output:
                lines.append(style(file.path, "bold", "cyan"))
                lines.extend(file_lines)
                lines.append("")

            if match_count >= limit:
                break
        if match_count >= limit:
            break

    return "\n".join(lines)


def format_flat(
    results: list[SearchResult],
    context: bool,
    limit: int,
) -> str:
    lines: list[str] = []
    match_count = 0

    for result in results:
        for file in result.files:
            for snippet in file.snippets:
                has_match = any(ln.ranges for ln in snippet.lines)
                if not has_match:
                    continue

                for ln in snippet.lines:
                    if ln.ranges:
                        if match_count >= limit:
                            break
                        match_count += 1
                        lines.append(f"{file.path}:{ln.line_number}: {ln.line_text}")
                    elif context:
                        lines.append(f"{file.path}:{ln.line_number}- {ln.line_text}")
                if context and match_count < limit:
                    lines.append("--")

                if match_count >= limit:
                    break
            if match_count >= limit:
                break
        if match_count >= limit:
            break

    if context and lines and lines[-1] == "--":
        lines.pop()

    return "\n".join(lines)


JsonField = str  # one of: path, line, snippet, context, matchRanges, url


def format_json(
    results: list[SearchResult],
    fields: list[JsonField],
    limit: int,
) -> str:
    wants_context = "context" in fields
    entries: list[dict[str, Any]] = []
    match_count = 0

    for result in results:
        for file in result.files:
            if wants_context:
                for snippet in file.snippets:
                    match_lines = [ln for ln in snippet.lines if ln.ranges]
                    if not match_lines:
                        continue
                    if match_count >= limit:
                        break
                    match_count += len(match_lines)

                    entry: dict[str, Any] = {}
                    primary = match_lines[0]
                    for f in fields:
                        if f == "path":
                            entry["path"] = file.path
                        elif f == "line":
                            entry["line"] = primary.line_number
                        elif f == "snippet":
                            entry["snippet"] = primary.line_text
                        elif f == "context":
                            entry["context"] = [ln.line_text for ln in snippet.lines]
                        elif f == "matchRanges":
                            entry["matchRanges"] = [
                                {"start": r.start, "end": r.end} for r in primary.ranges
                            ]
                        elif f == "url":
                            entry["url"] = line_url(file.path, primary.line_number)
                    entries.append(entry)

                    if match_count >= limit:
                        break
            else:
                for snippet in file.snippets:
                    for ln in snippet.lines:
                        if not ln.ranges:
                            continue
                        if match_count >= limit:
                            break
                        match_count += 1

                        entry = {}
                        for f in fields:
                            if f == "path":
                                entry["path"] = file.path
                            elif f == "line":
                                entry["line"] = ln.line_number
                            elif f == "snippet":
                                entry["snippet"] = ln.line_text
                            elif f == "matchRanges":
                                entry["matchRanges"] = [
                                    {"start": r.start, "end": r.end} for r in ln.ranges
                                ]
                            elif f == "url":
                                entry["url"] = line_url(file.path, ln.line_number)
                        entries.append(entry)
                    if match_count >= limit:
                        break
            if match_count >= limit:
                break
        if match_count >= limit:
            break

    return json.dumps(entries, indent=2)


def summary_line(results: list[SearchResult], limit: int) -> str:
    total = count_matches(results)
    if total == 0:
        return ""

    estimated = results[0].estimated_result_count if results else "0"
    est = int(estimated)
    shown = min(total, limit)

    if est > total:
        return f"Showing {shown} of ~{est:,} results"
    if total > limit:
        return f"Showing {shown} of {total} results"
    return f"Showing {shown} results"


# ---------------------------------------------------------------------------
# Syntax reference
# ---------------------------------------------------------------------------

SYNTAX_REFERENCE = """\
Chromium Code Search — Query Syntax Reference

FILTERS
  case:yes              Case-sensitive search (default: case-insensitive)
  class:<name>          Search for class definitions (approximate)
  content:<text>        Search within file contents only (exclude file paths)
  file:<pattern>        Filter by file path (regex: file:\\.cc$)
  function:<name>       Search for function definitions (approximate)
  lang:<language>       Filter by programming language
  pcre:<pattern>        Search for a regex (RE2 syntax)
  symbol:<name>         Search for symbol definitions (approximate)
  usage:<name>          Search for usages of a symbol (approximate)

LANG VALUES
  c                     C source files
  cc, c++, cpp          C++ source files
  css                   CSS stylesheets
  go, golang            Go source files
  gn                    GN build files
  html                  HTML files
  java                  Java source files
  javascript, js        JavaScript files
  json                  JSON files
  kotlin                Kotlin source files
  markdown, md          Markdown files
  mojom                 Mojo interface definitions
  objective-c, objc     Objective-C source files
  proto, protobuf       Protocol Buffer definitions
  python, py            Python source files
  rust, rs              Rust source files
  shell, sh, bash       Shell scripts
  sql                   SQL files
  swift                 Swift source files
  textproto, textpb     Text-format Protocol Buffers
  typescript, ts        TypeScript files
  xml                   XML files
  yaml, yml             YAML files

OPERATORS
  AND                   Both terms must match (default for space-separated terms)
  OR                    Either term may match

ADDITIONAL SYNTAX
  "exact phrase"        Match an exact phrase
  -term                 Exclude results matching term
  -filter:value         Negate a filter (e.g., -file:test -lang:java)
  (a OR b) c            Group expressions with parentheses
  \\special              Escape special characters

EXAMPLES
  base::span                              Simple search
  lang:cpp case:yes base::span            Case-sensitive C++ search
  file:_test\\.cc$ base::span             Search only in test files
  lang:cpp -file:test base::span          C++ files, exclude tests
  class:TabStrip                          Find class definitions
  function:AddTabAt lang:cpp              Find function definitions in C++
  "base::span<uint8_t>"                   Exact phrase search
  symbol:kMaxTabs                         Find symbol definitions
  usage:TabStrip                          Find usages of a symbol
  (AddTab OR RemoveTab) lang:cpp          Grouped OR query
"""


# ---------------------------------------------------------------------------
# Search command
# ---------------------------------------------------------------------------


def run_search(
    query: str,
    *,
    limit: int = 30,
    context_lines: int = 0,
    json_fields: str | None = None,
    no_color: bool = False,
) -> None:
    if no_color:
        set_no_color(True)

    api_context = max(context_lines, 1)
    spinner = Spinner("Searching...").start()
    results: list[SearchResult] = []

    try:
        for page in search_all(query, limit=limit, context_lines=api_context):
            results.append(page)
    finally:
        spinner.stop()

    has_results = any(r.files for r in results)
    if not has_results:
        if json_fields is not None:
            sys.stdout.write("[]\n")
        sys.stderr.write("No results found\n")
        return

    if json_fields is not None:
        fields = [f.strip() for f in json_fields.split(",") if f.strip()]
        default_fields: list[JsonField] = ["path", "line", "snippet", "url"]
        sys.stdout.write(
            format_json(results, fields if fields else default_fields, limit) + "\n"
        )
    elif _is_tty():
        summary = summary_line(results, limit)
        if summary:
            sys.stderr.write(summary + "\n\n")
        sys.stdout.write(format_grouped(results, context_lines > 0, limit) + "\n")
    else:
        sys.stdout.write(format_flat(results, context_lines > 0, limit) + "\n")


# ---------------------------------------------------------------------------
# Find command
# ---------------------------------------------------------------------------


def _write_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2) + "\n")


def run_find(
    query: str, *, limit: int = 10, as_json: bool = False, no_color: bool = False
) -> None:
    if no_color:
        set_no_color(True)
    spinner = Spinner("Finding...").start()
    try:
        paths = find_files(query, limit)
    finally:
        spinner.stop()
    if as_json:
        _write_json([{"path": p, "url": file_url(p)} for p in paths])
    for p in paths if not as_json else []:
        sys.stdout.write(p + "\n")
    if not paths:
        sys.stderr.write("No results found\n")


# ---------------------------------------------------------------------------
# Cat command
# ---------------------------------------------------------------------------


def run_cat(
    path: str,
    *,
    ref: str = "refs/heads/main",
    number_lines: bool = False,
    as_json: bool = False,
) -> None:
    spinner = Spinner("Fetching...").start()
    try:
        lines = cached_file(
            "chromium",
            path,
            ref,
            lambda: fetch_file_contents(path, ref=ref),
        )
    finally:
        spinner.stop()
    if as_json:
        _write_json({"path": path, "ref": ref, "content": "\n".join(lines)})
        return
    for i, line in enumerate(lines, 1):
        if number_lines:
            sys.stdout.write(f"{i:6}\t{line}\n")
        else:
            sys.stdout.write(line + "\n")


# ---------------------------------------------------------------------------
# ls / log commands
# ---------------------------------------------------------------------------


def run_ls(path: str, *, ref: str = "refs/heads/main", as_json: bool = False) -> None:
    spinner = Spinner("Listing...").start()
    try:
        entries = fetch_directory(path, ref=ref)
    finally:
        spinner.stop()
    entries.sort(key=lambda e: (e[1] != "dir", e[0]))
    if as_json:
        _write_json([{"name": n, "type": t} for n, t in entries])
        return
    for name, kind in entries:
        if kind == "dir":
            sys.stdout.write(style(name + "/", "bold", "cyan") + "\n")
        elif kind in ("submodule", "symlink"):
            sys.stdout.write(f"{name}  {style('(' + kind + ')', 'dim')}\n")
        else:
            sys.stdout.write(name + "\n")


def run_log(
    path: str, *, ref: str = "refs/heads/main", limit: int = 10, as_json: bool = False
) -> None:
    spinner = Spinner("Fetching history...").start()
    try:
        entries = fetch_history(path, ref, limit)
    finally:
        spinner.stop()
    rows = [
        {
            "commit": e.get("commitId", ""),
            "time": e.get("commitTime", ""),
            "author": e.get("author", {}).get("name", ""),
            "subject": e.get("commitMessage", "").split("\n", 1)[0],
            "position": e.get("metadata", {}).get("Cr-Commit-Position", ""),
            "review": e.get("metadata", {}).get("Reviewed-on", ""),
        }
        for e in entries[:limit]
    ]
    if as_json:
        _write_json(rows)
        return
    if not rows:
        sys.stderr.write("No history found\n")
        return
    for r in rows:
        date = r["time"][:10]
        sys.stdout.write(
            f"{style(r['commit'][:12], 'yellow')} {date} "
            f"{style(r['author'], 'dim')}  {r['subject']}\n"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


USAGE = """\
Usage: cross-engine chromium [command] <query> [flags]

Commands:
  search <query>   Search Chromium source code
  find <name>      Find files by name
  cat <path>       Print file contents
  ls [path]        List a directory
  log <path>       Commit history for a file or directory
  syntax           Print query syntax reference
  <query>          Implicit search (no subcommand needed)

Flags (search):
  -L, --limit <n>         Max results (default: 30; find: 10; log: 10)
  -C, --context <n>       Context lines around matches (default: 0)
      --json [fields]     JSON output (fields: path,line,snippet,context,url)
                          find/cat/ls/log: --json takes no fields

Flags (cat, ls, log):
      --ref <ref>         Git ref (default: refs/heads/main). search and find
                          always use the current main index.
  -n                      Number output lines (cat)

Flags (scope):
      --path <prefix>     Limit search/find to a directory prefix

Flags (all):
      --no-color          Disable colored output
  -h, --help              Show this help

Examples:
  cross-engine chromium base::span
  cross-engine chromium 'lang:cpp class:WebContents'
  cross-engine chromium 'usage:TabStripModel -file:out/' -C 3
  cross-engine chromium 'file:_test\\.cc$ base::span' -L 10
  cross-engine chromium 'function:CreateForTesting lang:cpp' --json
  cross-engine chromium ScrollEnd --path third_party/blink/renderer/core
  cross-engine chromium find web_contents.h -L 20
  cross-engine chromium cat content/public/browser/web_contents.h
  cross-engine chromium cat chrome/browser/BUILD.gn --ref refs/tags/144.0.7559.98
  cross-engine chromium ls base/containers
  cross-engine chromium log base/containers/span.h -L 5
  cross-engine chromium syntax
"""


def main(argv: list[str]) -> None:
    take_fallback_notes()
    token = _path_prefix.set("")
    try:
        _main(argv)
    finally:
        _path_prefix.reset(token)
        for note in take_fallback_notes():
            sys.stderr.write(style(f"note: {note}", "dim") + "\n")


def _main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="cross-engine chromium",
        description="Search Chromium source code",
        add_help=False,
    )
    parser.add_argument("args", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("-L", "--limit", type=positive_limit, default=None)
    parser.add_argument("-C", "--context", type=int, default=0, metavar="N")
    parser.add_argument("--json", nargs="?", const="", default=None, dest="json_fields")
    parser.add_argument("--ref", default=None)
    parser.add_argument("-n", "--number", action="store_true")
    parser.add_argument("--path", default="")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("-h", "--help", action="store_true")
    opts = parser.parse_args(argv)

    if opts.help:
        sys.stderr.write(USAGE)
        return

    if opts.no_color:
        set_no_color(True)
    path = opts.path.strip("/")
    _path_prefix.set(path + "/" if path else "")
    as_json = opts.json_fields is not None
    ref = opts.ref or "refs/heads/main"

    positionals: list[str] = opts.args
    subcommand = positionals[0] if positionals else ""
    rest = " ".join(positionals[1:])

    if subcommand == "syntax":
        sys.stdout.write(SYNTAX_REFERENCE)
        return

    if subcommand == "ls":
        run_ls(rest, ref=ref, as_json=as_json)
        return

    if subcommand == "log":
        if not rest:
            sys.stderr.write(
                "Usage: cross-engine chromium log <path> [--ref <ref>] [-L n]\n"
            )
            sys.exit(1)
        run_log(rest, ref=ref, limit=opts.limit or 10, as_json=as_json)
        return

    if subcommand == "cat":
        if not rest:
            sys.stderr.write(
                "Usage: cross-engine chromium cat <path> [--ref <ref>] [-n]\n"
            )
            sys.exit(1)
        run_cat(rest, ref=ref, number_lines=opts.number, as_json=as_json)
        return

    if opts.ref:
        sys.stderr.write(
            "note: --ref only applies to cat/ls/log; "
            "search and find use the current main index\n"
        )

    if subcommand == "find":
        if not rest:
            sys.stderr.write("Usage: cross-engine chromium find <name> [-L n]\n")
            sys.exit(1)
        run_find(rest, limit=opts.limit or 10, as_json=as_json)
        return

    query = rest if subcommand == "search" else " ".join(positionals)
    if not query:
        sys.stderr.write(USAGE)
        sys.exit(1)

    run_search(
        query,
        limit=opts.limit or 30,
        context_lines=opts.context,
        json_fields=opts.json_fields,
    )
