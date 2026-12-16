"""Independent public evidence for feature milestones and issue references."""

import json
import re
from concurrent.futures import Future
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from cross_engine_cache import DATA_TTL, SEARCH_TTL, Cache
from cross_engine_common import REPOS
from cross_engine_core import BACKEND_ERRORS, EngineResult, Row

FEATURES = "https://unpkg.com/web-features/data.json"
GITHUB = "https://api.github.com/search/commits"
BROWSER = {
    "gecko": "firefox",
    "webkit": "safari",
    "blink": "chrome",
    "chromium": "chrome",
}
BUGZILLA = {
    "gecko": "https://bugzilla.mozilla.org",
    "webkit": "https://bugs.webkit.org",
}
ERRORS = BACKEND_ERRORS
_lock = Lock()
_pending: dict[str, Future] = {}


def _fetch(url: str) -> dict:
    request = Request(
        url, headers={"User-Agent": "cross-engine", "Accept": "application/json"}
    )
    try:
        with urlopen(request, timeout=60) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            data = json.load(response)
    except HTTPError as exc:
        if exc.code in (403, 429):
            raise RuntimeError(
                f"HTTP {exc.code}: access denied or rate limited"
            ) from exc
        raise
    if not isinstance(data, dict) or data.get("error"):
        raise RuntimeError("invalid API response")
    return data


def _load(url: str, cache: Cache, result: EngineResult) -> dict:
    key = ["history-v2", url]
    hit = cache.get(key)
    if hit:
        data, age = hit
        result.notes.append(f"{url.split('/')[2]} cache hit, {age:.0f}s old")
        return data
    # Concurrent engines share in-flight downloads without requiring disk caching.
    future = Future()
    with _lock:
        pending = _pending.setdefault(url, future)
    if pending is not future:
        data = pending.result()
    else:
        try:
            data = _fetch(url)
            if url == FEATURES:
                if not all(
                    isinstance(data.get(k), dict) for k in ("features", "browsers")
                ):
                    raise ValueError("invalid web-features data")
            elif not isinstance(
                data.get("items" if url.startswith(GITHUB) else "bugs"), list
            ):
                raise ValueError("invalid search results")
            if url.startswith(GITHUB):
                for item in data["items"]:
                    if not (
                        isinstance(item.get("html_url"), str)
                        and isinstance(item.get("sha"), str)
                        and isinstance(item["commit"]["message"], str)
                        and isinstance(item["commit"]["committer"], dict)
                    ):
                        raise ValueError("invalid commit result")
            elif url != FEATURES and any(
                not isinstance(b, dict) or "id" not in b for b in data["bugs"]
            ):
                raise ValueError("invalid Bugzilla result")
            if not data.get("incomplete_results"):
                cache.put(key, data, DATA_TTL if url == FEATURES else SEARCH_TTL)
            future.set_result(data)
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            with _lock:
                del _pending[url]
    if data.get("incomplete_results"):
        result.data["partial"] = True
        result.notes.append("GitHub returned incomplete results")
    return data


def _normalize(term: str) -> str:
    return re.sub("[^a-z0-9]", "", term.casefold())


def _support(result: EngineResult, raw: str, cache: Cache):
    data = _load(FEATURES, cache, result)
    term = _normalize(raw)
    features = data["features"]
    names = {
        key: (_normalize(key), _normalize(value.get("name", "")))
        for key, value in features.items()
    }
    candidates = [key for key, pair in names.items() if term in pair]
    if not candidates and term.startswith("css"):
        candidates = [key for key, pair in names.items() if term[3:] in pair]
    if not candidates and term:
        candidates = [
            key for key, pair in names.items() if any(term in name for name in pair)
        ]
    if len(candidates) != 1:
        result.data["candidates"] = sorted(candidates)
        result.notes.append(
            "web-features: "
            + (
                "ambiguous: " + ", ".join(sorted(candidates)[:10])
                if candidates
                else "no matching feature"
            )
        )
        return
    key = candidates[0]
    browser = BROWSER[result.engine]
    version = features[key].get("status", {}).get("support", {}).get(browser)
    releases = data["browsers"].get(browser, {}).get("releases", [])
    day = next(
        (r.get("date") for r in releases if version and r.get("version") == version),
        None,
    )
    support = version or "support version unknown"
    text = f"{day or 'unknown date'}: {browser} {support} (web-features)"
    result.rows.append(
        Row(
            result.engine,
            key,
            0,
            text,
            f"https://webstatus.dev/features/{quote(key)}",
            "web-features",
            "support",
            extra=dict(
                feature=key,
                browser=browser,
                version=version,
                date=day,
                dataset=FEATURES,
            ),
        )
    )


