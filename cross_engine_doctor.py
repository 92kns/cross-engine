"""On-demand health checks for the configured engines."""

import argparse
import platform
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from time import perf_counter

import chromium
from cross_engine_common import capture_diagnostics
from cross_engine_core import BACKEND_ERRORS, SCHEMA_VERSION, Backend, Query
from cross_engine_output import paint, write_json

# An empty result for these known targets means a broken backend.
DOCTOR_FIND = {
    "gecko": "ResizeObserver.webidl",
    "blink": "resize_observer_entry",
    "webkit": "ResizeObserver.h",
}
DOCTOR_CAT = {
    "gecko": "dom/webidl/ResizeObserver.webidl",
    "blink": "third_party/blink/renderer/core/resize_observer/resize_observer.h",
    "webkit": "Source/WebCore/page/ResizeObserver.h",
}


def _probe(backend: Backend, check: str) -> dict:
    engine = backend.engine
    primary = (
        chromium.SOURCE
        if engine == "blink"
        else "github"
        if check == "cat"
        else "searchfox"
    )
    detail = ""
    error = None
    notes = []
    chromium.take_fallback_notes()
    start = perf_counter()
    with capture_diagnostics(primary) as diagnostics:
        try:
            if check == "cat":
                lines = backend.read(DOCTOR_CAT[engine])
                detail = f"{len(lines)} lines"
                if not any(line.strip() for line in lines):
                    error = "empty file"
            else:
                result = (
                    backend.search(Query("ResizeObserver", "term"), 1)
                    if check == "search"
                    else backend.find(DOCTOR_FIND[engine], 1)
                )
                notes = result.notes.copy()
                if result.error is not None:
                    error = result.error
                elif not result.rows:
                    error = "no results for a query that should match"
                else:
                    detail = result.rows[0].source
        except TimeoutError:
            error = "timed out"
        except Exception as exc:
            error = (str(exc) if isinstance(exc, BACKEND_ERRORS) else "") or type(
                exc
            ).__name__
        # Reads and failed requests may leave notes outside the EngineResult.
        notes.extend(chromium.take_fallback_notes())
    return {
        "engine": engine,
        "check": check,
        "ok": error is None,
        "duration_ms": round((perf_counter() - start) * 1000, 3),
        **asdict(diagnostics),
        "detail": detail,
        "error": error,
        "notes": notes,
    }


def _doctor_engine(backend: Backend) -> list[dict]:
    return [_probe(backend, check) for check in ("search", "find", "cat")]


def _print_check(item: dict, verbose: bool) -> None:
    if item["ok"]:
        status = paint("ok", "green") + f" ({item['detail']})"
    else:
        message = item["error"]
        if not verbose and item["notes"] and message.startswith("no results"):
            message += f" ({'; '.join(item['notes'])})"
        status = paint(f"FAIL {message}", "red")
    print(f"  {item['engine']:<8} {item['check']:<7} {status}")
    if verbose:
        print(
            f"    {item['backend']}  {item['duration_ms']:.1f} ms  "
            f"fallback={'yes' if item['fallback'] else 'no'}  "
            f"index_last_fetched={item['index_last_fetched'] or 'unknown'}"
        )
        for note in item["notes"]:
            print(f"    {note}")


def cmd_doctor(argv: list[str], backends: list[Backend], cli: str | None) -> int:
    parser = argparse.ArgumentParser(prog="cross-engine doctor", description=__doc__)
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show timings, routing and index freshness",
    )
    parser.add_argument(
        "--json", action="store_true", help="emit all diagnostics as JSON"
    )
    parser.add_argument(
        "--research", action="store_true", help="Also check public research providers"
    )
    args = parser.parse_args(argv)
    version = platform.python_version()
    if not args.json:
        print(f"{'python':<15} {version}")
        found = paint(cli, "green") if cli else paint("missing (optional)", "dim")
        print(f"{'searchfox-cli':<15} {found}")
        print("\nlive check (search, find, cat per engine)")
    report = doctor_report(backends, cli)
    if args.research:
        report["checks"].extend(research_checks())
        report["ok"] = all(c["ok"] for c in report["checks"])
    if args.json:
        write_json(report)
    else:
        for item in report["checks"]:
            _print_check(item, args.verbose)
    return 0 if report["ok"] else 1


def research_checks():
    """Opt-in probes, independent of disk cache or credentials."""
    from cross_engine_cache import Cache
    from cross_engine_history import bugs, timeline
    from cross_engine_interop import interop

    cache = Cache(False)

    def probe(item):
        engine, check, provider, job = item
        start = perf_counter()
        result = job()
        error = result.error
        if not error and (not result.rows or result.data.get("partial")):
            error = "empty or incomplete research response"
        return dict(
            engine=engine,
            check=check,
            backend=provider,
            duration_ms=round((perf_counter() - start) * 1000, 3),
            ok=not error,
            error=error,
            detail=f"{len(result.rows)} rows",
            index_last_fetched=None,
            fallback=False,
            notes=result.notes,
        )

    probes = [
        (
            "gecko",
            "interop",
            "wpt.fyi",
            lambda: interop(["gecko"], "resize-observer", 1, cache)[0],
        ),
        (
            "gecko",
            "timeline",
            "web-features + GitHub",
            lambda: timeline("gecko", "ResizeObserver", 3, cache),
        ),
        *(
            (e, "bugs", "Bugzilla", lambda e=e: bugs(e, "WebGPU", "", 1, cache))
            for e in ("gecko", "webkit")
        ),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(probe, probes))


def doctor_report(backends: list[Backend], cli: str | None) -> dict:
    with ThreadPoolExecutor(max_workers=len(backends)) as pool:
        checks = [
            item for group in pool.map(_doctor_engine, backends) for item in group
        ]
    ok = all(item["ok"] for item in checks)
    return dict(
        schema_version=SCHEMA_VERSION,
        python=platform.python_version(),
        searchfox_cli=cli,
        ok=ok,
        checks=checks,
    )
