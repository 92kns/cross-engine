#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""cross-engine: search Gecko, Blink and WebKit source from one CLI.

Gecko goes to searchfox (firefox-main) directly; Blink and Chromium use the
source.chromium.org API (chromium.py); WebKit uses searchfox with a Sourcegraph
fallback (webkit.py). `compare` runs the same query on several engines in
parallel.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path

if sys.version_info < (3, 13):  # noqa: UP036 (friendly error on old Pythons)
    sys.exit(
        f"cross-engine needs Python 3.13+ (this is {sys.version.split()[0]}).\n"
        "Install it with uv instead: uv tool install git+https://github.com/92kns/cross-engine"
    )

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chromium
import cross_engine_diff
import webkit
from cross_engine_cache import (
    DATA_TTL,
    SEARCH_TTL,
    Cache,
    cached_file,
    cat_cache,
    cmd_cache,
    enabled,
    public_only,
)
from cross_engine_common import DEFAULT_ENGINES as ENGINES
from cross_engine_common import (
    MODES,
    ONLINE_ONLY,
    RemoteFileNotFound,
    mark_partial,
    positive_limit,
)
from cross_engine_common import REPOS as GITHUB_REPOS
from cross_engine_common import VERSION as RELEASE
from cross_engine_core import (
    BACKEND_ERRORS,
    SCHEMA_VERSION,
    Backend,
    EngineResult,
    Query,
    Request,
    Row,
    compare,
    guarded,
    is_vendored,
    run_engine,
)
from cross_engine_doctor import cmd_doctor, doctor_report
from cross_engine_history import bugs, timeline
from cross_engine_interop import interop
from cross_engine_local import LocalBackend, add_roots, root_for, single_local
from cross_engine_mcp import cmd_mcp
from cross_engine_output import (
    Report,
    display_report,
    note,
    paint,
    write_json,
)
from cross_engine_owners import owners
from cross_engine_parsers import (
    FLAG_FILES,
    IDL_DEF,
    NOT_PASS,
    WPT_ROOTS,
    _count_baseline,
    _is_spec_copy,
    _norm,
    _wpt_base,
    blink_flags,
    gecko_flags,
    idl_block,
    idl_members,
    parse_query,
    query_for_chromium,
    query_for_webkit,
    spec_regex,
    split_case,
    webkit_flags,
    wpt_test_path,
)
from cross_engine_perf import perf

VERSION = f"cross-engine/{RELEASE}"
SEARCHFOX = os.environ.get("CROSS_ENGINE_SEARCHFOX", "https://searchfox.org")
GECKO_TREE = os.environ.get("CROSS_ENGINE_GECKO_TREE", "firefox-main")
GECKO_GITHUB = GITHUB_REPOS["gecko"]  # official git repo; raw files and ls
WEBKIT_TREE = "wubkat"
TIMEOUT = float(os.environ.get("CROSS_ENGINE_TIMEOUT", "60"))

ALIASES = {"firefox": "gecko", "chrome": "chromium", "safari": "webkit"}
# blink is chromium/src scoped to third_party/blink; chromium is the whole tree.
DEFAULT_PATHS = {"blink": "third_party/blink"}
SEARCHFOX_CLI_CMDS = (
    "define",
    "calls-to",
    "calls-from",
    "calls-between",
    "field-layout",
    "can-gc",
    "function-at",
    "spec-refs",
)
GROUP_ORDER = ("normal", "test", "third_party", "generated")
# searchfox puts these result groups aside; compare hides them by default.
VENDORED_GROUPS = ("third_party", "generated")

# ---------------------------------------------------------------------------
# searchfox (Gecko, and WebKit file-name search)
# ---------------------------------------------------------------------------


def searchfox_search(
    text: str,
    *,
    tree: str = GECKO_TREE,
    regexp: bool = False,
    case: bool = False,
    path: str = "",
) -> dict:
    params = urllib.parse.urlencode(
        {
            "q": text,
            "path": path,
            "case": "true" if case else "false",
            "regexp": "true" if regexp else "false",
        }
    )
    req = urllib.request.Request(
        f"{SEARCHFOX}/{tree}/search?{params}",
        headers={"Accept": "application/json", "User-Agent": VERSION},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"searchfox returned {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error: {exc.reason}") from exc


def searchfox_rows(
    data: dict,
    *,
    engine: str = "gecko",
    tree: str = GECKO_TREE,
    defs_of: str | None = None,
    files_only: bool = False,
) -> list[Row]:
    """Flatten searchfox JSON. `files_only` returns file-name matches only."""
    rows: list[Row] = []
    seen: set[tuple[str, int]] = set()
    groups = [g for g in GROUP_ORDER if g in data]
    groups += [g for g in data if not g.startswith("*") and g not in groups]
    for group in groups:
        if not isinstance(data[group], dict):
            continue
        vendored = group in VENDORED_GROUPS
        for label, files in data[group].items():
            if files_only != (label == "Files"):
                continue
            if defs_of is not None and not _is_definition_of(label, defs_of):
                continue
            for f in files:
                path = f["path"]
                lines = f.get("lines") or ([{"lno": 0}] if files_only else [])
                for ln in lines:
                    key = (path, ln["lno"])
                    if key in seen:
                        continue
                    seen.add(key)
                    anchor = f"#{ln['lno']}" if ln["lno"] else ""
                    rows.append(
                        Row(
                            engine=engine,
                            path=path,
                            line=ln["lno"],
                            text=ln.get("line", "").strip(),
                            url=f"{SEARCHFOX}/{tree}/source/{path}{anchor}",
                            source="searchfox",
                            kind=label,
                            vendored=vendored or is_vendored(path),
                        )
                    )
    return rows


def _is_definition_of(label: str, symbol: str) -> bool:
    m = re.match(r"Definitions \((.*)\)$", label)
    if not m:
        return False
    name = m.group(1)
    leaf = symbol.rsplit("::", 1)[-1]
    return name in (symbol, leaf) or name.endswith("::" + leaf)


def gecko_rows(q: Query, path: str, defs: bool) -> EngineResult:
    res = EngineResult("gecko")
    data = searchfox_search(
        q.text, regexp=q.mode == "regex", case=q.case, path=path.strip("/")
    )
    res.rows = searchfox_rows(data, defs_of=q.text if defs else None)
    if data.get("*timedout*"):
        res.incomplete("searchfox timed out, results may be partial")
    return res


def searchfox_find(engine: str, tree: str, name: str, path: str) -> EngineResult:
    res = EngineResult(engine)
    data = searchfox_search(f"path:{name}", tree=tree, path=path.strip("/"))
    res.rows = searchfox_rows(data, engine=engine, tree=tree, files_only=True)
    if data.get("*timedout*"):
        res.incomplete("searchfox timed out, filename results may be partial")
    return res


# ---------------------------------------------------------------------------
# Gecko files: GitHub (mozilla-firefox/firefox)
# ---------------------------------------------------------------------------


def gecko_cat(path: str, ref: str | None) -> list[str]:
    path = webkit._safe_path(path)
    ref = webkit._safe_ref(ref) if ref else "main"
    data = webkit._github_raw(path, ref, GECKO_GITHUB)
    if data is None:
        raise RuntimeError("could not reach raw.githubusercontent.com")
    return webkit.decode_text(data, path)


