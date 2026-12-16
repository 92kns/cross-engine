# Cross-engine 0.3.0 release handoff

Updated 2026-12-16. The audit fixes follow `e6bfcc0` on `main`. The version
remains 0.3.0. No tag, push or publication was made during this handoff.

**Start with the release review.** Run `git diff e6bfcc0..HEAD` and read
[the mode notes](modes.md) before editing. The new cases in
[test_regressions.py](../tests/test_regressions.py) reproduce the audit findings.

## Next work, in priority order

1. **Review MCP process cleanup and privacy.** In `cross_engine_mcp.py`, test
   a real client disconnect during a long local search, cancellation while
   queued and a timeout while Git or ripgrep is running. Confirm there are no
   leftover processes, stdout stays valid JSON-RPC and nested diagnostics
   cannot expose absolute paths. Replace free-text note filtering with
   explicit public diagnostics. Use `mcp --local-only` for offline sessions.
2. **Finish tracking incomplete evidence.** `cached_compare` still checks
   warning text alongside structured flags. Give each provider an explicit
   completeness signal before removing that fallback. Test interrupted pages
   and nested searches with a cache spy. An incomplete response must never
   become a cached zero-result answer.
3. **Add the release checks to CI.** Eight sample reports passed manual
   validation against [the schema](compare.schema.json). Automate validation
   with offline fixtures. Keep live research probes optional. Review the
   results and decide whether to tag 0.3.0.

## Reproduce the checks

Run from the repository root with Python 3.13 or newer.

```sh
python3 -B -m unittest discover -s tests
uvx ruff@0.14.0 check *.py tests/*.py
uvx ruff@0.14.0 format --check *.py tests/*.py
python3 -B cross_engine.py doctor --research --json
python3 -B cross_engine.py compare --interop /dom/ -L 1 \
  --run-ids 5123086366801920 5099612650864640 5166270543298560
```

The last run passed 102 offline tests, lint, formatting, an isolated tool
install and 13 live checks. Blink used the mirror after a Grimoire 401.
The pinned WPT runs had 890 shared files and 285 disagreements. Firefox
passed 749, Chrome 837 and Safari 655. Including `/html/dom/` incorrectly
raised the matched count to 1,294 in the original audit.

## Follow-up research

- Check `--diff HTMLVideoElement` for `requestPictureInPicture()` in the
  specification column. IDL comparison covers declared member names.
  Mixins, inheritance, signatures and exposure still need separate work.
- Benchmark `compare --local --engines gecko --gecko-root ~/firefox --perf
  IntersectionObserver -L 5` on another checkout. Firefox `d917e4984763`
  went from about 53 seconds to 3.3 seconds on the audit machine. Treat this
  as a reference measurement. Filesystem caches and hardware affect timing.
- For history and owners, inspect the matched excerpt and candidate paths.
  Chromium history can start after a feature shipped. Ownership discovery
  remains heuristic. Use an exact repository path to verify a reviewer rule.
