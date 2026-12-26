# Step 5: rdflib, the full suite and pytest-testmon

Raw records referenced here are kept locally and are available on request.

Run on this machine (Windows 11, Python 3.12.13, pytest 8.4.2, pytest-testmon 2.4.2),
2026-12-25. siftwise selections are from v0.4.0 with history from `siftwise_paper`.

## Full-suite time

Source: `paper-data/raw/testmon/full.jsonl` (`python -m scripts.eval.testmon_compare --full-runs 3
--full-sha d734a965f…`), log `paper-data/raw/testmon/full.log`.

- **Commit:** `d734a965f207…`, the head of #3477, the newest of the eval's changes.
- **Harness:** the mutation eval's own (`mutation.Pytest`):
  - flags `-m "not (webtest or testcontainer)" --ignore-glob=*test_e2e*`;
  - network blocked, 120 s per test;
  - ONE pytest process.

| run | seconds | tests (JUnit results) | failed |
|---:|---:|---:|---:|
| 1 | 349.1 | 9,599 | 6 |
| 2 | 116.0 | 9,599 | 6 |
| 3 | 125.3 | 9,599 | 6 |
| **median** | **125.3** | | |

- Run 1 was the first after installing (cold disk cache; `PYTHONDONTWRITEBYTECODE=1`, so no
  bytecode cache either).
- The 6 failures fail without any mutant (the eval's "baseline failures": doctests,
  subprocess plugin tests, a network test).