def gecko_ls(path: str, ref: str | None) -> list[tuple[str, str]]:
    path = path.strip("/")
    if path:
        path = webkit._safe_path(path)
    ref = webkit._safe_ref(ref) if ref else "main"
    url = (
        f"https://api.github.com/repos/{GECKO_GITHUB}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"
    )
    # No auth: unauthenticated requests are limited to 60 an hour per IP.
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": VERSION},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"Directory not found: {path or '/'} at {ref}") from exc
        if exc.code in (403, 429):
            raise RuntimeError(
                "GitHub API rate limit hit (60 listings an hour without a token). "
                "Try again later, or use `gecko find`."
            ) from exc
        raise RuntimeError(f"GitHub returned {exc.code} {exc.reason}") from exc
    if not isinstance(data, list):
        raise RuntimeError(f"Not a directory: {path} (use cat)")
    return [(e["name"], e.get("type", "file")) for e in data]


# ---------------------------------------------------------------------------
# Blink / Chromium / WebKit
# ---------------------------------------------------------------------------


def find_searchfox_cli() -> str | None:
    found = shutil.which("searchfox-cli")
    if found:
        return found
    for d in ("~/.mozbuild/bin", "~/.cargo/bin"):
        p = Path(d).expanduser() / "searchfox-cli"
        if p.is_file():
            return str(p)
    return None


def _scope(path: str) -> str:
    # Keep each comparison scope in its query, including in worker threads.
    return f"file:^{re.escape(path.strip('/'))}/ " if path.strip("/") else ""


def chromium_rows(
    engine: str, q: Query, path: str, fetch: int, defs: bool, show_all: bool
) -> EngineResult:
    res = EngineResult(engine)
    query = _scope(path) + (f"symbol:{q.text}" if defs else query_for_chromium(q))
    if not show_all and not path.strip("/").startswith("third_party"):
        # Vendored copies (LLVM, ANGLE, ...) can fill every page; drop them on
        # the server rather than after the fetch.
        query += " -file:third_party/"
        res.notes.append("third_party/ excluded (--all)")
    for page in chromium.search_all(query, limit=fetch, context_lines=1):
        for f in page.files:
            for sn in f.snippets:
                for ln in sn.lines:
                    if not ln.ranges or len(res.rows) >= fetch:
                        continue
                    res.rows.append(
                        Row(
                            engine=engine,
                            path=f.path,
                            line=ln.line_number,
                            text=ln.line_text.strip(),
                            url=chromium.line_url(f.path, ln.line_number),
                            source="grimoire",
                            kind="symbol" if defs else None,
                            vendored=is_vendored(f.path),
                        )
                    )
    return res


def _suggest(path: str, name: str) -> list[str]:
    payload = chromium.build_suggest_payload(_scope(path) + name, max_suggestions=50)
    return chromium.fetch_suggest(chromium.DEFAULT_API_KEY, payload, TIMEOUT)


def chromium_find(engine: str, name: str, path: str) -> EngineResult:
    res = EngineResult(engine)
    found = _suggest(path, name)
    snake = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()
    if not found and snake != name:
        # Blink files are snake_case: ResizeObserverEntry -> resize_observer_entry.
        found = _suggest(path, snake)
    for p in found:
        res.rows.append(
            Row(
                engine=engine,
                path=p,
                line=0,
                text="",
                url=chromium.file_url(p),
                source="grimoire",
                kind="dir" if p.endswith("/") else "file",
                vendored=is_vendored(p),
            )
        )
    return res


def webkit_rows(q: Query, path: str, fetch: int, defs: bool) -> EngineResult:
    res = EngineResult("webkit")
    prefix = path.strip("/") + "/" if path.strip("/") else ""
    if defs:
        try:
            syms = webkit.searchfox_symbols(q.text)
        except webkit.SearchfoxUnavailable as exc:
            raise RuntimeError(f"searchfox unavailable ({exc})") from exc
        for sym in syms:
            if not sym.path.startswith(prefix):
                continue
            res.rows.append(
                Row(
                    engine="webkit",
                    path=sym.path,
                    line=sym.line,
                    text=sym.name,
                    url=webkit.line_url(sym.path, sym.line, "", "searchfox"),
                    source="searchfox",
                    kind=f"Definitions ({sym.name})",
                    vendored=is_vendored(sym.path),
                )
            )
        return res
    out = webkit.search_files(query_for_webkit(q, path), limit=fetch)
    res.notes = out.alerts
    for f, _si, ln in webkit.iter_lines(out.files, fetch):
        if not ln.ranges:
            continue
        res.rows.append(
            Row(
                engine="webkit",
                path=f.path,
                line=ln.line_number,
                text=ln.line_text.strip(),
                url=webkit.line_url(f.path, ln.line_number, f.commit, f.source),
                source=f.source,
                kind=f.label or None,
                vendored=is_vendored(f.path),
            )
        )
    return res


def search_engine(
    engine: str, q: Query, path: str, limit: int, defs: bool, show_all: bool = True
) -> EngineResult:
    # Over-fetch so there's enough left after hiding vendored code. searchfox
    # returns everything in one response anyway.
    fetch = limit if show_all else max(limit * 5, 200)
    if engine == "gecko":
        job = partial(gecko_rows, q, path, defs)
    elif engine == "webkit":
        job = partial(webkit_rows, q, path, fetch, defs)
    else:
        job = partial(chromium_rows, engine, q, path, fetch, defs, show_all)
    return run_engine(job, engine, limit, show_all)


def find_engine(
    engine: str, name: str, path: str, limit: int, show_all: bool = True
) -> EngineResult:
    if engine == "gecko":
        job = partial(searchfox_find, "gecko", GECKO_TREE, name, path)
    elif engine == "webkit":
        job = partial(searchfox_find, "webkit", WEBKIT_TREE, name, path)
    else:
        job = partial(chromium_find, engine, name, path)
    return run_engine(job, engine, limit, show_all)


# ---------------------------------------------------------------------------
# Feature flags (compare --flag)
# ---------------------------------------------------------------------------


def flag_engine(engine: str, term: str, limit: int) -> EngineResult:
    return run_engine(partial(_flag_rows, engine, term, limit), engine, limit, True)


def _flag_rows(
    engine: str, term: str, limit: int, backend: Backend | None = None
) -> EngineResult:
    path = FLAG_FILES[engine]
    norm = _norm(term)
    if not norm:
        return EngineResult(engine, error="empty flag name")
    backend = backend or RemoteBackend(engine)
    try:
        lines = backend.read(path)
    except chromium.GrimoireAuthError:
        lines = backend.read(path)
    parse = {"gecko": gecko_flags, "webkit": webkit_flags}.get(engine, blink_flags)
    entries = parse(lines, norm)
    res = EngineResult(engine)

    def is_switch(e: dict) -> bool:
        return engine in ("blink", "chromium") or "bool" in e.get("type", "").lower()

    # Real on/off switches first, then shorter (more specific) names.
    entries.sort(key=lambda e: (not is_switch(e), len(e["name"])))
    for e in entries[:limit]:
        if engine == "gecko":
            url = f"{SEARCHFOX}/{GECKO_TREE}/source/{path}#{e['line']}"
        elif engine == "webkit":
            url = webkit.line_url(path, e["line"], "", "searchfox")
        else:
            url = chromium.line_url(path, e["line"])
        res.rows.append(
            Row(
                engine=engine,
                path=path,
                line=e["line"],
                text=e["name"],
                url=url,
                source="github" if engine in ("gecko", "webkit") else "grimoire",
                kind="flag" if is_switch(e) else "setting",
                extra={
                    "flag": e["name"],
                    "value": e["value"],
                    "status": e["status"],
                    **(
                        {"branches": e["branches"]}
                        if len(e.get("branches", [])) > 1
                        else {}
                    ),
                },
            )
        )
    if len(entries) > limit:
        res.notes.append(f"{len(entries) - limit} more matching flags (-L)")
    if not entries:
        res.notes.append(
            "no matching flag: it may have shipped and had its flag removed, "
            f"or not exist yet. Try `compare {term}` to look for code."
        )
    return res


