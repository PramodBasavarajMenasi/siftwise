# Step 6: flaky check

Raw records referenced here are kept locally and are available on request.

Run 2026-12-25.

**Triage:**
- The v0.4.0 server (`siftwise server start --no-migrate`) on the scratch database
  `siftwise_paper` (alembic 0019).
- Endpoint: `POST /repos/{repo}/triage` (a recorded CI run attempt), which only reads.
- Raw responses: `paper-data/raw/triage/rdflib-run999.json`,
  `paper-data/raw/triage/substrate-dd7d5a3.json`.
- History counts below are read-only queries on `siftwise_paper`.

## rdflib: `test.test_sparql.test_service::test_service_with_bound_solutions`

**Correction to the step list:** run 999 (`3.11-windows-latest`) did NOT fail this test. CI run
`33424788867` attempt 1 (commit `5728a77`, PR change `.pre-commit-config.yaml` only) has 18
uploads (runs 999–1016). The test failed in exactly one: **run 1016,
`3.10-ubuntu-latest-extensive-min`**. It passed in the other 17. The replay counts the miss
once, for the CI run attempt (runs 999–1016), which is why 999 was named.

### v0.4.0 triage verdict

| test | variant (run) | verdict | confidence | reason |
|---|---|---|---|---|
| `test_service_with_bound_solutions` | `3.10-ubuntu-latest-extensive-min` (1016) | **unknown** | low | "diff unknown: can't tell if this change caused it" |

Evidence in the response:
- `links_known: false` (backfilled run, `runs.affected` NULL → rule 3).
- `failures_in_window: 2`, last failed 2026-08-28T01:15:28Z.
- Last main pass: run 1521 (`2dc7bc5`, 2026-08-14).
- `flaky_counts` same_commit 0, unrelated_fail_then_pass 0.
- No re-runs.
- Attempt counts: unknown 1, nothing else.

**Why not "flaky":**
- Rule 1 needs a pass of the same commit AND variant before the failure, or a re-run of it.
  The 17 passes at `5728a77` are other variants, and triage compares within one variant (a
  platform difference isn't flakiness).
- The week-4 flaky rule needs runs with change links, and backfilled runs have none.

### History (`siftwise_paper`, all stored results)

- **Outcomes:** 2,782 passed, 4 failed, all 4 with the same message:
  `urllib.error.HTTPError: HTTP Error 503: Service Unavailable` (DBpedia's SPARQL endpoint).

| run | variant | main | commit | started | message |
|---:|---|---|---|---|---|
| 1032 | 3.10-ubuntu-latest-extensive-min | no | 65a66b7 | 2026-08-28 01:15 | HTTP Error 503 |
| 1033 | 3.14-windows-latest | no | 65a66b7 | 2026-08-28 01:15 | HTTP Error 503 |
| 1016 | 3.10-ubuntu-latest-extensive-min | no | 5728a77 | 2026-08-31 18:24 | HTTP Error 503 |
| 978 | 3.10-ubuntu-latest-extensive-min | yes | 581d718 | 2026-09-02 12:48 | HTTP Error 503 |

- At `5728a77` the other 17 legs of the same CI run attempt passed the test.

### 10 local runs at `5728a77`

- **Setup:**
  - A scratch copy of the eval's rdflib clone checked out at `5728a7794d44` (git only in the
    scratch copy), with the scratch venv from step 5.
  - Python 3.12.13; rdflib imported from the clone (7.7.0a0).
  - `pytest -p no:cacheprovider test/test_sparql/test_service.py::test_service_with_bound_solutions`,
    one process per run, network on. The test queries `http://DBpedia.org/sparql` live.
- **Raw:** `paper-data/raw/flaky/rdflib/run-{1..10}.{log,xml}`.

| | passed | failed | skipped |
|---|---:|---:|---:|
| 10 runs, 2026-12-25 02:04:53–02:06:27 UTC | **10** | 0 | 0 |

- Run times were 7.3–9.6 s each.
- The test has no bug the change could have hit: its only failures are DBpedia's 503s, in a
  change that touched only `.pre-commit-config.yaml`. It's a remote-service test. It is
  flaky in CI when DBpedia is unavailable, not reproducibly broken.
- The test only skips on `RemoteDisconnected` and `IncompleteRead`, not on an HTTP 503, so a
  503 fails it.
- 10 passes today say nothing about DBpedia's availability on 2026-08-31.

## substrate: `internal/credbundle::TestLoaderConcurrentHandshakes`

CI run `37702032360` attempt 1, commit `dd7d5a37e0df`, has 2 uploads: run 4219 (`e2e-envoy`, no
failures) and **run 4222 (`unit`)**, which failed this test.

### v0.4.0 triage verdict

| test | variant (run) | verdict | confidence | reason |
|---|---|---|---|---|
| `internal/credbundle::TestLoaderConcurrentHandshakes` | `unit` (4222) | **unknown** | low | "diff unknown: can't tell if this change caused it" |

Evidence in the response:
- `links_known: false` (backfilled, rule 3).
- `failures_in_window: 0`.
- Last main pass: run 4224 (`756c2a5`, 2026-10-07 23:15, eight minutes before the failure).
- `flaky_counts` 0 / 0, no re-runs.
- Attempt counts: unknown 1.

### History (`siftwise_paper`, all stored results)

- **Outcomes:** 787 passed (686 distinct commits), 2 failed (2 commits). The message is only
  `Failed` (go-junit-report keeps no output).

| run | variant | commit | started |
|---:|---|---|---|
| 4222 | unit | dd7d5a3 | 2026-10-07 23:23 |
| 3419 | unit | 68e0cc2 | 2026-10-10 12:24 |

- No re-run of `dd7d5a3`'s `unit` leg is stored, so there's no same-commit pass to make it
  flaky by rule 1.

### 10 local runs at `dd7d5a3`

**Source:**
- The commit's zipball from the GitHub API, extracted into a new scratch directory (Windows
  long-path prefix needed).
