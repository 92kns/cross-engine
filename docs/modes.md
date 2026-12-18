# How each backend and compare mode works

Read this before changing a backend or a `compare` mode.

## Backends

- gecko: `GET {searchfox}/{tree}/search?q=&path=&case=&regexp=`, `Accept: application/json`.
  Groups (normal/test/third_party/generated; skip `*`-prefixed keys) map a label
  ("Definitions (X)", "Uses (X)", "Textual Occurrences") to files with 1-based `lno`.
- gecko cat: raw.githubusercontent.com `mozilla-firefox/firefox` (no auth). gecko ls: GitHub
  contents API (60/hour unauthenticated). gecko/webkit find: searchfox `q=path:<name>`, which
  returns a "Files" label with no `lines`.
- `SEARCHFOX_CLI_CMDS` (define, calls-*, can-gc, function-at, spec-refs, ...) and `gecko sf`
  (raw passthrough, adds `-R` unless given) go to `searchfox-cli` (optional), argv list, no shell.
- chromium/blink: search, find (`/v1/contents/suggest`) and history go through the `/batch`
  envelope (`chromium._send_batch`); cat and ls use gRPC-web (`fetch_grpc_web`). Search and
  find only cover main; cat/ls/log take `--ref`.
- chromium fallback (`_with_fallback`, `CR_SEARCH_FALLBACK`): a 401 raises
  `GrimoireAuthError`; for chromium/src only, the client then marks Grimoire down for the
  process and uses `mirror_search`/`mirror_find` (Sourcegraph `github.com/chromium/chromium`,
  `translate_query` turns `symbol:` etc. into regexes; timeouts retry once), `mirror_file`
  (raw GitHub), `mirror_directory` (Gitiles `?format=JSON`) and `mirror_history` (GitHub
  commits API, smaller pages on 500). Notes are per-thread (`take_fallback_notes`):
  `run_engine` adds them to the result and relabels rows `github-mirror`; the CLI prints
  them to stderr.

## compare

- Each mode (`MODES`, `cmd_compare`) is one function per engine that returns an
  `EngineResult`, wrapped in `run_engine` so errors become an `errors` entry.
- Vendored code is hidden unless `--all`. Rows carry `vendored` (from `VENDORED_PATH` or
  searchfox's third_party/generated groups), and `run_engine` drops them and notes how many.
  chromium (not blink) adds `-file:third_party/` to the query instead, because vendored LLVM
  copies can fill every page of results.
- "start here" (`DOC_BUILD`, in `run_engine`): docs/build paths among the content hits.
- `--flag` (`flag_engine`): fetches the three flag files whole (`FLAG_FILES`) and parses them
  with small line-based parsers (`gecko_flags` tracks `#if` blocks, `blink_flags` reads
  `name:`/`status:` from JSON5, `webkit_flags` reads top-level keys and `defaultValue`). Status
  meanings are in `GECKO_VALUES`, `BLINK_STATUS`, `WEBKIT_STATUS`. The Blink fetch retries
  once on a 401.
- `--news`/`--history`: GitHub commit search (`commit_search`, `GITHUB_REPOS`); with a path,
  `path_history` (GitHub commits API, or Grimoire history for chromium/blink).
- `--idl`: `IDL_DEF` regex per backend, then `idl_block` + `idl_members` on the fetched file.
  WPT's `interfaces/*.idl` copies are the spec column (`_is_spec_copy`).
- `--spec`: `spec_regex` builds host + `\S*#` + fragment; `_rx` escapes only regex
  metacharacters (some backends reject `\#` and `\-`).
- `--wpt`: `wpt_engine` first checks that the test exists in the engine's WPT copy, then
  reads Gecko meta `.ini`, Blink/WebKit `TestExpectations` and `-expected.txt` baselines.
- `--brief`: runs flags, find, defs and IDL per engine in one thread pool.

## Request and output boundaries

A frozen Request and scoped Backend instances feed the ordered comparison pool.
RemoteBackend delegates to existing clients. Standalone Chromium commands use
a context-local Scope, restored on exit. The process-wide Chromium outage flag
still applies to chromium/src. Use query-level filters in compare workers.
The renderers emit [v1 comparison JSON](compare.schema.json), including a
distinct brief shape. Doctor records routing and index metadata in a per-probe
context, without making extra network requests.

LocalBackend resolves paths under a configured root. The local branch of
execute_mode must never call a remote client, including nested brief or spec
lookups. Only unconfigured engines can opt into remote dispatch with
--local --allow-remote. Local and remote IDL search return candidate paths. Recheck declarations against
the fetched files, combining base and partial declarations within one checkout.
The reference column chooses one checkout, preferring complete coverage. Keep
the implementation and reference completeness flags separate. Explicit engine
paths constrain declarations. Flag registries are global.

Local WPT checks read metadata, top-level expectation lists and generic
baselines through the local backend. Local news applies literal Git message
filtering before limiting results and checks subjects after retrieval.
Gecko and WebKit path searches can inspect up to three GitHub pages.
A full history window must carry a partial warning.

--perf searches normalized feature names in the requested scope and known
benchmark directories. It classifies same-line instrumentation, ranks source
references and interleaves categories. Local or path-scoped history checks
100 recent commits. Online feature history checks 30 matching commit subjects.

--interop requests one set of aligned experimental master runs and maps search
columns by run ID, independent of engine and API order. Explicit --run-ids
selects an aligned trio for replay. Match from the WPT root even for single
directory names, so dom cannot select html/dom. Compute coverage before
trimming rows. Never convert empty coverage into a pass percentage.

--diff combines two independently guarded searches for members and flags.
Absence in a truncated or missing interface stays unknown. --owners resolves
one target per engine and statically reads rules up its ancestor chain.
Never execute checkout build scripts to derive ownership.

--timeline shares in-flight web-features requests across workers, normalizes
keys/names and joins supported versions to release dates. It reports matched
commit evidence independently. --bugs uses Bugzilla REST for Gecko/WebKit and
extracts crbug links and Chromium issue trailers from public GitHub commits.

## CLI and MCP integration

The CLI and MCP use the same validated query and research functions.
Report.as_dict supplies the public JSON representation to both. The MCP adapter
validates explicit tool arguments and passes data directly to services. Keep
stdout reserved for JSON-RPC. Never parse tool arguments as command lines.
Root overrides and --local-only belong to server startup. Real stdio
requests use bounded worker processes so deadlines and cancellation can stop
a blocked provider without interrupting protocol input. After stdin closes,
allow one second for pending replies, then cancel remaining work. POSIX
workers run in their own process groups. Only `PublicNote` constants can
pass through MCP as diagnostic notes. Keep exception details in the CLI.
See the [roadmap](roadmap.md).

Cache public remote comparisons by request, endpoint, engine and configuration.
Authenticated and custom source clients bypass result caching. Each provider
must propagate incomplete results through EngineResult.incomplete or
mark_partial, including timeouts and skipped searches. Check the results of
nested searches before discarding them, especially across worker threads.
`EngineResult.complete` checks errors and both coverage flags. A successful
fallback can still be cached regardless of warning text. Cat uses a
context-local cache switch. Interop and feature history cache validated public
provider payloads, independent of current row limits.
