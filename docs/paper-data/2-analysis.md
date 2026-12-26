# Step 2: analysis

Raw records referenced here are kept locally and are available on request.

## 2a. Mutants caught by how much of the suite the selection skipped

Source: the ORIGINAL mutation eval records (Nov 2026, siftwise before v0.4.0), copied unchanged
to `paper-data/raw/mutation-original/<repo>/` (`commits.jsonl`, `mutants.jsonl`):
- rdflib from `.eval-cache/mutation/RDFLib__rdflib/`;
- Cirq and mobx from the Docker volume `siftwise-eval-state`, `/state/mutation/<repo>/`.

Computed by `paper-data/analysis/mutation_thresholds.py`:
- A mutant belongs to the change whose `key` equals its `change`.
- Skipped share **by test count** = 1 - `selected_count` / `total_known`.
- Skipped share **by time** = the change's `time_skipped_pct`, which the eval estimated from
  history durations. It wasn't measured per selection.
- A full-suite selection skips 0%.
- Only decided mutants count, as in the eval's recall: caught or missed. `not_killed` (the full
  suite doesn't kill the mutant) is left out.
- Cell = mutants caught / mutants in changes at or above the threshold.

| repo | skipped share by | all | >= 20% | >= 50% | >= 80% |
|---|---|---:|---:|---:|---:|
| rdflib | test count | 26/26 | 0/0 | 0/0 | 0/0 |
| rdflib | time | 26/26 | 0/0 | 0/0 | 0/0 |
| Cirq | test count | 63/63 | 13/13 | 13/13 | 13/13 |
| Cirq | time | 63/63 | 13/13 | 13/13 | 13/13 |
| mobx | test count | 40/40 | 6/6 | 6/6 | 1/1 |
| mobx | time | 40/40 | 8/8 | 6/6 | 4/4 |
| ktlint | both | MISSING | MISSING | MISSING | MISSING |
| moshi | both | MISSING | MISSING | MISSING | MISSING |
| **total (3 repos, 129 mutants)** | test count | 129/129 | 19/19 | 19/19 | 14/14 |
| **total (3 repos, 129 mutants)** | time | 129/129 | 21/21 | 19/19 | 17/17 |

- ktlint (28 mutants) and moshi (15) are MISSING: their state directories no longer exist
  (`paper-data/1.md`). They weren't re-run, as you asked. The 172 total includes them.
- Missed = 0 everywhere, so every cell is caught = total.
- rdflib: none of the 12 changes skipped as much as 20%. Its selective changes skip at most
  3.5% of tests and 1.2% of time (`#3505`).

### Per change (the changes that have decided mutants)

Same source files. Count = 100 × (1 - selected/total); time = `time_skipped_pct`.

- **rdflib:** 11 changes, 10 selective and 1 full. Count skipped 0.6–3.5%, time 0.24–1.18%.
- **Cirq:** 25 changes, 17 selective and 8 full. Five narrow selections, with 13 mutants among
  them:

  | change | selected / total | count skipped | time skipped | mutants |
  |---|---:|---:|---:|---:|
  | #8388 | 440/41,449 | 98.9% | 98.4% | 2 |
  | #8321 | 1,732/42,080 | 95.9% | 93.5% | 3 |
  | #8265 | 1,710/40,985 | 95.8% | 93.6% | 2 |
  | #8185 | 75/41,410 | 99.8% | 94.0% | 3 |
  | #8244 | 1,705/36,638 | 95.3% | 93.4% | 3 |

  The other 12 selective changes skip 0.5–0.6% by count and 1.29–1.40% by time.
- **mobx:** 17 changes, 12 selective and 5 full.

  | change | selected / total | count skipped | time skipped | mutants |
  |---|---:|---:|---:|---:|
  | #4767 | 203/1,223 | 83.4% | 89.2% | 1 |
  | #4729 | 290/1,293 | 77.6% | 92.1% | 3 |
  | #4709 | 432/1,251 | 65.5% | 77.8% | 2 |
  | #4772 | 1,095/1,235 | 11.3% | 27.5% | 2 |

  The other 8 selective changes skip 2.9–4.8% by count and 8.0–15.1% by time.

The time share is larger than the count share on mobx: the skipped tests are slower than
average. That's why ">= 20%" holds 8 mutants by time but 6 by count (#4772's 2 mutants).

## 2b, 2c, 2d