# ---------------------------------------------------------------------------
# Commit history (compare --news, --history) via GitHub and Grimoire
# ---------------------------------------------------------------------------


def github_api(path: str, params: dict[str, str]) -> object:
    url = f"https://api.github.com/{path}?{urllib.parse.urlencode(params)}"
    # No auth, on purpose. Unauthenticated limits: 10 searches a minute and
    # 60 other requests an hour, per IP.
    req = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": VERSION}
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise RuntimeError(
                "GitHub API rate limit hit (10 searches a minute without a token); "
                "try again in a minute"
            ) from exc
        if exc.code == 422:
            raise RuntimeError("GitHub rejected the query") from exc
        raise RuntimeError(f"GitHub returned {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error: {exc.reason}") from exc


def parse_since(text: str | None) -> str:
    """Turn 2w / 30d / 3m / 1y / YYYY-MM-DD into an ISO date ("" = no limit)."""
    if not text:
        return ""
    m = re.fullmatch(r"(\d+)([dwmy])", text)
    if m:
        days = int(m.group(1)) * {"d": 1, "w": 7, "m": 30, "y": 365}[m.group(2)]
        try:
            return (date.today() - timedelta(days=days)).isoformat()
        except OverflowError as exc:
            raise ValueError("--since is out of range") from exc
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text).isoformat()
    raise ValueError("--since takes 2w, 30d, 3m, 1y or YYYY-MM-DD")


def commit_row(
    engine: str, sha: str, day: str, author: str, subject: str, url: str, kind: str
) -> Row:
    return Row(
        engine=engine,
        path="",
        line=0,
        text=subject,
        url=url,
        source="github" if "github.com" in url else "grimoire",
        kind=kind,
        extra={"sha": sha, "date": day, "author": author, "subject": subject},
    )


def commit_search(
    engine: str, term: str, since: str, order: str, n: int, kind: str = "commit"
) -> tuple[list[Row], int]:
    q = f"repo:{GITHUB_REPOS[engine]} {term}"
    if since:
        q += f" committer-date:>={since}"
    data = github_api(
        "search/commits",
        {"q": q, "sort": "committer-date", "order": order, "per_page": str(n)},
    )
    if data.get("incomplete_results"):
        mark_partial("GitHub returned incomplete commit results")
    rows = []
    for it in data["items"]:
        c = it["commit"]
        rows.append(
            commit_row(
                engine,
                it["sha"],
                c["committer"]["date"][:10],
                c["author"]["name"],
                c["message"].split("\n", 1)[0],
                it["html_url"],
                kind,
            )
        )
    return rows, int(data.get("total_count", 0))