def _commits(result, raw, cache, *, since="", enable=False, newest=False, count=1):
    term = raw.replace('"', " ")
    query = f'repo:{REPOS[result.engine]} "{term}"'
    if enable:
        query += " enable"
    if since:
        query += " committer-date:>=" + since
    url = (
        GITHUB
        + "?"
        + urlencode(
            dict(
                q=query,
                sort="committer-date",
                order="desc" if newest else "asc",
                per_page=min(count, 100),
            )
        )
    )
    return _load(url, cache, result)["items"]


def _default_enable(subject: str, raw: str) -> bool:
    """Only accept an explicit assertion about the requested feature in the title."""
    if re.search(
        r"\b(revert\w*|back\w* ?out|disable\w*|never|not|don't|"
        r"tests?|wpt|try|prepare|if)\b",
        subject,
        re.I,
    ):
        return False
    match = re.search(r"\benable[ds]?\s+(.+?)\s+by default\b", subject, re.I)
    return bool(match and _normalize(match[1]) == _normalize(raw))


def _milestone(result, raw, cache, enable):
    commits = _commits(result, raw, cache, enable=enable, count=30 if enable else 10)
    label = "default-enablement claim" if enable else "earliest returned GitHub mention"
    for item in commits:
        commit = item["commit"]
        subject = commit["message"].partition("\n")[0]
        evidence = _evidence(commit["message"], raw)
        if not evidence:
            result.incomplete("Skipped an incidental commit mention")
            continue
        if enable and not _default_enable(subject, raw):
            continue
        day = (commit["committer"].get("date") or "")[:10] or None
        result.rows.append(
            Row(
                result.engine,
                label,
                0,
                f"{day or 'unknown date'}: {subject}",
                item["html_url"],
                "github",
                "enablement" if enable else "mention",
                extra=dict(sha=item["sha"], date=day, subject=subject, **evidence),
            )
        )
        return
    result.notes.append(
        "No explicit default-enablement claim in the first 30 matches"
        if enable
        else "No verified mention in the returned GitHub sample"
    )


def timeline(engine: str, raw: str, limit: int, cache: Cache) -> EngineResult:
    result = EngineResult(
        engine,
        notes=["Commit mentions and claims do not establish introduction or rollout."],
    )
    errors = []
    for label, job in (
        ("web-features", lambda: _support(result, raw, cache)),
        ("GitHub mentions", lambda: _milestone(result, raw, cache, False)),
        ("GitHub enablement", lambda: _milestone(result, raw, cache, True)),
    ):
        try:
            job()
        except ERRORS as exc:
            errors.append(f"{label}: {exc or type(exc).__name__}")
    if errors:
        result.notes.extend(errors)
        result.data["partial"] = True
        if len(errors) == 3:
            result.error = "; ".join(errors)
    dates = {r.kind: r.extra["date"] for r in result.rows}
    if (
        dates.get("support")
        and dates.get("mention")
        and dates["mention"] > dates["support"]
    ):
        result.notes.append(
            "The first indexed mention postdates published support. "
            "The commit search does not cover the full feature history."
        )
    result.rows.sort(key=lambda row: row.extra["date"] or "9999")
    result.rows = result.rows[:limit]
    return result


