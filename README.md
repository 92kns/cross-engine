# cross-engine

Compare Gecko, Blink and WebKit implementations, performance tests, IDL and
observed WPT results. Research a feature from the CLI or an MCP client, using
public sources or your local checkouts.

```
$ cross-engine compare --idl ResizeObserverEntry
...
member                     spec    gecko   blink   webkit
target                     yes     yes     yes     yes
contentRect                yes     yes     yes     yes
borderBoxSize              yes     yes     yes     yes
contentBoxSize             yes     yes     yes     yes
devicePixelContentBoxSize  yes     yes     yes     -

$ cross-engine compare --wpt css/css-anchor-position/anchor-animation-dynamic-default.html
== gecko  1 test/subtest(s) expected not to pass
testing/web-platform/meta/.../anchor-animation-dynamic-default.html.ini:3: Animation with anchor() responds to position-anchor change: expected: FAIL

== blink  no matching expectations or failure baseline found

== webkit  baseline: 0 failing, 1 passing subtests
```

Stdlib-only Python 3.13+, no dependencies.

| Engine | Backend |
| --- | --- |
| `gecko` (`firefox`) | [searchfox](https://searchfox.org/firefox-main/) for search and find, GitHub (`mozilla-firefox/firefox`) for `cat` and `ls` |
| `blink` | source.chromium.org, search and find scoped to `third_party/blink` |
| `chromium` (`chrome`) | source.chromium.org, all of chromium/src (also `--repo` for depot_tools and others) |
| `webkit` (`safari`) | searchfox (wubkat) on main, Sourcegraph for older refs and rich queries, GitHub for `cat` |

## Install

```
uv tool install git+https://github.com/92kns/cross-engine
cross-engine doctor
```

[uv](https://docs.astral.sh/uv/) picks a suitable Python, puts `cross-engine` in `~/.local/bin` (make sure that is on your `PATH`), and `uv tool upgrade cross-engine` updates it. `pipx install git+https://github.com/92kns/cross-engine` works too.

To hack on it, install from a clone instead, so your edits take effect immediately:

```
git clone https://github.com/92kns/cross-engine
uv tool install --editable ./cross-engine
```

Having `cross-engine` on `PATH` matters for agents: they call it by name, like any installed CLI. Run as `python3 cross_engine.py` or `uv run`, permission systems treat it as arbitrary code and keep asking.

Optional: [searchfox-cli](https://github.com/padenot/searchfox-cli) enables `define`, `calls-to`, `calls-from` and `field-layout` for gecko and webkit, and for gecko also `calls-between`, `can-gc`, `function-at`, `spec-refs`, and `gecko sf <args>`, which passes any searchfox-cli arguments through (for `--blame`, release trees with `-R`, file-type filters). cross-engine looks for it on `PATH`, `~/.mozbuild/bin` and `~/.cargo/bin`.

## Usage

```
cross-engine compare [mode] <query>  # one topic, all three engines
cross-engine gecko <args>            # search, find, cat, ls, define, ...
cross-engine chromium <args>         # search, find, cat, ls, log, repos
cross-engine blink <args>            # like chromium, scoped to third_party/blink
cross-engine webkit <args>           # search, sym, find, cat, ls, define, ...
cross-engine doctor --verbose        # backend health, timing and fallback use
cross-engine cache status            # inspect the optional disk cache
cross-engine mcp                     # serve read-only tools over stdio
```

Use `compare` to see the engines side by side, then the per-engine commands to dig into one.

### compare

| Mode | Shows | Example |
| --- | --- | --- |
| (none) | Code matches, plus "start here" docs and build files | `compare scrollend` |
| `--find` | File and directory names | `compare --find pgo --engines gecko,chromium,webkit` |
| `--defs` | Definitions of a symbol | `compare --defs ResizeObserverEntry` |
| `--flag` | Feature-flag status: on, experimental, or no flag | `compare --flag anchor-position` |
| `--idl` | IDL members per engine, against the spec's IDL | `compare --idl ViewTransition` |
| `--spec` | Code that cites a spec section | `compare --spec 'https://html.spec.whatwg.org/#navigate'` |
| `--wpt` | Each engine's expectations for a WPT test | `compare --wpt resize-observer/observe-001.html` |
| `--news` | Recent commits mentioning a term, or in a directory | `compare --news scrollend --since 3m` |
| `--history` | First and latest commits mentioning a term | `compare --history scrollend` |
| `--perf` | [Performance evidence](#performance-research) | `compare --perf IntersectionObserver` |
| `--interop` | [Observed WPT outcomes](#observed-interoperability) | `compare --interop css/css-anchor-position` |
| `--diff` | [Interface and flag differences](#idl-differences-and-ownership) | `compare --diff ResizeObserver` |
| `--owners` | [Reviewers and components](#idl-differences-and-ownership) | `compare --owners WebGPU` |
| `--timeline` | [Published support and commit evidence](#feature-history-and-public-issues) | `compare --timeline ResizeObserver` |
| `--bugs` | [Issues and commit references](#feature-history-and-public-issues) | `compare --bugs WebGPU --since 3m` |
| `--brief` | One Markdown page: flags, files, definitions, IDL | `compare --brief ResizeObserverEntry` |

Common flags:

- `--engines` takes a comma list (default `gecko,blink,webkit`). `blink` only covers `third_party/blink`, so for build, infra or docs topics use `--engines gecko,chromium,webkit`.
- `-L` takes a positive integer per engine (default 10).
- `--<engine>-path` limits one engine to a directory.
- `--json` for agents (see below).
- `--local` for [offline checkouts](#local-checkouts).
- `--cache` for [repeated public queries](#opt-in-disk-cache).

Engines run in parallel. If one fails, the others still print, and the failure is shown in that engine's header.

#### Code search (no mode)

The query has to be portable across engines: one term, a `"phrase"` or a `/regex/`, plus optional `case:yes`. Each engine gets it in its own syntax. For anything engine-specific (`lang:`, `class:`, `sym --kind`, ...), call that engine directly.

Each engine's header lists up to three "start here" files: docs and build config among the matches (`docs/pgo.md`, `BUILD.gn`, `*.xcconfig`). For "how does X work" questions, those are usually better entry points than the code hits.

Third-party, vendored, generated and tooling code is hidden by default. This covers `third_party/` (except Blink), `Source/ThirdParty/`, `PerformanceTests/`, `Websites/`, dot-directories such as `.agents/`, and searchfox's third-party and generated groups. Each engine's header shows how much was hidden. `--all` shows everything.

#### --flag

Reads each engine's flag file from main: Gecko `StaticPrefList.yaml`, Blink `runtime_enabled_features.json5`, WebKit `UnifiedWebPreferences.yaml`. A flag matches when its name contains the term, ignoring case and punctuation. Real on/off switches are listed first; other prefs show as `(setting)`. When an engine has no match, the feature may have shipped and had its flag removed, or may not exist yet.

#### --idl

Finds `interface X` (including partial interfaces) in each engine's IDL, and lists the members. The `spec` column comes from WPT's `interfaces/*.idl`, which is generated from the spec. A member is shown in color when the engines disagree.

#### --wpt

Takes a test path relative to the WPT root, any engine's path to it, or a wpt.fyi URL. Shows:

- Gecko: `testing/web-platform/meta/<test>.ini` and its non-PASS expectations.
- Blink: `TestExpectations`, `NeverFixTests` and `SlowTests` lines, plus `-expected.txt` baselines and their failing-subtest count.
- WebKit: `TestExpectations` lines, plus the `-expected.txt` baseline's FAIL and PASS counts.

An empty search doesn’t establish that a test passes. A missing metadata file or baseline is reported separately from a failed download.

#### --news, --history

These use GitHub's commit search on `mozilla-firefox/firefox`, `chromium/chromium` and `WebKit/WebKit`. With `--<engine>-path`, `--news` lists commits in that directory instead, filtered to the term (`*` for all). For a path with a search term, Gecko and WebKit check up to three pages
of 100 commits each. Chromium checks up to 100. Local Git filters by message
before the subject check. A full sample is marked partial. Without a token,
GitHub allows 10 searches a minute, and `--history` uses two per engine.

#### --json

Comparison output follows [schema version 1](docs/compare.schema.json).
Consumers should tolerate new optional fields. Check `errors`, `partial` and
`notes` before drawing conclusions. A brief exits nonzero if every section fails.
Single-engine commands keep their native output.

```json
{
  "schema_version": 1,
  "query": {"text": "scrollend", "type": "search", "mode": "term", "case": false},
  "results": [
    {"engine": "gecko", "path": "...", "line": 117, "text": "...", "url": "...",
     "source": "searchfox", "kind": "Definitions (SCROLLEND_LOG)"}
  ],
  "errors": {"webkit": "searchfox unavailable (...)"},
  "notes": {"webkit": ["no searchfox results; checking Sourcegraph (older index)"]},
  "start": {"gecko": ["build/docs/pgo.md"]},
  "summary": {"gecko": "..."}
}
```

`type` is the mode. `line` is 0 for file-name matches and commits. `kind` says what a row is (a searchfox label, `flag`, `setting`, `idl`, `commit`, `metadata`, `expectation`, `baseline`, ...). Modes add fields: `flag`/`value`/`status` for `--flag`, `sha`/`date`/`author`/`subject` for commits, and `members` per engine for `--idl`. `--brief --json` returns `{schema_version, query, spec_idl, engines: {engine: {flags, files, definitions, idl}}}`.

### Using it from an agent

Paste this into your project's `AGENTS.md` or `CLAUDE.md`:

```markdown
## Cross-engine source lookups

`cross-engine` (https://github.com/92kns/cross-engine) answers "how do Gecko, Blink and
WebKit handle X". Prefer it over web searches for engine internals. Add `--json` for
structured output.

- Overview of a feature: `cross-engine compare --brief <Name>`
- Shipped or flagged? `cross-engine compare --flag <feature>`
- API differences: `cross-engine compare --idl <Interface>`
- Why does a WPT test fail only in Firefox? `cross-engine compare --wpt <test path>`
- Where to start reading: `cross-engine compare --find <name> --engines gecko,chromium,webkit`
- Read a file: `cross-engine gecko|chromium|webkit cat <path>`
```

### Per engine

```
cross-engine gecko 'mach python' --path build/pgo
cross-engine gecko find profileserver
cross-engine gecko cat build/pgo/profileserver.py
cross-engine gecko ls build/pgo
cross-engine gecko define 'mozilla::dom::ResizeObserver'
cross-engine blink 'class:ResizeObserver lang:cpp'
cross-engine blink cat third_party/blink/renderer/core/resize_observer/resize_observer.h
cross-engine webkit sym RenderBox --kind class
```

`gecko` search takes searchfox's free text: any words, plus `case:yes`, or a `/regex/`. `gecko ls` uses the GitHub API, which allows 60 listings an hour without a token.

`blink` adds `--path third_party/blink` to search and find unless you pass `--path` or `--repo`.

## Freshness

All three indexes track main, so line numbers can differ by a few hours of commits. searchfox and source.chromium.org are usually hours fresh. webkit falls back to Sourcegraph, which can be days behind, and prints a note when it does.

When source.chromium.org answers 401 (it has since late November 2026), chromium/blink switch to mirrors and print a note: search and find use Sourcegraph's `github.com/chromium/chromium` (slower, 10-30 s a query; `symbol:`, `usage:`, `class:` and `function:` become regex approximations), cat uses raw.githubusercontent.com, ls uses Gitiles, and log uses the GitHub commits API (60 requests an hour, or set `GITHUB_TOKEN`). Only the default chromium/src repo has a fallback. Older revisions: `chromium cat|ls|log --ref <ref>` and `webkit search|cat|ls --ref <ref>`.

## Backend diagnostics

`cross-engine doctor --verbose` shows the backend, elapsed time, fallback use,
and index timestamp when the provider reports it. `doctor --json` returns the
same diagnostics as a checks array, with durations in milliseconds and null
for unavailable timestamps. An empty probe or failed check exits nonzero.
A working mirror counts as available. Add `--research` to probe aligned WPT
results, web-features, GitHub commit search and both Bugzilla services. These
extra checks use public API quotas.

## Config

| Variable | Default |
| --- | --- |
| `CROSS_ENGINE_GECKO_TREE` | `firefox-main` |
| `CROSS_ENGINE_SEARCHFOX` | `https://searchfox.org` |
| `CROSS_ENGINE_TIMEOUT` | `60` (seconds, gecko) |
| `CR_SEARCH_PROJECT` / `CR_SEARCH_REPO` | `chromium` / `chromium/src` |
| `CR_SEARCH_API_KEY` | built-in key (source.chromium.org; override if it starts returning 401) |
| `CR_SEARCH_DEBUG` | unset (`1` prints raw source.chromium.org responses to stderr) |
| `CR_SEARCH_FALLBACK` | `auto` (mirrors after a 401; `always` skips source.chromium.org, `off` never falls back) |
| `GITHUB_TOKEN` | none (only sent to api.github.com for Chromium mirror history, also accepts GH_TOKEN) |
| `SRC_ACCESS_TOKEN` | none (Sourcegraph token for webkit; raises rate limits) |

Run `cross-engine chromium -h` or `cross-engine webkit -h` for the rest.

## Local checkouts

Set `CROSS_ENGINE_GECKO_ROOT`, `CROSS_ENGINE_CHROMIUM_ROOT` (also used for
Blink) or `CROSS_ENGINE_WEBKIT_ROOT`. Paths point to source roots. Override
with `--gecko-root`, `--blink-root`, `--chromium-root`, `--webkit-root` or
`--root` for single-engine commands.

```sh
cross-engine compare --local --engines gecko --gecko-root ~/firefox IntersectionObserver
cross-engine compare --local --allow-remote --find WebGPU
cross-engine gecko --local cat dom/webidl/ResizeObserver.webidl
```

`--local` is offline. Only `--allow-remote` in compare sends the query to
engines without a configured root. Invalid configured roots remain errors.
Search, find, cat and ls read the working tree, including uncommitted files.
Repository-relative paths exclude symlinks, VCS metadata and common build outputs.
Search uses ripgrep when available, with a Python fallback. Local definitions
are approximate. Local comparison also supports flag, IDL, spec links, brief
and path-scoped news (requires Git). Local `--wpt` reads Gecko metadata or the
top-level Blink/WebKit expectations and generic baseline. Platform overrides
require separate inspection. Remote history and `--ref` are unavailable offline.
Local URLs name the engine and relative path.

## Performance research

`cross-engine compare --perf IntersectionObserver -L 8` ranks benchmark,
instrumentation, implementation and performance-related commit evidence. Each
engine shares its limit across categories. JSON rows include `category` and
`reason`. Use `--local` for working trees, or an engine path to restrict the
search. Performance test directories are searched even when ordinary compare
would hide them. The counts describe returned evidence only.
JSON also reports the sampled searches, available categories and number of
commits inspected. Harness code is distinguished by the reason field. Commit subjects
and source matches cannot establish a measured regression.

## Opt-in disk cache

Add `--cache` to compare or remote cat commands, or set `CROSS_ENGINE_CACHE=1`.
Use `--no-cache` to bypass it. Run `cross-engine cache status` or
`cross-engine cache clear` to manage it. Cached content is stored unencrypted
under `$XDG_CACHE_HOME/cross-engine` (default `~/.cache/cross-engine`), or
`CROSS_ENGINE_CACHE_DIR`. Hits report their age.

Searches expire after 15 minutes, flags, datasets and mutable files after
an hour, and cat requests pinned to a 40-digit commit hash after seven days.
The SQLite store uses a 250 MB limit. Local checkouts, doctor, errors,
reported partial results and authenticated requests bypass storage. Configuring
credentials or nonstandard source hosts disables source caching conservatively.

## Observed interoperability

`cross-engine compare --interop css/css-anchor-position -L 5` compares
[aligned experimental master runs](https://wpt.fyi/) on one WPT revision.
Supply a root-relative directory prefix or test path. For example, `dom`
excludes `html/dom`. To reproduce a comparison, append `--run-ids ID ID ID`
with the three aligned run IDs from an earlier report. Firefox, Chrome and Safari may use
different operating systems. Blink and Chromium both represent Chrome.

The denominator counts files with observed outcomes across every selected
browser. A file passes with PASS, or OK with all reported subtests passing.
Missing, skipped, precondition failures, unknown outcomes and OK files without
subtests are outside that denominator. Disagreements compare file outcomes and
aggregate counts, which cannot identify individual failing assertions. The
limit affects displayed rows only. JSON includes per-engine `interop` totals,
versions, platform, revision, dates and links. Use `--wpt` for expectations.

## IDL differences and ownership

`cross-engine compare --diff ResizeObserver` shows member names from inspected
interfaces and partial declarations, matching flags and the WPT spec copy
when found. JSON `spec_sources` lists the reference checkout and files.
Each side inspects up to 24 distinct remote files and all matching declarations
in those files. An explicit path scopes IDL lookup. Flag registries and ancestor
ownership rules remain repository-wide. `not_seen` describes the inspected files only.
`unknown` marks
missing or incomplete evidence. Signatures, exposure and actual runtime
behavior require separate verification.

`cross-engine compare --owners ResizeObserver` selects one likely implementation
file per engine. JSON includes its selection method and alternative candidates.
Pass an exact repository-relative file path to inspect that
file instead. Reports include Chromium OWNERS, literal Gecko moz.build component
rules, applicable CODEOWNERS and WebKit contributor metadata where available.
Lookups are bounded to 12 metadata files. Dynamic rules and complex patterns
may be missed. Recent contributors are listed separately when formal reviewer
rules are missing.

## Feature history and public issues

- `cross-engine compare --timeline ResizeObserver` separates the earliest
  mention returned by GitHub, explicit default-enablement claims in the first
  30 matching commit subjects, and published browser support versions from
  [web-features](https://github.com/web-platform-dx/web-features).
  A version's release date is independent of the rollout date. Commit search
  may omit older history. Ambiguous names and unknowns are reported.
- `cross-engine compare --bugs WebGPU --since 3m` searches Mozilla and WebKit
  Bugzilla by summary and last change. Chromium results are public issue
  references from up to 100 matching GitHub commits, dated by commit. Follow
  the tracker link for direct search. The CLI cannot infer tracker status or
  issue title from a commit. Both modes use public services and require
  online access. Roll commits and address-only matches are excluded from
  these GitHub milestones and linked issues. JSON records whether a subject
  or body matched and includes an excerpt.
  GitHub's unauthenticated commit search quota is shared
  across modes, including two searches per engine for timelines.

## Read-only MCP server

Install the CLI and add this server to a client that supports stdio MCP.
Replace the example path with a trusted source checkout or omit the two root
arguments for public-only use with no root environment variables.

```json
{
  "mcpServers": {
    "cross-engine": {
      "command": "cross-engine",
      "args": ["mcp", "--gecko-root", "/path/to/firefox"]
    }
  }
}
```

The server speaks protocol 2025-06-18 and exposes `compare`, `search`,
`read_file`, `perf`, `interop`, `timeline`, `owners`, `bugs` and `doctor`.
Every call requires `source` set to `local` or `remote`. For example, call
`compare` with the following arguments.

```json
{"source":"local","engines":["gecko"],"mode":"diff","query":"ResizeObserver","limit":5}
```

Client requests cannot configure roots or endpoints. Only expose checkouts
whose contents you trust the client to read, including uncommitted files.
Restart the server to change roots. Local MCP code search accepts literal
terms or quoted phrases. The CLI also supports local regular expressions.
Remote calls send queries to public providers. Doctor, timelines, public
issues and observed WPT results need remote access. The server limits requests
to 64 KiB, results to 50 per engine and file reads to one million characters.
Match excerpts are limited to 600 characters and tool results to 3 MiB.
Use `mcp --local-only` to disable remote access. Tool calls have a 120-second
deadline (change with `--timeout SECONDS`) and accept MCP cancellation.
The server keeps at most two calls running and eight outstanding.
Keep stdin open until you receive all replies. When stdin closes, the server
allows one second for short calls to finish, then cancels outstanding work.
On POSIX, cancellation stops the worker process group, including Git and
ripgrep. The server reserves stdout for protocol messages. Tool responses
include only predefined diagnostics. Use the CLI for detailed provider errors.

Search and comparison accept `paths` keyed by engine and `include_vendored`.
News and bugs accept `since`. Local news requires an engine path. Interop accepts
`run_ids`. File reads accept inclusive, one-based `start_line` and `end_line`,
plus `ref` for remote files.

If the client cannot start the server, verify `cross-engine version` in its
environment or use the absolute executable path. If an engine is unavailable,
run `cross-engine doctor --verbose` and check the report's errors and notes.
For a stale result, retry with `--no-cache` and check the index timestamp.

## License

MIT. `chromium.py` is based on [jclay/chromium-search](https://github.com/jclay/chromium-search) (MIT, Joel Clay). See LICENSE.