def path_history(engine: str, path: str, since: str, n: int) -> list[Row]:
    path = path.strip("/")
    if engine in ("blink", "chromium"):
        rows = []
        for e in chromium.fetch_history(path, "refs/heads/main", n):
            day = e.get("commitTime", "")[:10]
            if since and day < since:
                continue
            sha = e.get("commitId", "")
            rows.append(
                commit_row(
                    engine,
                    sha,
                    day,
                    e.get("author", {}).get("name", ""),
                    e.get("commitMessage", "").split("\n", 1)[0],
                    f"https://chromium.googlesource.com/chromium/src/+/{sha}",
                    "commit",
                )
            )
        return rows
    params = {"path": path, "per_page": str(min(100, n))}
    if since:
        params["since"] = f"{since}T00:00:00Z"
    data = []
    for page in range(1, (n + 99) // 100 + 1):
        try:
            entries = github_api(
                f"repos/{GITHUB_REPOS[engine]}/commits", {**params, "page": str(page)}
            )
            if not isinstance(entries, list):
                raise ValueError("Expected a list of commits")
        except BACKEND_ERRORS:
            if not data:
                raise
            mark_partial("History interrupted after a partial page set")
            break
        data.extend(entries)
        if len(entries) < 100:
            break
    data = data[:n]
    return [
        commit_row(
            engine,
            it["sha"],
            it["commit"]["committer"]["date"][:10],
            it["commit"]["author"]["name"],
            it["commit"]["message"].split("\n", 1)[0],
            it["html_url"],
            "commit",
        )
        for it in data
    ]


def news_engine(backend: Backend, term: str, since: str, limit: int) -> EngineResult:
    engine, user_path = backend.engine, backend.user_path
    res = EngineResult(engine)
    if user_path:
        local = "local" in backend.capabilities
        term_filter = term if term != "*" else ""
        cap = max(100, limit + 1) if local else 100
        if not local and term_filter and engine in ("gecko", "webkit"):
            cap = 300
        rows = backend.history(user_path, since, cap, term_filter)
        scanned = len(rows)
        res.data.update(scanned=scanned, since=since, scope=user_path)
        if scanned >= cap:
            res.incomplete(
                f"History limited to {scanned} commits, older matches may exist"
            )
        if term != "*":
            rows = [r for r in rows if term.lower() in r.text.lower()]
        res.rows = rows[:limit]
        count = f"at least {len(rows)}" if scanned >= cap else str(len(rows))
        label = "commit" if count == "1" else "commits"
        res.summary = f"{count} {label} in {user_path.strip('/')}" + (
            f" mentioning {term!r}" if term != "*" else ""
        )
        return res
    if term == "*":
        raise RuntimeError("`*` needs a path, e.g. --gecko-path layout/generic")
    res.rows, total = commit_search(engine, term, since, "desc", limit)
    res.summary = f"{total} commits mention {term!r}" + (
        f" since {since}" if since else ""
    )
    if engine == "blink":
        res.notes.append(
            "commit search covers all of chromium/src (--blink-path to scope)"
        )
    return res


def history_engine(engine: str, term: str) -> EngineResult:
    res = EngineResult(engine)
    first, total = commit_search(engine, term, "", "asc", 3, "first")
    latest, _ = commit_search(engine, term, "", "desc", 3, "latest")
    seen = {r.extra["sha"] for r in first}
    res.rows = first + [r for r in latest if r.extra["sha"] not in seen]
    if first:
        res.summary = (
            f"{total} commits mention {term!r}; first {first[0].extra['date']}, "
            f"latest {latest[0].extra['date'] if latest else '?'}"
        )
    else:
        res.summary = f"no commits mention {term!r}"
    return res


# ---------------------------------------------------------------------------
# IDL (compare --idl)
# ---------------------------------------------------------------------------


def _fetch_lines(engine: str, path: str) -> list[str]:
    if engine == "gecko":
        return gecko_cat(path, None)
    if engine == "webkit":
        return webkit.fetch_file_contents(path)
    return chromium.fetch_file_contents(path)


def idl_engine(engine: str, name: str, backend: Backend | None = None) -> EngineResult:
    backend = backend or RemoteBackend(engine)
    res = EngineResult(engine)
    hits = backend.idl_hits(name, 150)
    if hits.error:
        raise RuntimeError(hits.error)
    res.notes.extend(hits.notes)
    if hits.data.get("spec_partial"):
        res.data["spec_partial"] = True
    if len(hits.rows) >= 150 or hits.data.get("partial"):
        res.incomplete("Partial IDL search")
        res.data["spec_partial"] = True
    # Indexes and raw files may be on different revisions. Re-locate declarations
    # by name in each fetched file instead of trusting a stale search line number.
    pattern = re.compile(IDL_DEF.format(name=name))
    paths = {}
    for row in hits.rows:
        if _is_spec_copy(row.path) or not is_vendored(row.path):
            paths[row.path] = (
                paths.get(row.path, False) or "partial interface" not in row.text
            )

    for spec in (False, True):
        candidates = [p for p in paths if _is_spec_copy(p) == spec]
        if not candidates:
            continue
        candidates.sort(key=lambda p: (not paths[p], len(p), p))
        # Bound remote work independently for the implementation and spec.
        selected = candidates if "local" in backend.capabilities else candidates[:24]
        incomplete = len(candidates) > len(selected)

        def read(path):
            try:
                return backend.read(path)
            except BACKEND_ERRORS:
                return None

        if len(selected) > 1 and "local" not in backend.capabilities:
            with ThreadPoolExecutor(max_workers=4) as pool:
                files = list(pool.map(read, selected))
        else:
            files = [read(p) for p in selected]
        sources = []
        members = []
        base = False
        for path, lines in zip(selected, files, strict=True):
            declarations = [
                (i, s) for i, s in enumerate(lines or [], 1) if pattern.match(s)
            ]
            if not declarations:
                incomplete = True
                continue
            sources.append(path)
            for line, header in declarations:
                block = idl_block(lines, line)
                if not block.endswith(";"):
                    incomplete = True
                    continue
                base |= not bool(re.search(r"\bpartial\s+interface\b", header))
                found = idl_members(block)
                members.extend(m for m in found if m not in members)
                if spec:
                    continue
                url = (
                    f"{SEARCHFOX}/{GECKO_TREE}/source/{path}#{line}"
                    if engine == "gecko"
                    else webkit.line_url(path, line, "", "searchfox")
                    if engine == "webkit"
                    else chromium.line_url(path, line)
                )
                res.rows.append(
                    Row(
                        engine,
                        path,
                        line,
                        header.split("{", 1)[0].strip(),
                        url,
                        "searchfox" if engine in ("gecko", "webkit") else "grimoire",
                        "idl",
                        extra={"members": found},
                    )
                )
        if spec:
            res.data.update(
                spec_paths=sources,
                spec_members=members,
                spec_partial=incomplete
                or not base
                or res.data.get("spec_partial", False),
            )
            if res.data["spec_partial"]:
                res.notes.append("Partial specification coverage")
        else:
            res.data["members"] = members
            res.data["files"] = len(sources)
            if incomplete or not base:
                res.incomplete("Partial IDL coverage")
    res.rows.sort(key=lambda r: "partial interface" in r.text)
    if res.rows:
        res.summary = (
            f"{len(res.data['members'])} members in {res.data['files']} file(s)"
            f" across {len(res.rows)} declarations"
        )
    elif paths and any(not _is_spec_copy(p) for p in paths):
        res.error = "Could not verify the indexed interface declarations"
    else:
        res.summary = f"no interface {name} found in the inspected IDL"
    return res


def spec_members(results: list[EngineResult]) -> tuple[str, list[str]]:
    # Keep a single checkout as reference. Mixing revisions can invent an API.
    choices = [r for r in results if r.data.get("spec_paths")]
    if not choices:
        return "", []
    best = max(
        choices,
        key=lambda r: (not r.data.get("spec_partial"), len(r.data["spec_paths"])),
    )
    best.data["reference"] = True
    return best.data["spec_paths"][0], best.data["spec_members"]


# ---------------------------------------------------------------------------
# WPT expectations (compare --wpt)
# ---------------------------------------------------------------------------


def wpt_gecko(test: str, backend: Backend | None = None) -> EngineResult:
    res = EngineResult("gecko")
    meta = f"testing/web-platform/meta/{test}.ini"
    try:
        lines = backend.read(meta) if backend else gecko_cat(meta, None)
    except RemoteFileNotFound:
        res.summary = "no metadata file found"
        return res
    subtest = test.rsplit("/", 1)[-1]
    flagged: dict[str, int] = {}
    in_expected = False
    for i, line in enumerate(lines, 1):
        # [test] at column 0, [subtest] indented two spaces.
        m = re.match(r"\s*\[(.*)\]\s*$", line)
        if m and not line.startswith("    "):
            subtest = m.group(1)
            in_expected = False
            continue
        if re.match(r"\s*expected:", line):
            in_expected = True
        elif re.match(r"\s*\w+:", line) and not re.match(r"\s*if ", line):
            in_expected = False
        if in_expected and NOT_PASS.search(line) and subtest not in flagged:
            flagged[subtest] = i
    for name, i in flagged.items():
        res.rows.append(
            Row(
                engine="gecko",
                path=meta,
                line=i,
                text=f"{name}: {lines[i - 1].strip()}",
                url=f"{SEARCHFOX}/{GECKO_TREE}/source/{meta}#{i}",
                source="github",
                kind="metadata",
            )
        )
    res.summary = (
        f"{len(flagged)} test/subtest(s) expected not to pass"
        if flagged
        else "metadata file, but no failing expectations (prefs or conditions)"
    )
    return res


def wpt_chromium(engine: str, test: str, limit: int) -> EngineResult:
    res = EngineResult(engine)
    q = f"file:(TestExpectations|NeverFixTests|SlowTests)$ {re.escape(test)}"
    for page in chromium.search_all(q, limit=limit, context_lines=1):
        for f in page.files:
            for sn in f.snippets:
                for ln in sn.lines:
                    if ln.ranges:
                        res.rows.append(
                            Row(
                                engine=engine,
                                path=f.path,
                                line=ln.line_number,
                                text=ln.line_text.strip(),
                                url=chromium.line_url(f.path, ln.line_number),
                                source="grimoire",
                                kind="expectation",
                            )
                        )
    base = _wpt_base(test)
    name = base.rsplit("/", 1)[-1] + "-expected.txt"
    payload = chromium.build_suggest_payload(
        "file:^third_party/blink/web_tests/ " + name, max_suggestions=50
    )
    baselines = [
        p
        for p in chromium.fetch_suggest(chromium.DEFAULT_API_KEY, payload, TIMEOUT)
        if p.endswith(base + "-expected.txt")
    ]
    generic = WPT_ROOTS["blink"] + base + "-expected.txt"
    verdict = []
    if generic in baselines:
        fails, passes = _count_baseline(chromium.fetch_file_contents(generic))
        verdict.append(f"baseline: {fails} failing, {passes} passing subtests")
    for p in baselines:
        res.rows.append(
            Row(
                engine=engine,
                path=p,
                line=0,
                text="",
                url=chromium.file_url(p),
                source="grimoire",
                kind="baseline",
            )
        )
    if res.rows and not verdict:
        verdict.append(f"{len(res.rows)} expectation line(s) or platform baselines")
    res.summary = (
        "; ".join(verdict) or "no matching expectations or failure baseline found"
    )
    return res


def wpt_webkit(test: str, limit: int) -> EngineResult:
    res = EngineResult("webkit")
    out = webkit.search_files(f"file:TestExpectations {test}", limit=limit)
    res.notes.extend(out.alerts)
    for f, _si, ln in webkit.iter_lines(out.files, limit):
        if ln.ranges:
            res.rows.append(
                Row(
                    engine="webkit",
                    path=f.path,
                    line=ln.line_number,
                    text=ln.line_text.strip(),
                    url=webkit.line_url(f.path, ln.line_number, f.commit, f.source),
                    source=f.source,
                    kind="expectation",
                )
            )
    base = _wpt_base(test)
    generic = WPT_ROOTS["webkit"] + base + "-expected.txt"
    try:
        fails, passes = _count_baseline(webkit.fetch_file_contents(generic))
        verdict = f"baseline: {fails} failing, {passes} passing subtests"
        res.rows.append(
            Row(
                engine="webkit",
                path=generic,
                line=0,
                text="",
                url=webkit.line_url(generic, 1, "", "searchfox").split("#")[0],
                source="github",
                kind="baseline",
            )
        )
    except RemoteFileNotFound:
        verdict = "no text baseline (a reftest, or not imported)"
    if res.rows and any(r.kind == "expectation" for r in res.rows):
        verdict += (
            f"; {sum(r.kind == 'expectation' for r in res.rows)} expectation line(s)"
        )
    res.summary = verdict
    return res


def local_wpt(backend: Backend, raw: str, limit: int) -> EngineResult:
    engine = backend.engine
    test = wpt_test_path(raw)
    path = WPT_ROOTS[engine] + test
    try:
        backend.read(path)
    except RemoteFileNotFound:
        return EngineResult(engine, summary="test not found in the checkout")
    if engine == "gecko":
        return wpt_gecko(test, backend)
    root = "LayoutTests" if engine == "webkit" else "third_party/blink/web_tests"
    relative = path.removeprefix(root + "/")
    res = EngineResult(engine)
    baseline = _wpt_base(path) + "-expected.txt"
    try:
        fails, passes = _count_baseline(backend.read(baseline))
        res.rows.append(
            Row(
                engine,
                baseline,
                0,
                f"{fails} failing, {passes} passing subtests",
                "",
                "local",
                "baseline",
            )
        )
    except RemoteFileNotFound:
        pass
    for name in ("TestExpectations", "NeverFixTests", "SlowTests"):
        target = root + "/" + name
        try:
            lines = backend.read(target)
        except RemoteFileNotFound:
            continue
        for number, line in enumerate(lines, 1):
            if relative in line.partition("#")[0]:
                res.rows.append(
                    Row(
                        engine, target, number, line.strip(), "", "local", "expectation"
                    )
                )
    res.incomplete("Checked top-level expectations and the generic baseline only")
    res.summary = f"{len(res.rows)} local expectation or baseline matches"
    res.rows = res.rows[:limit]
    return res


def wpt_engine(engine: str, raw: str, limit: int) -> EngineResult:
    test = wpt_test_path(raw)
    try:
        _fetch_lines(engine, WPT_ROOTS[engine] + test)
    except RemoteFileNotFound:
        return EngineResult(engine, summary="test not found in this engine's WPT copy")
    if engine == "gecko":
        return wpt_gecko(test)
    if engine == "webkit":
        return wpt_webkit(test, limit)
    return wpt_chromium(engine, test, limit)


# ---------------------------------------------------------------------------
# Brief (compare --brief): one page per feature
# ---------------------------------------------------------------------------


def brief(
    term: str, backends: list[Backend], limit: int, cache: bool = False
) -> dict[str, dict]:
    sections = {"flags": "flag", "files": "find", "definitions": "defs"}
    if re.fullmatch(r"[A-Z]\w+", term):
        sections["idl"] = "idl"
    with ThreadPoolExecutor(max_workers=len(backends) * len(sections)) as pool:
        jobs = {
            b.engine: {
                part: pool.submit(
                    execute_mode,
                    b,
                    Request(mode, term, Query(term, "term"), limit, False, cache=cache),
                )
                for part, mode in sections.items()
            }
            for b in backends
        }
        return {
            e: {part: future.result() for part, future in parts.items()}
            for e, parts in jobs.items()
        }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def parse_engines(spec: str) -> list[str]:
    out = []
    for name in spec.split(","):
        name = ALIASES.get(name.strip(), name.strip())
        if name not in (*ENGINES, "chromium"):
            raise SystemExit(f"Error: unknown engine {name!r}")
        if name not in out:
            out.append(name)
    return out


@dataclass(frozen=True)
class RemoteBackend:
    engine: str
    path: str = ""
    user_path: str | None = None
    capabilities = frozenset({"search", "find", "read", "list_dir", "history", "defs"})

    def scoped(self, path: str):
        return replace(self, path=path)

    def search(
        self, q: Query, limit: int, defs: bool = False, show_all: bool = True
    ) -> EngineResult:
        return search_engine(self.engine, q, self.path, limit, defs, show_all)

    def find(self, name: str, limit: int, show_all: bool = True) -> EngineResult:
        return find_engine(self.engine, name, self.path, limit, show_all)

    def read(self, path: str, ref: str | None = None) -> list[str]:
        if self.engine == "gecko":
            return gecko_cat(path, ref)
        if self.engine == "webkit":
            return webkit.fetch_file_contents(path, ref)
        return (
            chromium.fetch_file_contents(path, ref)
            if ref
            else chromium.fetch_file_contents(path)
        )

    def list_dir(self, path: str, ref: str | None = None) -> list[tuple[str, str]]:
        if self.engine == "gecko":
            return gecko_ls(path, ref)
        if self.engine == "webkit":
            return [
                (name, "dir" if directory else "file")
                for name, directory in webkit.fetch_tree(path, ref)
            ]
        return chromium.fetch_directory(path, ref or "refs/heads/main")

    def idl_hits(self, name: str, limit: int) -> EngineResult:
        regex = IDL_DEF.format(name=name)
        prefix = self.path.strip("/")
        res = EngineResult(self.engine)
        if self.engine in ("gecko", "webkit"):
            tree = GECKO_TREE if self.engine == "gecko" else WEBKIT_TREE
            filters = [prefix or (".webidl" if self.engine == "gecko" else ".idl")]
            if self.engine == "gecko" and not prefix:
                filters.append(WPT_ROOTS["gecko"] + "interfaces/")
            for path in filters:
                try:
                    data = searchfox_search(
                        regex, tree=tree, regexp=True, case=True, path=path
                    )
                except BACKEND_ERRORS:
                    if len(filters) == 1 or path == filters[0]:
                        raise
                    res.data["spec_partial"] = True
                    res.notes.append("Specification lookup unavailable")
                    continue
                if data.get("*timedout*"):
                    res.incomplete("Searchfox timed out")
                res.rows.extend(searchfox_rows(data, engine=self.engine, tree=tree))
        else:
            for page in chromium.search_all(
                f"{_scope(prefix)}case:yes file:\\.idl$ {regex}",
                limit=limit,
                context_lines=1,
            ):
                for f in page.files:
                    for sn in f.snippets:
                        res.rows.extend(
                            Row(
                                self.engine,
                                f.path,
                                ln.line_number,
                                ln.line_text,
                                "",
                                "grimoire",
                            )
                            for ln in sn.lines
                            if ln.ranges
                        )
        res.rows = [
            r
            for r in res.rows
            if r.path.endswith((".idl", ".webidl"))
            and (not prefix or r.path.startswith(prefix + "/"))
        ]
        return res

    def history(self, path: str, since: str, limit: int, term: str = "") -> list[Row]:
        return path_history(self.engine, path, since, limit)


def execute_mode(backend: Backend, request: Request) -> EngineResult:
    return guarded(backend.engine, lambda: _dispatch(backend, request))


def _dispatch(backend: Backend, request: Request) -> EngineResult:
    if "local" in backend.capabilities:
        backend.resolve(backend.path)
        return backend.annotate(_execute(backend, request))
    if request.mode == "timeline":
        return timeline(
            backend.engine, request.raw, request.limit, Cache(request.cache)
        )
    if request.mode == "bugs":
        return bugs(
            backend.engine,
            request.raw,
            request.since,
            request.limit,
            Cache(request.cache),
        )
    if not request.cache or not public_only():
        return _execute(backend, request)
    return cached_compare(backend, request)


def cached_compare(backend: Backend, request: Request) -> EngineResult:
    cache = Cache(True)
    key = [
        "compare-v2",
        backend.engine,
        backend.path,
        backend.user_path,
        asdict(request),
        SEARCHFOX,
        GECKO_TREE,
        webkit.SEARCHFOX_TREE,
        webkit.BACKEND,
        chromium.FALLBACK,
    ]
    if hit := cache.get(key):
        data, age = hit
        try:
            data["rows"] = [Row(**row) for row in data["rows"]]
            result = EngineResult(**data)
            result.notes.append(f"{backend.engine} cache hit, {age:.0f}s old")
            return result
        except (TypeError, KeyError, AttributeError):
            pass
    result = guarded(backend.engine, lambda: _execute(backend, request))
    # Older third-party adapters can still supply only a free-form warning.
    partial = any(
        re.search(
            "partial|unavailable|timed out|incomplete|failed|limit hit", note, re.I
        )
        for note in result.notes
    )
    if (
        result.error is None
        and not result.data.get("partial")
        and not result.data.get("spec_partial")
        and not partial
    ):
        cache.put(
            key, asdict(result), DATA_TTL if request.mode == "flag" else SEARCH_TTL
        )
    return result


def _execute(backend: Backend, request: Request) -> EngineResult:
    mode, raw, limit = request.mode, request.raw, request.limit
    e = backend.engine
    if mode in ("search", "defs", "spec"):
        return backend.search(request.query, limit, mode == "defs", request.show_all)
    if mode == "owners":
        return run_engine(partial(owners, backend, raw, limit), e, limit, True)
    if mode == "diff":
        idl = run_engine(partial(idl_engine, e, raw, backend), e, limit, True)
        flags = run_engine(partial(_flag_rows, e, raw, limit, backend), e, limit, True)
        return cross_engine_diff.combine(idl, flags, limit)
    if mode == "perf":
        return run_engine(
            partial(perf, backend, raw, limit, commit_search), e, limit, True
        )
    if mode == "find":
        return backend.find(raw, limit, request.show_all)
    if mode == "flag":
        return run_engine(partial(_flag_rows, e, raw, limit, backend), e, limit, True)
    if "local" in backend.capabilities and mode == "wpt":
        return run_engine(partial(local_wpt, backend, raw, limit), e, limit, True)
    if "local" in backend.capabilities and mode in ONLINE_ONLY | {"news"}:
        if mode == "news" and backend.user_path:
            return news_engine(backend, raw, request.since, limit)
        if mode in ("news", "history"):
            raise ValueError("local Git history requires --news with an engine path")
        raise ValueError(f"--{mode} requires an online source")
    if mode == "news":
        return run_engine(
            partial(news_engine, backend, raw, request.since, limit), e, limit, True
        )
    if mode == "history":
        return run_engine(partial(history_engine, e, raw), e, limit, True)
    if mode == "idl":
        return run_engine(partial(idl_engine, e, raw, backend), e, limit, True)
    if mode == "wpt":
        return run_engine(partial(wpt_engine, e, raw, limit), e, limit, True)
    raise ValueError(f"Unsupported mode: {mode}")


def cmd_compare(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="cross-engine compare", add_help=False)
    p.add_argument("query", nargs="*")
    add_roots(p)
    p.add_argument("--cache", action=argparse.BooleanOptionalAction, default=enabled())
    p.add_argument("--allow-remote", action="store_true")
    p.add_argument("--engines", default=",".join(ENGINES))
    p.add_argument("-L", "--limit", type=positive_limit, default=10)
    p.add_argument("--json", action="store_true")
    for m in MODES:
        p.add_argument(f"--{m}", action="store_true")
    p.add_argument("--since", default=None)
    p.add_argument("--run-ids", nargs=3, type=positive_limit)
    p.add_argument("--all", action="store_true", dest="show_all")
    for e in (*ENGINES, "chromium"):
        p.add_argument(f"--{e}-path", default=None)
    p.add_argument("-h", "--help", action="store_true")
    opts = p.parse_args(argv)
    raw = " ".join(opts.query).strip()
    if opts.help or not raw:
        sys.stderr.write(COMPARE_USAGE)
        return 0 if opts.help else 1
    chosen = [m for m in MODES if getattr(opts, m)]
    if len(chosen) > 1:
        sys.stderr.write(
            f"Error: pick one mode, not {' and '.join('--' + m for m in chosen)}\n"
        )
        return 1
    mode = chosen[0] if chosen else "search"
    if opts.run_ids and mode != "interop":
        p.error("--run-ids requires --interop")
    if opts.since and mode not in ("news", "bugs"):
        sys.stderr.write("Error: --since only applies to --news and --bugs\n")
        return 1

    engines = parse_engines(opts.engines)
    user_paths = {e: getattr(opts, f"{e}_path") for e in engines}
    paths = {e: user_paths[e] or DEFAULT_PATHS.get(e, "") for e in engines}
    limit, show_all = opts.limit, opts.show_all

    try:
        q = validated_query(raw, mode)
        since = parse_since(opts.since)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    if not opts.local and (
        opts.allow_remote
        or any(getattr(opts, f"{e}_root") for e in (*ENGINES, "chromium"))
    ):
        p.error("root overrides and --allow-remote require --local")
    backends: list[Backend] = []
    for e in engines:
        root = root_for(opts, e)
        if opts.local and (root or not opts.allow_remote):
            backends.append(LocalBackend(e, root, paths[e], user_paths[e]))
        else:
            backends.append(RemoteBackend(e, paths[e], user_paths[e]))

    request = Request(
        mode, raw, q, limit, show_all, since, opts.cache, tuple(opts.run_ids or ())
    )
    report = research(backends, request)
    if opts.json:
        write_json(report.as_dict())
    else:
        display_report(report, paths)
    return 0 if report.ok else 1


def validated_query(raw: str, mode: str) -> Query:
    if mode in ("search", "defs"):
        q = parse_query(raw)
        if mode == "defs" and q.mode != "term":
            raise ValueError("--defs takes a single symbol name")
    elif mode == "spec":
        q = Query(spec_regex(raw), "regex")
    elif mode in ("idl", "diff") and not re.fullmatch(r"\w+", raw):
        raise ValueError(f"--{mode} takes an interface name, e.g. ResizeObserverEntry")
    else:
        q = Query(raw, mode)
    if mode == "wpt":
        wpt_test_path(raw)
    return q


def research(backends: list[Backend], request: Request) -> Report:
    mode, raw, limit = request.mode, request.raw, request.limit
    engines = [b.engine for b in backends]
    if mode == "brief":
        parts = brief(raw, backends, min(limit, 5), request.cache)
        spec_path, spec = spec_members([p["idl"] for p in parts.values() if "idl" in p])
        return Report(
            request,
            [r for sections in parts.values() for r in sections.values()],
            spec_path,
            spec,
            parts,
        )

    if mode == "interop":
        remote = [b.engine for b in backends if "local" not in b.capabilities]
        online = (
            interop(remote, raw, limit, Cache(request.cache), request.run_ids)
            if remote
            else []
        )
        by_engine = {r.engine: r for r in online}
        results = [
            by_engine.get(e, EngineResult(e, error="--interop needs online WPT runs"))
            for e in engines
        ]
    else:
        results = compare(backends, request, execute_mode)

    for res in results:
        if (
            res.engine == "blink"
            and mode in ("search", "defs", "find", "spec")
            and not res.rows
            and not res.error
        ):
            res.notes.append(
                "blink only covers third_party/blink; "
                "use --engines gecko,chromium,webkit for build or infra code"
            )

    spec_path, spec = spec_members(results) if mode in ("idl", "diff") else ("", [])
    return Report(request, results, spec_path, spec)


def serve(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="cross-engine mcp", description="Read-only MCP server on stdio"
    )
    for engine in (*ENGINES, "chromium"):
        parser.add_argument(f"--{engine}-root")
    parser.add_argument(
        "--local-only", action="store_true", help="Disable remote tools and requests"
    )
    parser.add_argument(
        "--timeout", type=positive_limit, default=120, help="Tool deadline in seconds"
    )
    args = parser.parse_args(argv)
    roots = {}
    for e in (*ENGINES, "chromium"):
        root = root_for(args, e)
        if root:
            try:
                roots[e] = str(LocalBackend(e, root).base)
            except BACKEND_ERRORS as exc:
                parser.error(str(exc))
    return cmd_mcp(
        [],
        partial(tool_result, roots),
        local_only=args.local_only,
        timeout=args.timeout,
    )


def tool_result(roots: dict[str, str], name: str, args: dict) -> dict:
    local = args["source"] == "local"

    def backend(e: str) -> Backend:
        user_path = args.get("paths", {}).get(e)
        path = user_path or DEFAULT_PATHS.get(e, "")
        if local:
            return LocalBackend(e, roots.get(e), path, user_path)
        return RemoteBackend(e, path, user_path)

    if name == "doctor":
        return doctor_report([backend(e) for e in ENGINES], None)
    if name == "read_file":
        engine, path = args["engine"], args["path"]
        source = backend(engine)
        chromium.take_fallback_notes()
        lines = source.read(path, args.get("ref"))
        start = args.get("start_line", 1)
        lines = lines[start - 1 : args.get("end_line")]
        content = "\n".join(lines)
        if len(content) > 1_000_000:
            raise ValueError("file too large")
        return dict(
            schema_version=SCHEMA_VERSION,
            engine=engine,
            path=path,
            source=args["source"],
            content=content,
            start_line=start,
            end_line=start + len(lines) - 1,
            ref=args.get("ref"),
            notes=chromium.take_fallback_notes(),
            revision=source.revision if "local" in source.capabilities else None,
        )
    mode = args.get("mode", "search") if name == "compare" else name
    raw = args["query"].strip()
    query = validated_query(raw, mode)
    if local and query.mode == "regex" and mode == "search":
        raise ValueError("use a literal local search in MCP")
    report = research(
        [backend(e) for e in args.get("engines", ENGINES)],
        Request(
            mode,
            raw,
            query,
            args.get("limit", 10),
            args.get("include_vendored", False),
            parse_since(args.get("since")),
            run_ids=tuple(args.get("run_ids", [])),
        ),
    )
    return report.as_dict()


def cmd_gecko(argv: list[str]) -> int:
    sub = argv[0] if argv else ""
    if sub in (*SEARCHFOX_CLI_CMDS, "sf"):
        cli = find_searchfox_cli()
        if not cli:
            sys.stderr.write(
                f"Error: searchfox-cli not found (needed for `gecko {sub}`). "
                "Install: cargo binstall searchfox-cli\n"
            )
            return 1
        if len(argv) < 2:
            arg = "<searchfox-cli args>" if sub == "sf" else "<arg>"
            sys.stderr.write(f"Usage: cross-engine gecko {sub} {arg}\n")
            return 1
        if sub == "sf":
            # Raw passthrough; default to our tree unless the caller picks one.
            tree = [] if {"-R", "--repo"} & set(argv[1:]) else ["-R", GECKO_TREE]
            return subprocess.call([cli, *tree, *argv[1:]])
        return subprocess.call([cli, "-R", GECKO_TREE, f"--{sub}", *argv[1:]])

    p = argparse.ArgumentParser(prog="cross-engine gecko", add_help=False)
    p.add_argument("args", nargs="*")
    p.add_argument("-L", "--limit", type=positive_limit, default=None)
    p.add_argument("--path", default="")
    p.add_argument("--ref", default=None)
    p.add_argument("-n", "--number", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("-h", "--help", action="store_true")
    opts = p.parse_args(argv)
    if opts.help or not opts.args:
        sys.stderr.write(GECKO_USAGE)
        return 0 if opts.help else 1

    rest = " ".join(opts.args[1:])
    try:
        if sub == "cat":
            if not rest:
                sys.stderr.write("Usage: cross-engine gecko cat <path> [--ref]\n")
                return 1
            lines = cached_file(
                "gecko", rest, opts.ref, lambda: gecko_cat(rest, opts.ref)
            )
            if opts.json:
                write_json(
                    {
                        "path": rest,
                        "ref": opts.ref or "main",
                        "content": "\n".join(lines),
                    }
                )
            for i, line in enumerate([] if opts.json else lines, 1):
                sys.stdout.write(f"{i:6}\t{line}\n" if opts.number else line + "\n")
            return 0
        if sub == "ls":
            entries = sorted(
                gecko_ls(rest, opts.ref), key=lambda e: (e[1] != "dir", e[0])
            )
            if opts.json:
                write_json([{"name": n, "type": t} for n, t in entries])
                return 0
            for name, kind in entries:
                sys.stdout.write(
                    (paint(name + "/", "bold", "cyan") if kind == "dir" else name)
                    + "\n"
                )
            return 0
    except BACKEND_ERRORS as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    if opts.ref:
        note("--ref only applies to cat and ls; searchfox only indexes main")
    if sub == "find":
        if not rest:
            sys.stderr.write("Usage: cross-engine gecko find <name>\n")
            return 1
        res = find_engine("gecko", rest, opts.path, opts.limit or 30)
    else:
        raw = rest if sub == "search" else " ".join(opts.args)
        text, case = split_case(raw)
        regexp = len(text) > 2 and text.startswith("/") and text.endswith("/")
        q = Query(text[1:-1] if regexp else text, "regex" if regexp else "text", case)
        res = run_engine(
            lambda: gecko_rows(q, opts.path, False), "gecko", opts.limit or 30, True
        )
    if res.error:
        sys.stderr.write(f"Error: {res.error}\n")
        return 1
    for msg in res.notes:
        note(msg)
    if opts.json:
        write_json([r.as_dict() for r in res.rows])
    elif not res.rows:
        sys.stderr.write("No results found\n")
    else:
        for r in res.rows:
            loc = paint(r.location(), "green")
            sys.stdout.write(f"{loc}: {r.text}\n" if r.text else f"{loc}\n")
    return 0


def call_backend(main, argv: list[str]) -> int:
    try:
        main(argv)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            sys.stderr.write(exc.code + "\n")
            return 1
        return exc.code or 0
    except BrokenPipeError:
        raise
    except BACKEND_ERRORS as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    return 0


def cmd_chromium(engine: str, argv: list[str]) -> int:
    if (
        engine == "blink"
        and argv
        and argv[0] not in ("cat", "ls", "log", "repos", "syntax")
        and "--path" not in argv
        and "--repo" not in argv
    ):
        argv = [*argv, "--path", DEFAULT_PATHS["blink"]]
    return call_backend(chromium.main, argv)


# CLI
# ---------------------------------------------------------------------------

USAGE = """\
Usage: cross-engine <engine|command> [args]

Engines:
  gecko <args>             Firefox: search, find, cat, ls, define, ... (`gecko -h`)
  chromium <args>          Chromium: search, find, cat, ls, log, repos (`chromium -h`)
  blink <args>             Like chromium, with search/find scoped to third_party/blink
  webkit <args>            WebKit: search, sym, find, cat, ls, define, ... (`webkit -h`)

Commands:
  compare <query>          Same query on every engine, side by side
  compare --find <name>    Compare file and directory names across engines
  compare --flag <feature> Is it shipped, experimental or missing in each engine?
  compare --idl <Iface>    IDL members per engine, against the spec
  compare --perf <name>     Performance evidence and implementation references
  compare --interop <path>  Observed WPT results across browsers
  compare --owners <name>   Ownership or component evidence
  compare --diff <name>     IDL differences and related flags
  compare --timeline <name> Commit evidence and published support
  compare --bugs <term>     Public bugs and issue references
  compare --wpt <test>     Each engine's expectations for a WPT test
  compare --news <term>    Recent commits per engine (--since 2w)
  compare --brief <name>   One page: flags, files, definitions, IDL
  doctor [--verbose|--json]  Check backend health, timing and fallback use
  mcp                      Read-only agent tools over stdio
  cache status|clear       Inspect or clear cached public data
  version                  Print the version

Aliases: firefox=gecko, chrome=chromium, safari=webkit.
Run `cross-engine compare -h` for compare flags.

Examples:
  cross-engine compare scrollend
  cross-engine compare --find pgo --engines gecko,chromium,webkit
  cross-engine compare --flag anchor-position
  cross-engine compare --idl ResizeObserverEntry
  cross-engine compare --wpt css/css-anchor-position/anchor-scroll-001.html
  cross-engine compare --news scrollend --since 3m
  cross-engine compare --spec 'https://html.spec.whatwg.org/#navigate'
  cross-engine compare '/ResizeObserver\\w*/' -L 5
  cross-engine compare --defs ResizeObserverEntry --json
  cross-engine gecko 'mach python' --path build/pgo
  cross-engine gecko cat build/pgo/profileserver.py
  cross-engine gecko define 'mozilla::dom::ResizeObserver'
  cross-engine blink 'class:ResizeObserver lang:cpp'
  cross-engine webkit sym RenderBox --kind class
"""

COMPARE_USAGE = """\
Usage: cross-engine compare [mode] <query> [flags]

Pick a topic and see all three engines. Without a mode, compare searches code:
the query is one term, a "phrase" or a /regex/, plus optional case:yes, and
each engine gets it in its own syntax.

Modes:
  (none)                   Code search. Prints "start here" docs/build hits.
  --find <name>            File and directory names. A good first step for
                           "how does X work" questions.
  --defs <symbol>          Definitions of a symbol only
  --diff <Interface>       Compare IDL evidence and feature flag settings
  --owners <name|path>     Find review rules, components and contributors
  --perf <feature>         Benchmarks, instrumentation, source and commit evidence
  --flag <feature>         Feature-flag status: on, experimental, or no flag?
                           Matches flag names containing the term, ignoring
                           case and punctuation. Real on/off switches first.
  --idl <Interface>        Each engine's IDL members side by side, with the
                           spec's IDL (from WPT) as a reference column
  --spec <url>             Code that cites a spec section (host + #fragment)
  --interop <path>         Observed results from aligned wpt.fyi runs
  --run-ids ID ID ID       Repeat an interop comparison with three specific runs
  --wpt <test>             Each engine's expectations for a WPT test: Gecko
                           metadata, Blink and WebKit expectations and baselines.
                           Takes a test path, any engine's path, or a wpt.fyi URL.
  --timeline <feature>     Commit evidence and published browser support
  --bugs <term>            Bugzilla issues and linked Chromium issues
  --news <term>            Recent commits mentioning the term. With
                           --<engine>-path, commits in that directory instead
                           (use * as the term to list them all).
  --history <term>         First and latest commits mentioning the term
  --brief <feature>        One Markdown page: flags, files, definitions and IDL

Flags:
  --cache, --no-cache      Cache public comparisons on disk (default off)
  --local                  Offline working trees from CROSS_ENGINE_<ENGINE>_ROOT
  --<engine>-root <dir>    Override a local root (--root for a single engine)
  --allow-remote           With --local, query unconfigured engines online
  --engines <list>         Comma list (default: gecko,blink,webkit; also chromium).
                           blink only covers third_party/blink. For build, infra
                           or docs topics, use gecko,chromium,webkit.
  -L, --limit <n>          Results per engine (default: 10)
  --since <when>           --news or --bugs: 2w, 30d, 3m, 1y or YYYY-MM-DD
  --all                    Include third-party, vendored, generated and tooling
                           code (hidden by default: third_party/,
                           Source/ThirdParty/, PerformanceTests/, Websites/,
                           dot-directories, searchfox's third-party and
                           generated groups)
  --json                   {query, results: [{engine,path,line,text,url,source,kind?}],
                            errors, notes, summary?}. line is 0 for file-name
                           matches. Modes add fields (flag/status, sha/date,
                           members), and --brief returns {engines: {...}}.
  --gecko-path <dir>       Limit gecko to a directory
  --blink-path <dir>       Limit blink (default: third_party/blink)
  --chromium-path <dir>    Limit chromium
  --webkit-path <dir>      Limit webkit

--news and --history use GitHub's commit search: 10 searches a minute without
a token, and --history uses two per engine.
"""

GECKO_USAGE = """\
Usage: cross-engine gecko [search] <query> [-L n] [--path dir] [--json]
       cross-engine gecko find <name> [-L n] [--path dir] [--json]
       cross-engine gecko cat <path> [--ref ref] [-n] [--json]
       cross-engine gecko ls [dir] [--ref ref] [--json]
       cross-engine gecko define|calls-to|calls-from|field-layout|can-gc <symbol>
           [searchfox-cli flags]
       cross-engine gecko calls-between <A,B> [--depth n]
       cross-engine gecko function-at <path:line>
       cross-engine gecko spec-refs <spec url>
       cross-engine gecko sf <any searchfox-cli args>

search goes to searchfox (firefox-main) and takes searchfox's free text: any
words, plus optional case:yes, or a /regex/. find matches file names. cat reads
from GitHub (mozilla-firefox/firefox); ls uses the GitHub API, which allows 60
listings an hour without a token.

define, calls-*, field-layout, can-gc, function-at, spec-refs and sf need
searchfox-cli. sf passes everything through, with -R firefox-main unless you
give -R (e.g. `gecko sf -R mozilla-esr140 -q AudioStream --cpp`).
"""


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stderr.write(USAGE)
        return 0 if argv else 1
    cmd, rest = ALIASES.get(argv[0], argv[0]), argv[1:]
    if cmd in ("version", "--version"):
        sys.stdout.write(VERSION + "\n")
        return 0
    if cmd == "mcp":
        return serve(rest)
    if cmd == "cache":
        return cmd_cache(rest)
    if cmd == "compare":
        return cmd_compare(rest)
    if cmd == "doctor":
        return cmd_doctor(
            rest,
            [RemoteBackend(e, DEFAULT_PATHS.get(e, "")) for e in ENGINES],
            find_searchfox_cli(),
        )
    if cmd in (*ENGINES, "chromium") and "--local" in rest:
        try:
            return single_local(cmd, rest)
        except BACKEND_ERRORS as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
    if (
        cmd in (*ENGINES, "chromium")
        and rest
        and rest[0] in ("cat", "--cache", "--no-cache")
    ):
        use_cache = ("--cache" in rest or enabled()) and "--no-cache" not in rest
        rest = [a for a in rest if a not in ("--cache", "--no-cache")]
        if rest and rest[0] == "cat":
            token = cat_cache.set(use_cache)
            try:
                return single_remote(cmd, rest)
            finally:
                cat_cache.reset(token)
    return single_remote(cmd, rest)


def single_remote(cmd: str, rest: list[str]) -> int:
    if cmd == "gecko":
        return cmd_gecko(rest)
    if cmd == "webkit":
        return call_backend(webkit.main, rest)
    if cmd in ("blink", "chromium"):
        return cmd_chromium(cmd, rest)
    sys.stderr.write(f"Error: unknown engine or command {cmd!r}\n\n{USAGE}")
    return 1


def run() -> None:
    """Console-script entry point (`cross-engine`)."""
    try:
        code = main(sys.argv[1:])
        sys.stdout.flush()  # surface a broken pipe here, not at exit
        sys.exit(code)
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        # Output was piped to something like `head` that exited early.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)


if __name__ == "__main__":
    run()