def _evidence(message: str, raw: str):
    """Identify an actual mention, ignoring addresses and roll boilerplate."""
    if re.match(r"(?i)^(?:\[[^\]]+\] )?(?:auto)?roll\s", message):
        return None
    for index, line in enumerate(message.splitlines()):
        clean = re.sub(r"\S+@\S+|https?://\S+", "", line)
        if re.match(
            r"(?i)^(?:cc|reviewed-by|signed-off-by|bug|fixed|change-id):", clean
        ):
            continue
        term = _normalize(raw)
        if term and term in _normalize(clean):
            return {
                "match": "subject" if index == 0 else "body",
                "excerpt": clean.strip()[:300],
            }
    return None


def _issue_ids(message: str):
    yield from re.findall(
        r"(?:crbug\.com/(?:chromium/)?|issues\.chromium\.org/issues/|"
        r"bugs\.chromium\.org/p/chromium/issues/detail\?id=)(\d+)\b",
        message,
        re.I,
    )
    for trailer in re.findall(r"^(?:bug|fixed)\s*[:=]\s*(.+)$", message, re.M | re.I):
        for value in trailer.split(","):
            match = re.fullmatch(r"(?:chromium:)?(\d+)", value.strip(), re.I)
            if match:
                yield match[1]


def _linked(result, raw, since, limit, cache):
    tracker = "https://issues.chromium.org/issues?" + urlencode({"q": raw})
    result.notes.append(
        f"Incomplete coverage: matching commits only. Tracker search: {tracker}"
    )
    result.data.update(partial=True, tracker=tracker)
    seen = set()
    commits = _commits(result, raw, cache, since=since, newest=True, count=100)
    result.data["commits_checked"] = len(commits)
    for item in commits:
        commit = item["commit"]
        day = (commit["committer"].get("date") or "")[:10] or None
        evidence = _evidence(commit["message"], raw)
        if not evidence:
            continue
        for number in _issue_ids(commit["message"]):
            if number in seen:
                continue
            seen.add(number)
            subject = commit["message"].partition("\n")[0]
            result.rows.append(
                Row(
                    result.engine,
                    f"crbug/{number}",
                    0,
                    f"linked by commit {day or 'date unknown'} "
                    f"({evidence['match']} match): {subject}",
                    f"https://crbug.com/{number}",
                    "github",
                    "issue",
                    extra=dict(
                        id=number,
                        title=None,
                        status=None,
                        date=day,
                        date_kind="commit",
                        commit_url=item["html_url"],
                        **evidence,
                        subject=subject,
                    ),
                )
            )
            if len(seen) >= limit:
                return


def _bugzilla(result, raw, since, limit, cache):
    host = BUGZILLA[result.engine]
    params = dict(
        summary=raw,
        limit=limit,
        order="changeddate DESC",
        include_fields="id,summary,status,last_change_time",
    )
    if since:
        params["last_change_time"] = since
    for bug in _load(host + "/rest/bug?" + urlencode(params), cache, result)["bugs"][
        :limit
    ]:
        number = str(bug["id"])
        day = (bug.get("last_change_time") or "")[:10] or None
        title, status = bug.get("summary"), bug.get("status")
        result.rows.append(
            Row(
                result.engine,
                "Bug " + number,
                0,
                f"{day or 'unknown date'} {status or 'unknown'}: {title or 'untitled'}",
                f"{host}/show_bug.cgi?id={number}",
                "bugzilla",
                "issue",
                extra=dict(
                    id=number,
                    title=title,
                    status=status,
                    date=day,
                    date_kind="last_change",
                ),
            )
        )


def bugs(engine: str, raw: str, since: str, limit: int, cache: Cache) -> EngineResult:
    result = EngineResult(engine)
    try:
        job = _bugzilla if engine in BUGZILLA else _linked
        job(result, raw, since, limit, cache)
    except ERRORS as exc:
        result.error = str(exc) or type(exc).__name__
    return result