- 9,599 is the local suite with the eval's deselections, not the ~18,000 test IDs CI history
  knows (that's the union of 22 CI legs, including network tests).

## siftwise vs testmon vs the full suite

Script: `scripts/eval/testmon_compare.py` (new; tests in `tests/test_testmon_compare.py`, 11
tests).

Raw records: `paper-data/raw/testmon/changes.jsonl` (one per change),
`paper-data/raw/testmon/mutants.jsonl` (one per mutant), log `compare.log`. The table comes from
`python -m scripts.eval.testmon_compare --out paper-data/raw/testmon --report` and the
per-record script output.

**Inputs:**
- The 26 caught mutants of the ORIGINAL rdflib mutation eval
  (`paper-data/raw/mutation-original/RDFLib__rdflib/`).
- They come from 11 changes. The eval had 12 changes with mutants, but #3484's 3 mutants were
  all `not_killed`, so it has nothing to compare and wasn't run.
- Git ran only in a scratch copy of the eval's rdflib clone.

**Per change:**
1. Seed testmon with the full suite at the base commit.
2. Check out the head, and make siftwise's v0.4.0 selection for the PR. Run its files once
   without a mutant.
3. For each mutant: restore the seeded `.testmondata`, apply the mutant, run `pytest --testmon`.

**Caught:**
- **testmon:** its run included a test that meets the eval's kill rule. It fails with the
  mutant, fails again when re-run with it, and passes without it (`confirm`, the same chunks
  and order of checks as `mutation.decide`).
- **siftwise:** the v0.4.0 selection runs a test the original eval confirmed as a killer. The
  v0.4.0 selections have the same counts as the original eval's for all 11 changes.

| | caught (95% Wilson) | tests run, share of the suite | run time | setup cost |
|---|---:|---:|---:|---|
| full suite | (runs every test) | 100% (9,599) | median 125 s (3 runs, 1 commit) | none |
| siftwise (v0.4.0) | **26 / 26** (87.1–100%) | mean 99.4%, median 99.4% (per change) | median 226 s, mean 195 s (11 runs, 1 per change) | CI's JUnit history in the server; no extra test run |
| pytest-testmon 2.4.2 | **26 / 26** (87.1–100%) | **mean 15.4%, median 6.2%** (per mutant) | **median 75 s, mean 139 s** (26 runs) | a seed run per base commit under testmon: median 360 s, mean 302 s; `.testmondata` median 2.6 MiB (2.58–2.63 MiB) |

### Per change (siftwise and the seed)

| change | siftwise mode | siftwise tests / suite | siftwise run (s) | testmon seed (s) | `.testmondata` (KiB) |
|---|---|---:|---:|---:|---:|
| #3477 | selective | 9,542 / 9,595 (99.4%) | 252.1 | 398.2 | 2,696 |
| #3501 | selective | 9,532 / 9,595 (99.3%) | 141.2 | 198.9 | 2,660 |
| #3478 | selective | 9,531 / 9,595 (99.3%) | 137.3 | 198.6 | 2,688 |
| #3506 | selective | 9,535 / 9,596 (99.4%) | 139.3 | 206.0 | 2,644 |
| #3500 | selective | 9,547 / 9,605 (99.4%) | 226.3 | 278.0 | 2,664 |
| #3431 | selective | 9,543 / 9,607 (99.3%) | 230.1 | 363.9 | 2,660 |
| #3505 | selective | 9,531 / 9,595 (99.3%) | 225.0 | 360.6 | 2,688 |
| #3495 | selective | 9,541 / 9,600 (99.4%) | 226.0 | 363.0 | 2,688 |
| #3504 | selective | 9,535 / 9,597 (99.4%) | 227.2 | 359.7 | 2,680 |
| #3497 | selective | 9,545 / 9,606 (99.4%) | 228.3 | 359.9 | 2,652 |
| #3523 | full | 9,607 / 9,607 (100%) | 117.1 | 232.8 | 2,660 |

### Per mutant (testmon)

| change | mutant | testmon | tests run / suite | run (s) |
|---|---|---|---:|---:|
| #3477 | `rdflib/graph.py:2226` replace_return | caught | 4,507 / 9,595 (47.0%) | 240.3 |
| #3477 | `rdflib/graph.py:2228` negate_condition | caught | 4,492 / 9,595 (46.8%) | 128.7 |
| #3501 | `plugins/serializers/patch.py:72` remove_call | caught | 150 / 9,595 (1.6%) | 18.1 |
| #3501 | `plugins/serializers/patch.py:69` negate_condition | caught | 150 / 9,595 (1.6%) | 18.2 |
| #3501 | `plugins/serializers/patch.py:70` remove_call | caught | 150 / 9,595 (1.6%) | 18.1 |
| #3478 | `xsd_datetime.py:650` replace_return | caught | 102 / 9,595 (1.1%) | 20.5 |
| #3478 | `xsd_datetime.py:98` flip_comparison | caught | 102 / 9,595 (1.1%) | 18.6 |
| #3506 | `plugins/parsers/notation3.py:1589` negate_condition | caught | 3,316 / 9,596 (34.6%) | 392.8 |
| #3500 | `namespace/__init__.py:910` negate_condition | caught | 1,479 / 9,605 (15.4%) | 73.4 |
| #3500 | `namespace/__init__.py:910` flip_comparison | caught | 1,479 / 9,605 (15.4%) | 73.3 |
| #3500 | `namespace/__init__.py:911` replace_return | caught | 1,479 / 9,605 (15.4%) | 77.0 |
| #3431 | `plugins/serializers/nt.py:93` negate_condition | caught | 849 / 9,607 (8.8%) | 96.1 |
| #3431 | `plugins/serializers/nt.py:99` flip_comparison | caught | 849 / 9,607 (8.8%) | 94.8 |
| #3431 | `plugins/serializers/nt.py:108` replace_return | caught | 849 / 9,607 (8.8%) | 175.8 |
| #3505 | `container.py:164` negate_condition | caught | 31 / 9,595 (0.3%) | 25.5 |
| #3505 | `container.py:75` remove_call | caught | 31 / 9,595 (0.3%) | 25.1 |
| #3505 | `container.py:164` flip_comparison | caught | 31 / 9,595 (0.3%) | 25.1 |
| #3495 | `plugins/parsers/jsonld.py:275` negate_condition | caught | 344 / 9,600 (3.6%) | 34.2 |
| #3495 | `plugins/parsers/jsonld.py:97` replace_return | caught | 345 / 9,600 (3.6%) | 91.9 |
| #3495 | `plugins/parsers/jsonld.py:84` remove_call | caught | 345 / 9,600 (3.6%) | 91.4 |
| #3504 | `plugins/serializers/turtle.py:479` negate_condition | caught | 190 / 9,597 (2.0%) | 31.4 |
| #3504 | `plugins/serializers/longturtle.py:333` flip_comparison | caught | 190 / 9,597 (2.0%) | 30.7 |
| #3497 | `plugins/parsers/notation3.py:1434` negate_condition | caught | 1,937 / 9,606 (20.2%) | 897.7 |
| #3497 | `plugins/parsers/notation3.py:1434` flip_comparison | caught | 1,937 / 9,606 (20.2%) | 620.1 |
| #3497 | `plugins/parsers/notation3.py:1434` flip_comparison | caught | 3,406 / 9,606 (35.5%) | 96.0 |
| #3523 | `plugins/shared/jsonld/context.py:451` negate_condition | caught | 9,607 / 9,607 (100%) | 198.8 |

Paths are under `rdflib/`.

## Caveats (read before quoting times)

- **Machine speed changed during the run.** The same kind of run took about 140 s in one
  period and about 226 s in another (siftwise's 99.3–99.4% runs cluster at 137–141 s and
  225–252 s), and seed runs went from about 200 s to about 360 s.
  - The laptop also slept at least once (about 30 minutes with no progress).
  - The monotonic clock leaves sleep out, but power and thermal states changed speed.
  - So compare times only within a change, where runs were minutes apart: siftwise's run vs
    that change's testmon runs. Treat cross-change medians as ±60% numbers.
  - The full-suite median (125 s) was measured in a fast period. siftwise's median of 226 s
    for 99.4% of the suite is that noise, not extra work.
- **Mutant run times include the mutant's own effect.** The two 620–898 s testmon runs
  (#3497) are mutants that make parsing loop until the per-test timeout (120 s). Any tool that
  runs those tests pays that.
- **testmon's cost:**
  - It needs its database from a run at (or near) the base commit. That run is traced by
    coverage: median 360 s here, against 116–125 s for a plain full run in a fast period.
  - It's not free on CI: `.testmondata` (2.6 MiB here) has to be cached between CI runs, and
    every merge to main changes what the next PR's base needs.
  - siftwise needs no extra run: it reads the JUnit results CI already uploads.
- **testmon needs `--testmon-forceselect` here.**
  - testmon turns its selection OFF whenever `-m` or `-k` is given, and rdflib's
    deselection of network tests uses `-m`.
  - A first attempt without the flag ran every test for every mutant. Its records are kept as
    `paper-data/raw/testmon/*.invalid-no-forceselect` and aren't in any number above.
  - Found from testmon's own header: "selection automatically deactivated because -m was used".
- **testmon still ran a lot for central code:** 46.8–47.0% of tests for `graph.py`, 34.6–35.5%
  for the N3 parser, and 100% for #3523. #3523's diff changes `pyproject.toml`, `uv.lock` and
  `test/conftest.py`. Which of those made testmon run everything wasn't checked.
- **Sample:** 26 mutants, one repo; 26/26 for both tools means the 95% interval is
  87.1–100% for each. It doesn't show which tool misses more.
- **Test counts are JUnit results** (skipped and xfail included), the same for every column.
