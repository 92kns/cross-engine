"""Compare aligned experimental WPT runs, independently of repository expectations."""

import json
from collections import Counter
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from cross_engine_cache import DATA_TTL, Cache
from cross_engine_core import BACKEND_ERRORS, EngineResult, Row

SITE = "https://wpt.fyi"
RUNS = (
    SITE + "/api/runs?product=chrome&product=firefox&product=safari"
    "&label=experimental&label=master&aligned=true&max-count=1"
)
PRODUCT = {
    "gecko": "firefox",
    "blink": "chrome",
    "chromium": "chrome",
    "webkit": "safari",
}
STATUS = {
    "P": "PASS",
    "F": "FAIL",
    "O": "OK",
    "T": "TIMEOUT",
    "C": "CRASH",
    "E": "ERROR",
    "S": "SKIP",
    "PF": "PRECONDITION_FAILED",
    "": "MISSING",
}
UNOBSERVED = {"SKIP", "MISSING", "UNKNOWN", "PRECONDITION_FAILED"}


def _fetch(url: str):
    request = Request(
        url, headers={"Accept": "application/json", "User-Agent": "cross-engine"}
    )
    with urlopen(request, timeout=60) as response:
        if response.status != 200:
            raise RuntimeError(f"wpt.fyi returned HTTP {response.status}")
        return json.load(response)


def _select(runs: list) -> dict[str, dict]:
    if not isinstance(runs, list) or len(runs) != 3:
        raise ValueError("no complete set of aligned experimental master runs")
    selected = {}
    for run in runs:
        if not {"experimental", "master"}.issubset(run["labels"]):
            raise ValueError("unexpected WPT run labels")
        if type(run["id"]) is not int or run["id"] <= 0:
            raise ValueError("invalid WPT run ID")
        selected[run["browser_name"]] = run
    revisions = {r.get("full_revision_hash") or r["revision"] for r in runs}
    if (
        set(selected) != set(PRODUCT.values())
        or len({r["id"] for r in runs}) != 3
        or len(revisions) != 1
        or not all(revisions)
    ):
        raise ValueError("unaligned browser runs")
    return selected


def _outcome(item: dict | None) -> tuple[str, int | None, int | None]:
    if item is None:
        return "MISSING", None, None
    code = item.get("status")
    status = STATUS.get(code, "UNKNOWN")
    if status in UNOBSERVED or status in ("PASS", "FAIL"):
        # P/F are file-only outcomes; their 0/0 placeholders are not subtests.
        return status, None, None
    passed, total = item.get("passes"), item.get("total")
    if type(passed) is int and type(total) is int and 0 <= passed <= total:
        return status, passed, total
    return status, None, None


def _matches(test: str, path: str) -> bool:
    # GET search is a substring search. Enforce directory boundaries locally.
    name = test.lstrip("/")
    return name == path or name.startswith((path + "/", path + "?"))