**From the v0.4.0 replays, run 2026-12-24 (not the original numbers).** The original runs'
per-run records no longer exist (`paper-data/1.md`). The setup, definitions and full tables are
in `paper-data/3.md`. The counts of failures caught match docs/eval-results.md exactly.

### 2b. Recall per failing run

Failing run fully caught = every failure in the run caught.

| | failing runs fully caught | failing selective runs fully caught | source |
|---|---:|---:|---|
| rdflib, 39 failing PR runs | 38 / 39 | 17 / 18 | `raw/rdflib-pr.jsonl` |
| rdflib, main replay (19) | 1 / 1 | 1 / 1 | `raw/rdflib-main.jsonl` |
| substrate PR, no rule (72 failing) | 64 / 72 | 11 / 19 | `raw/substrate-pr-norule.jsonl` |
| substrate PR, e2e rule | 70 / 72 | 18 / 20 | `raw/substrate-pr-e2e.jsonl` |
| substrate PR, both rules | 71 / 72 | 19 / 20 | `raw/substrate-pr-both.jsonl` |
| substrate main, any config (40) | 25 / 25 | 8 / 8 | `raw/substrate-main-*.jsonl` |

### 2c. substrate without rules: the 12 failures missed in selective runs

Source: `raw/substrate-pr-norule.jsonl` (misses) and `raw/substrate-pr-norule.log` (the
diagnoses). Test IDs are without the `github.com/agent-substrate/substrate/` prefix.

| # | run commit | test ID | diagnosis |
|---:|---|---|---|
| 1 | `f44f1c9` | `internal/e2e/suites/egressmitm::TestActorEgressMITMTrust` | flaky / recurring (9 earlier failures) |
| 2 | `f4d3815` | `internal/e2e/suites/egresscredinject::TestActorEgressCredentialInjection` | flaky / recurring (3) |
| 3 | `f4d3815` | `internal/e2e/suites/egresscredinject::TestActorEgressCredentialInjection/https://httpbin.org/headers` | flaky / recurring (3) |
| 4 | `a46d59d` | `internal/e2e/suites/egresscredinject::TestActorEgressCredentialInjection` | flaky / recurring (2) |
| 5 | `a46d59d` | `internal/e2e/suites/egresscredinject::TestActorEgressCredentialInjection/https://httpbin.org/headers` | flaky / recurring (2) |
| 6 | `79a94f1` | `cmd/ateapi/internal/controlapi/functionaltest::TestResumeActor_AteletTransportErrorLeavesActorResuming` | no import edge to `cmd/atecontroller` (declared dependency) |
| 7 | `79a94f1` | `cmd/ateapi/internal/controlapi/functionaltest::TestResumeActor_AteletTransportErrorLeavesActorResuming/caller_deadline` | same |
| 8 | `dd7d5a3` | `internal/credbundle::TestLoaderConcurrentHandshakes` | no import edge to `internal/ateomnet` |
| 9 | `7817cd4` | `internal/e2e/suites/demo::TestMultipleDurableDirLifecycle` | no import edge (e2e suite) |
| 10 | `7817cd4` | `internal/e2e/suites/demo::TestMultipleDurableDirLifecycle/onCommit:Full,_onPause:Full` | same |
| 11 | `6c2d8c7` | `internal/e2e/suites/egressmitm::TestActorEgressMITMTrust` | flaky / recurring (12) |
| 12 | `b123e37` | `internal/e2e/suites/egressmitm::TestActorEgressMITMTrust` | flaky / recurring (9) |

Why the docs explain only 9:
- The docs' misses table counts `TestActorEgressMITMTrust` as "(3 runs)": rows 1, 11 and 12.
- It counts `TestActorEgressCredentialInjection` as "(2 runs)" and leaves out its
  `/https://httpbin.org/headers` subtest rows (3 and 5).
- It gives `TestMultipleDurableDirLifecycle` one row without its subtest (row 10).
- So the docs' rows add up to 3 + 2 + 1 + 2 + 1 = 9, and the 3 subtest failures make 12.

### 2d. The substrate run that went from full to selective with the e2e rule

- **PR mode: `8d75198`** (1 failure, caught either way).
- **Main replay: `288694e`**, the same change merged to main.
- With no rule, both are full because `cmd/snapshot-plugin/main.go` maps to no known test.
- The e2e rule covers that file, so both go selective: 1,557 of 8,373 and 1,562 of 8,341 tests.
- Adding the functionaltest rule changes no run's mode.
- Sources: `raw/substrate-{pr,main}-{norule,e2e,both}.jsonl` and
  `analysis/out-substrate-*-modes.md`.
