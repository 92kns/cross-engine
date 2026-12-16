"""Rank linked performance evidence independently of actual benchmark scores."""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest

from cross_engine_core import (
    BACKEND_ERRORS,
    Backend,
    EngineResult,
    Query,
    Row,
    is_vendored,
)

BENCHMARKS = {
    "gecko": ("testing/talos", "testing/raptor", "testing/performance", "testing/awsy"),
    "blink": ("third_party/blink/perf_tests",),
    "chromium": ("third_party/blink/perf_tests", "tools/perf", "chrome/test/perf"),
    "webkit": ("PerformanceTests",),
}
IMPLEMENTATION = {
    "gecko": "dom",
    "webkit": "Source/WebCore",
    "blink": "third_party/blink/renderer",
    "chromium": "third_party/blink/renderer",
}
SIGNATURES = {
    "gecko": r"PROFILER_|AUTO_PROFILER|ProfilerMarker|Telemetry::"
    r"|glean::|MOZ_GECKO_PROFILER|profiler_add_marker",
    "blink": r"TRACE_EVENT|UMA_HISTOGRAM|UmaHistogram"
    r"|UseCounter::|SCOPED_UMA|perfetto::",
    "webkit": r"TRACE_POINT|tracePoint|WTFSignpost|RELEASE_LOG"
    r"|PerformanceLogging|InspectorInstrumentation::",
}
SIGNATURES["chromium"] = SIGNATURES["blink"]
PERF_COMMIT = re.compile(
    r"\b(perf|performance|regress\w*|speedup|faster|slow\w*|optimi[zs]\w*|latency"
    r"|jank|benchmark\w*)\b",
    re.I,
)


def feature_pattern(term: str) -> str:
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", term)
    parts = re.findall(r"[a-zA-Z0-9]+", words)
    if not parts:
        raise ValueError("expected a feature name")
    return "[-_]?".join(parts)


def classify(engine: str, row: Row) -> tuple[str, str] | None:
    if len(row.text) > 1500 or re.search(
        r"(?i)(?:browser_function_labels\.toml|\.min\.[cm]?js|\.map)$|/(?:_nuxt|node_modules|dist|bundles)/",
        row.path,
    ):
        return None
    if row.text.startswith(("//", "/*", "* ", "#include", "import ", "<!--")):
        return None
    if any(row.path.startswith(root + "/") for root in BENCHMARKS[engine]) or re.search(
        r"(?i)(/benchmarks?/|/perf_tests/|[_-]perf(test)?\.)", row.path
    ):
        if row.path.endswith(
            (".md", ".rst", ".txt", ".json", ".yaml", ".toml", ".csv")
        ):
            return None
        harness = re.search(r"/(?:pageloader|harness|resources|support)/", row.path)
        return (
            "benchmark",
            "performance harness" if harness else "performance test source",
        )
    if row.vendored or is_vendored(row.path):
        return None
    marker = re.search(SIGNATURES[engine], row.text, re.I)
    if marker:
        return "instrumentation", marker.group()
    if re.search(
        r"(?i)(^|/)(tests?|web_tests|LayoutTests|JSTests|testing|wpt)/|[_.-]test\.",
        row.path,
    ):
        return None
    if re.search(
        r"\.(cpp|cc|c|h|hpp|rs|m|mm|js|mjs|idl|webidl|java|swift|py)$", row.path, re.I
    ):
        return "implementation", "source reference"
    return None


def perf(
    backend: Backend, term: str, limit: int, commit_search: Callable
) -> EngineResult:
    engine = backend.engine
    result = EngineResult(engine)
    pattern = feature_pattern(term)
    literal = re.compile(r"\b" + re.escape(term) + r"\b", re.I)
    groups = {
        k: [] for k in ("benchmark", "instrumentation", "implementation", "history")
    }
    seen = set()
    local = "local" in backend.capabilities
    roots = [] if backend.user_path else list(BENCHMARKS[engine])
    implementation = backend.path if backend.user_path else IMPLEMENTATION[engine]
    if not backend.user_path:
        roots.append(implementation)
    scopes = list(dict.fromkeys([backend.path, *roots]))
    if local:
        scopes = [p for p in scopes if p == backend.path or backend.resolve(p).is_dir()]
    jobs = [(root, pattern) for root in scopes]
    # Separate instrumentation retrieval avoids losing sparse markers to a
    # page full of ordinary mentions.
    if implementation in scopes:
        marker = SIGNATURES[engine]
        jobs.append((implementation, f"({marker}).*{pattern}|{pattern}.*({marker})"))
    failures = []
    sample = max(100, limit * 5)

    def retrieve(job):
        root, expression = job
        return backend.scoped(root).search(
            Query(expression, "regex", portable=True), sample, show_all=True
        )

    if local:
        responses = map(retrieve, jobs)
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(retrieve, jobs))
    result.data["searches"] = []
    for (root, expression), response in zip(jobs, responses, strict=True):
        result.data["searches"].append(
            dict(
                path=root,
                hits=len(response.rows),
                targeted=expression != pattern,
                failed=bool(response.error),
            )
        )
        if response.data.get("partial") or len(response.rows) >= sample:
            result.incomplete(
                "Search sampled or incomplete. Empty categories are inconclusive."
            )
        if response.error:
            failures.append(f"{root or engine}: {response.error}")
            continue
        result.notes.extend(response.notes)
        for row in response.rows:
            key = (row.path, row.line)
            if key in seen:
                continue
            tag = classify(engine, row)
            if tag is None:
                continue
            seen.add(key)
            category, reason = tag
            row.kind = category
            row.extra = {"category": category, "reason": reason}
            groups[category].append(row)
    if failures:
        result.incomplete("partial search: " + ", ".join(failures))
    try:
        if local or backend.user_path:
            commits = backend.history(backend.path, "", 100)
        else:
            commits, _ = commit_search(engine, term, "", "desc", 30)
        result.data["commits_checked"] = len(commits)
        for row in commits:
            if re.search(pattern, row.text, re.I) and PERF_COMMIT.search(row.text):
                row.extra = {
                    **(row.extra or {}),
                    "category": "history",
                    "reason": "performance-related commit subject",
                }
                groups["history"].append(row)
    except BACKEND_ERRORS as exc:
        result.incomplete(f"history unavailable: {exc}")
    if failures and not any(groups.values()):
        result.error = "; ".join(failures)
        return result
    for key, rows in groups.items():
        if key != "history":
            rows.sort(
                key=lambda r: (
                    not re.search(pattern, r.path, re.I),
                    key == "implementation"
                    and not re.search(
                        r"\b(class|struct|interface|fn|function)\b|::\w+\(", r.text
                    ),
                    not literal.search(r.text),
                    len(r.path),
                    r.path,
                    r.line,
                )
            )
    result.rows = [
        row
        for batch in zip_longest(*groups.values())
        for row in batch
        if row is not None
    ][:limit]
    result.summary = ", ".join(
        f"{key} {sum(r.extra['category'] == key for r in result.rows)}"
        for key in groups
    )
    result.data["candidates"] = {k: len(v) for k, v in groups.items()}
    result.notes = list(dict.fromkeys(result.notes))
    return result