def _compare(engines, path, limit, selected, search):
    ids = [run["id"] for run in search["runs"]]
    if len(ids) != 3 or set(ids) != {run["id"] for run in selected.values()}:
        raise ValueError("search returned different WPT run IDs")
    products = [selected[PRODUCT[engine]] for engine in engines]
    columns = [ids.index(run["id"]) for run in products]
    tests = []
    cacheable = True
    if not isinstance(search["results"], list):
        raise ValueError("invalid WPT results")
    for result in search["results"]:
        test = result["test"]
        if not _matches(test, path):
            continue
        statuses = result["legacy_status"]
        if not isinstance(statuses, list) or len(statuses) != len(ids):
            raise ValueError("incomplete WPT status columns")
        all_outcomes = [_outcome(item) for item in statuses]
        outcomes = [all_outcomes[col] for col in columns]
        if any(
            status == "UNKNOWN" or (status == "OK" and total is None)
            for status, _, total in all_outcomes
        ):
            cacheable = False
        shared = all(
            status not in UNOBSERVED and (status != "OK" or bool(total))
            for status, _, total in outcomes
        )
        # Aggregate counts cannot tell which individual assertions failed.
        different = shared and len(set(outcomes)) > 1
        tests.append((test, outcomes, shared, different))

    tests.sort(key=lambda row: (not row[3], row[0]))
    coverage = sum(row[2] for row in tests)
    disagreements = sum(row[3] for row in tests)
    query = urlencode({"run_id": ids}, doseq=True)
    results = []
    for i, engine in enumerate(engines):
        run = products[i]
        metadata = {
            key: run.get(key)
            for key in (
                "id",
                "browser_name",
                "browser_version",
                "os_name",
                "os_version",
                "time_start",
                "time_end",
                "revision",
                "full_revision_hash",
                "labels",
            )
        }
        counts = Counter(row[1][i][0] for row in tests)
        passes = sum(
            status == "PASS" or (status == "OK" and passed == total)
            for _, outcomes, shared, _ in tests
            if shared
            for status, passed, total in [outcomes[i]]
        )
        data = dict(
            run=metadata,
            matched=len(tests),
            shared=coverage,
            disagreements=disagreements,
            outcomes=dict(counts),
            shared_passes=passes if coverage else None,
            pass_percent=round(100 * passes / coverage, 2) if coverage else None,
        )
        if not tests:
            summary = "no matching WPT tests"
        elif not coverage:
            summary = f"{len(tests)} matched, no shared coverage"
        else:
            summary = (
                f"{passes}/{coverage} shared files passed ({passes / coverage:.2%}), "
                f"{disagreements} disagreements, {len(tests)} matched"
            )
        info = (
            f"{run['browser_name']} {run['browser_version']} "
            f"on {run['os_name']} {run.get('os_version', '')} "
            f"{run['time_start']} experimental master "
            f"{run.get('full_revision_hash') or run['revision']} "
            f"{SITE}/results/?run_id={run['id']}"
        )
        res = EngineResult(engine, summary=summary, notes=[info], data=data)
        if counts:
            res.notes.append(
                ", ".join(f"{name} {n}" for name, n in sorted(counts.items()))
            )
        for test, outcomes, shared, different in tests[:limit]:
            status, passed, total = outcomes[i]
            text = status
            if total is not None:
                text += (
                    f" ({passed}/{total} subtests passed)"
                    if total
                    else " (no subtests)"
                )
            elif status == "OK":
                text += " (unknown subtest counts)"
            if different:
                text += " [disagreement]"
            elif not shared:
                text += " [outside shared coverage]"
            res.rows.append(
                Row(
                    engine=engine,
                    path=test,
                    line=0,
                    text=text,
                    source="wpt.fyi",
                    kind="interop",
                    url=f"{SITE}/results/{quote(test.lstrip('/'))}?{query}",
                    extra=dict(
                        run=metadata,
                        file_status=status,
                        subtests_passed=passed,
                        subtests_total=total,
                        shared=shared,
                        disagreement=different if shared else None,
                    ),
                )
            )
        results.append(res)
    return results, cacheable


def interop(
    engines: list[str],
    raw: str,
    limit: int,
    cache: Cache,
    run_ids: tuple[int, ...] = (),
) -> list[EngineResult]:
    """Resolve and query one aligned trio, even for a subset of engines."""
    try:
        path = raw.strip().strip("/")
        if not path or ".." in path.split("/"):
            raise ValueError("expected a WPT test path or directory prefix")
        runs_url = RUNS
        if run_ids:
            if (
                len(run_ids) != 3
                or len(set(run_ids)) != 3
                or not all(type(i) is int and i > 0 for i in run_ids)
            ):
                raise ValueError("expected three distinct positive run IDs")
            runs_url = SITE + "/api/runs?" + urlencode({"run_id": run_ids}, doseq=True)
        key = ["wpt.fyi", runs_url, path, "legacy_status-v2"]
        hit = cache.get(key)
        if hit:
            payload, age = hit
            results, _ = _compare(
                engines, path, limit, _select(payload["runs"]), payload["search"]
            )
            for result in results:
                result.notes.append(f"wpt.fyi cache hit, {age:.0f}s old")
            return results
        runs = _fetch(runs_url)
        selected = _select(runs)
        if run_ids and set(run_ids) != {r["id"] for r in runs}:
            raise ValueError("provider returned different run IDs")
        ids = ",".join(str(run["id"]) for run in runs)
        search = _fetch(f"{SITE}/api/search?run_ids={ids}&q={quote(path, safe='')}")
        results, cacheable = _compare(engines, path, limit, selected, search)
        if cacheable:
            cache.put(key, {"runs": runs, "search": search}, DATA_TTL)
        return results
    except BACKEND_ERRORS as exc:
        message = str(exc) or type(exc).__name__
        return [EngineResult(engine, error=f"wpt.fyi: {message}") for engine in engines]
