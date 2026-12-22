- Stdlib-only Python 3.13+, packaged as the `cross-engine` console script (`pyproject.toml`,
  entry `cross_engine:run`). Install for dev: `uv tool install --editable .`. Files:
  - `cross_engine.py`: CLI, `compare`, `doctor`, and the gecko searchfox client.
  - `chromium.py`: Chromium mirror client (Sourcegraph, GitHub) and CLI, for blink/chromium.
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
- `chromium.py` keeps the CLI and formatting from upstream (fork at `~/perf/chromium-search`)
  but not its source.chromium.org client. Don't add that client back (`docs/modes.md`).
- `compare` calls `chromium.search_all` and `webkit.search_files` from threads. Use a
  `file:^dir/` filter there. The standalone `--path` prefix is context-local.
- Bare text in a chromium query is a regex (`query_for_chromium` escapes terms).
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
