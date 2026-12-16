- Stdlib-only Python 3.13+, packaged as the `cross-engine` console script (`pyproject.toml`,
  entry `cross_engine:run`). Install for dev: `uv tool install --editable .`. Files:
  - `cross_engine.py`: CLI, `compare`, `doctor`, and the gecko searchfox client.
  - `chromium.py`: source.chromium.org (Grimoire) client and CLI, for blink/chromium.
    Based on jclay/chromium-search (MIT); keep its header and the LICENSE line.
  - `webkit.py`: WebKit client and CLI (searchfox wubkat first, Sourcegraph fallback,
    GitHub raw for cat).
  - `cross_engine_core.py`: backend protocol, requests, results and execution.
  - `cross_engine_parsers.py`: portable queries, IDL, flag and WPT parsing.
  - `cross_engine_output.py` and `cross_engine_doctor.py`: rendering and diagnostics.
  - `cross_engine_local.py`: offline adapter. Keep local requests offline including nested lookups.
  - `cross_engine_perf.py`, `cross_engine_interop.py`, `cross_engine_diff.py`,
    `cross_engine_owners.py`, `cross_engine_history.py`: research modes.
  - `cross_engine_cache.py`: opt-in SQLite store. Public, complete responses only.
  - `cross_engine_mcp.py`: read-only stdio protocol. Roots are fixed at startup.
  - `tests/test_*.py`: offline tests (mocked HTTP).
- Backend and compare-mode internals: `docs/modes.md`. Read it before changing either.
- `chromium.py` vs upstream (fork at `~/perf/chromium-search`): adds ls/log/repos,
  `--project/--repo/--path`, `main(argv)`/`search_all`/`fetch_history` for compare, and
  `_send_batch` error handling; drops the Windows console setup.
- `compare` calls `chromium.search_all` and `webkit.search_files` from threads. Use a
  `file:^dir/` filter there. Standalone Chromium scope is context-local.
- Grimoire `/batch` calls return 200 with the real status inside. `_send_batch` raises on
  inner errors and retries 401s with a fresh request; `CR_SEARCH_DEBUG=1` prints the raw
  envelope. Look at that before guessing at a failure.
- source.chromium.org 401s (since 2026-11-30) switch chromium/src to the GitHub-mirror
  fallback (`docs/modes.md`); `CR_SEARCH_FALLBACK=off` tests Grimoire alone.
- Grimoire treats bare text as regex (`query_for_chromium` escapes terms) and mishandles
  `(^|...)`, so anchors stay outside groups.
- webkit: Sourcegraph line numbers are 0-based (add 1); raw files need a non-default
  User-Agent. Send raw.githubusercontent.com requests without auth.
- One engine failing becomes an `errors` entry; `compare` still succeeds.
- searchfox robots.txt disallows crawling: on-demand queries only.

## Dev commands

- Format: `uvx ruff@0.14.0 format *.py tests/*.py`
- Lint: `uvx ruff@0.14.0 check *.py tests/*.py`
- Tests: `python3 -m unittest discover -s tests`
- Live check: `cross-engine doctor` (search, find, cat per engine; fails on empty results)
- CI (`.github/workflows/check.yml`) runs all of these; the live job may fail on upstream outages.