- Downloaded without authentication (the repo is public).

**Windows: not runnable, so not counted.**
- `.eval-cache/tools/go` (go1.27.2 windows/amd64) with GOPATH in scratch.
- The test fails at setup: `symlink ..data: ... A required privilege is not held by the
  client.` It builds a Kubernetes-style projected-volume layout with symlinks, which Windows
  won't create without Developer Mode or admin rights.
- That's an environment failure, not an outcome of the test's logic.
- Log: `paper-data/raw/flaky/substrate/windows-run-1.log`.

**Linux, counted:**
- A local throwaway Docker container, `mirror.gcr.io/library/golang:1.27-bookworm` (go1.27.5
  linux/amd64, kernel 6.6.87.2 WSL2, 16 CPUs). The source was mounted read-only and copied
  into the container; the container was removed after.
- One build check, then
  `go test -count=1 -v -run '^TestLoaderConcurrentHandshakes$' ./internal/credbundle` 10
  times. `go.mod` says `go 1.27.0`; `GOTOOLCHAIN=local`.
- CI's exact flags for the `unit` job (e.g. `-race`) aren't stored: MISSING. These runs use
  none.
- Raw: `paper-data/raw/flaky/substrate/linux-run-{1..10}.log`, `linux-summary.txt`.

| | passed | failed |
|---|---:|---:|
| 10 runs, 2026-12-25 02:25:15–02:25:21 UTC | **10** | 0 |

- Each run took 0.14–0.51 s.
- The test is a concurrency test: 4 goroutines × 100 handshakes while another goroutine
  rotates the bundle 25 times. Its own comment documents a transient EINVAL from symlink
  resolution on macOS.
- 2 failures in 789 CI results (0.25%) on unrelated commits, and 0 in 10 local runs, fit a
  rare race. Ten runs can't confirm or rule it out: at a 0.25% failure rate, 10 passes are the
  expected outcome (0.9975^10 = 97.5% chance of 10 passes).

## Summary

| test | v0.4.0 triage | CI history | 10 local runs |
|---|---|---|---|
| rdflib `test_service_with_bound_solutions` (run 1016, `5728a77`) | unknown, low (diff unknown: backfilled, no links) | 4 failures / 2,786, all `HTTP Error 503` from DBpedia; the 17 other legs of the same attempt passed | 10 passed, 0 failed (live DBpedia) |
| substrate `TestLoaderConcurrentHandshakes` (run 4222, `dd7d5a3`) | unknown, low (diff unknown: backfilled, no links) | 2 failures / 789, message `Failed` | Linux: 10 passed, 0 failed. Windows: can't run (symlink privilege) |

- Neither verdict is wrong under triage's rules: with no stored change links, "unknown"
  is the designed answer ("never guess").
- With the `record` step's links, or a `rerun-unknown: 1` re-run, both would likely have
  had evidence. Rule 1 would need a re-run pass; the test files are unrelated to either
  change. NOT measured: no links exist for these runs.

## Other notes

- Kept: `siftwise_paper`, the volume `siftwise-paper-mobx-state`.
- Scratch only: the rdflib scratch clone is now checked out at `5728a77` (it was at a step 5
  commit).
