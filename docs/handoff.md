# Cross-engine 0.3.0 release handoff

Updated 2026-12-17. The original audit fixes are in `b892708` on `main`.
The follow-up changes are in the working tree, including two new test files.
The version remains 0.3.0. No tag, push or publication was made.

**Release recommendation** — Review and commit the follow-up, including
[the process tests](../tests/test_mcp_process.py) and
[the schema check](../tests/check_schema.py). Wait for the required Linux
CI job on that revision before tagging. The live job is advisory. Grimoire
returned 401 during review, so the direct Grimoire probe may still fail.

## What changed

- MCP allows one second for replies after stdin closes, then cancels
  outstanding work. On POSIX, cancellation and timeouts end the worker
  process group. Keep stdin open for long calls. Use `mcp --local-only`
  for offline sessions. Only predefined `PublicNote` values pass through
  as diagnostic notes, including inside brief sections and doctor checks.
- Comparison caching uses structured coverage and error flags. Nested
  searches propagate incomplete evidence. Implementation and specification
  coverage remain independent. Comparison and feature history cache keys
  changed to avoid reusing older incomplete entries.
- CI validates nonempty reports for all 16 comparison modes against the
  [schema](compare.schema.json). Only the validation step uses jsonschema.
  Manual workflow runs include the live research probes.

## Reproduce the checks

Run from the repository root with Python 3.13 or newer.

```sh
python3 -B -m unittest discover -s tests
uvx ruff@0.14.0 check *.py tests/*.py
uvx ruff@0.14.0 format --check *.py tests/*.py
uv run --python 3.13 --with jsonschema==4.26.0 python -m unittest discover -s tests -p check_schema.py
```

All 116 offline tests, the schema check, lint, formatting and an isolated
tool install passed on macOS. The stdio tests use blocking Git and ripgrep
stand-ins to check process IDs, cancellation while queued and JSON-RPC
output. A separate local run against Firefox with real ripgrep exited
in 1.4 seconds on timeout and 1.6 seconds on disconnect, with no remaining
workers or ripgrep processes. Process group checks cover POSIX only.

Optional live checks use public services.

```sh
python3 -B cross_engine.py doctor --research --json
python3 -B cross_engine.py compare --interop /dom/ -L 1 \
  --run-ids 5123086366801920 5099612650864640 5166270543298560
```

All 13 availability and research probes passed. Blink used the mirror
and reported partial search coverage. The pinned WPT runs reproduced
890 shared files and 285 disagreements. Firefox passed 749, Chrome 837
and Safari 655. Including `/html/dom/` incorrectly raised the matched
count to 1,294 in the original audit.

## Follow-up research

- On Firefox `88ca974fc8f1`, local `--diff HTMLVideoElement` found
  `requestPictureInPicture()` in Gecko and the specification. The reference
  included four files, including `picture-in-picture.idl`. IDL comparison
  covers declared member names. Mixins, inheritance, signatures and exposure
  still need separate work.
- On that checkout, `compare --local --engines gecko --gecko-root ~/firefox4
  --perf IntersectionObserver -L 5` took 2.9 seconds. The prior checkout
  measured 3.3 seconds after the original audit fixes. Hardware and
  filesystem caches affect timing. The search was sampled.
- For `dom/base/DOMIntersectionObserver.cpp`, the exact-path ownership
  check matched the Bugzilla component in `dom/base/moz.build` at line 9.
  No formal reviewer rule was found. Inspect subjects in scoped history,
  since matches can include reverts and test names. Chromium history can
  start after a feature shipped.
