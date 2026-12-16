# Cross-engine research toolkit

Help browser engineers and coding agents find implementations, performance tests,
differences, release evidence and maintainers across engines. Prioritize performance
research and local development.

Keep Python 3.13+, the standard library, the console entry point, existing CLI
syntax, aliases and JSON fields. Preserve concurrent, independent engine results,
the Chromium mirror fallback, licenses and attribution. Only query external
services on demand. Introduce separate models, execution, backend adapters and
renderers incrementally while retaining the existing clients.

## Milestones and review checklist

Run continuously, test each milestone and make short local commits. Update this checklist, architecture
notes, agent instructions and user documentation as the interfaces change.
Do not push or publish.

- [x] **1. Foundation (High).** Capture regression fixtures first. Extract shared
  models, execution and rendering. Add a typed backend interface for search,
  find, file reads, listings and history with declared capabilities and explicit
  request configuration. Isolate concurrent scopes. Add schema_version 1 and a
  JSON Schema for comparison output including brief. Add doctor --json and
  --verbose for availability, timing, fallback, errors and index freshness
  where known. Keep non-blocking Grimoire CI.
- [x] **2. Local checkouts (Medium).** Support single-engine search, find, cat,
  ls and applicable comparisons. Configure CROSS_ENGINE_{GECKO,CHROMIUM,WEBKIT}_ROOT
  with per-invocation engine root overrides for worktrees. Blink shares
  Chromium's checkout and scope. --local guarantees offline operation and
  reports missing engines. Only --local --allow-remote can query missing
  engines online. Use optional rg acceleration with a stdlib fallback. Read
  working changes, skip VCS metadata, build artifacts and binaries. Constrain
  paths and symlinks to the checkout. Report local provenance and revision when
  available. Reject unsupported revisions.
- [x] **3. Performance evidence (High).** compare --perf IntersectionObserver
  returns ranked benchmarks (Talos, Raptor, Gecko performance, Blink perf,
  Chromium perf tooling and WebKit PerformanceTests), instrumentation (markers,
  tracing, telemetry, histograms and timing), implementation entry points and
  regression-related commits. Use engine-specific paths and signatures, normalize
  CamelCase, snake_case and hyphenated names, search normally hidden benchmark
  trees explicitly, deduplicate locations and favor exact matches. Balance
  categories within -L per engine. Include category, reason and source in JSON.
  Report unavailable history as partial. Source matches cannot establish
  performance regressions. Dashboard metrics are outside this release.
- [x] **4. Persistent cache (Medium).** Opt in with --cache or CROSS_ENGINE_CACHE=1,
  override with --no-cache. Add cache status and cache clear. SQLite in user
  cache storage, keyed by backend, endpoint, query, scope, revision and format.
  Successful public responses only. Exclude credentials, authenticated responses,
  errors, partial results and local content. Use 15 minutes for searches, one
  hour for mutable files and datasets, seven days for immutable revisions.
  Bound to 250 MB with LRU eviction, tolerate concurrency and failures, report
  age and provenance. Doctor always bypasses cache.
- [x] **5. WPT interoperability (High).** compare --interop accepts test paths
  or directory prefixes. Select aligned Firefox, Chrome and Safari experimental
  master runs from wpt.fyi, query explicit IDs and report versions, OS, dates,
  revision and links. Separate file outcomes and subtest counts. Distinguish
  skipped, missing, timeout, crash and error outcomes. Highlight disagreements
  with shared-coverage denominators. Separate empty, unknown and zero passes.
  Keep --wpt for repository expectations.
- [x] **6. Differences and ownership (Medium).** compare --diff reuses IDL
  (including partial interfaces), flags and specification references. Show
  common members, differences and unknowns, distinguishing incomplete evidence.
  compare --owners resolves implementation paths, applicable Chromium OWNERS,
  moz.build components, CODEOWNERS and WebKit metadata including parent rules.
  Link evidence and separate recent contributors from formal owners.
- [x] **7. Timelines and bugs (High).** compare --timeline combines earliest
  GitHub commit mentions, verified enablement evidence and web-features support
  versions with release dates. Resolve normalized names, expose ambiguity and
  unknown dates. Keep mentions distinct from introduction. compare --bugs
  supports --since, public Mozilla and WebKit Bugzilla REST, and public Chromium
  issue references in matching commits plus a tracker search link. Label linked
  issue coverage as incomplete until direct search is supported. Normalize
  ID, title, status, date, source and URL where available.
- [x] **8. MCP and release (High).** cross-engine mcp serves read-only JSON-RPC
  over stdio with the same services and versioned results. Expose comparison,
  search, file, performance, interoperability, timeline, ownership, bug and
  health tools. Explicit online requests and startup-configured local roots only.
  Prevent arbitrary filesystem access, execution or URL fetching. Reserve stdout
  for protocol messages. Document agent setup, examples, troubleshooting and
  limitations. Verify wheel installation and prepare 0.3.0 after review.

## Verification and handoff

Keep the 28 baseline offline tests passing. Run Ruff format checks, lint, offline
tests, wheel installation and relevant live smoke checks each milestone. Separate
optional live availability from deterministic CI. Exercise IntersectionObserver,
ResizeObserver, WebGPU, CSS anchor positioning and a local Firefox checkout where
applicable.

1. Existing CLI and JSON compatibility, partial failures and concurrent isolation.
2. Temporary roots, modified files, traversal, symlinks, missing roots and no network.
3. Ranking, normalization, categories, deduplication and hidden benchmarks.
4. Expiry, invalidation, races, credential exclusion and offline recovery.
5. Run alignment, missing browsers, divergent outcomes, zero subtests and partial coverage.
6. Partial interfaces, missing evidence, nested owners and component assignments.
7. Ambiguous features, unknown dates, rate limits and duplicate issues.
8. MCP initialization, discovery, calls, malformed requests and root isolation.

## Current state

All eight milestones implemented locally. Version 0.3.0 is ready for review.
No tag, push or publication has been performed.

- M1 preserved baseline behavior, added schema fixtures and passed nine live
  probes. Blink required its mirror while Grimoire returned 401.
- M2 confirmed offline Firefox working-tree searches and isolated root tests.
- M3 verified ranking fixtures and live IntersectionObserver searches.
- M4 checked expiry, concurrent access, offline hits, bypass and eviction.
- M5 compared 566 CSS anchor test files, 565 shared in the sampled run.
- M6 verified local Firefox ResizeObserver declarations, flags, components
  and contributors. Live diff found four shared member names.
- M7 checked public timelines and issues. Chromium indexed history can start
  after published support. Linked bugs are incomplete.
- M8 verified a clean wheel installation, comparison schema samples, MCP
  lifecycle, CLI parity, configured file reads and rejected escapes.

Release review should account for source indexing delays, approximate ownership
rules, aggregate WPT counts and the distinction between commit mentions and
published release evidence.
