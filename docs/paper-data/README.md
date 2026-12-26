# Paper data

Evidence for the siftwise paper. The replays and the testmon comparison ran with siftwise
v0.4.0. Raw records (JSONL, logs, JUnit) are kept locally and are available on request.

- [2-analysis.md](2-analysis.md): mutants caught by share of the suite skipped (original
  mutation eval records, Nov 2026); per-run recall, the 12 substrate misses without rules and
  the run that went from full to selective (v0.4.0 replays, run 2026-12-24). Used by Tables 4-5
  and Sec 4.2-4.3.
- [5-testmon.md](5-testmon.md): siftwise vs pytest-testmon vs the full suite on rdflib (26
  mutants, 11 changes), run 2026-12-25. Used by Table 6 and Sec 4.5.
- [6-flaky-check.md](6-flaky-check.md): the 2 remaining misses (rdflib
  `test_service_with_bound_solutions`, substrate `TestLoaderConcurrentHandshakes`): v0.4.0
  triage verdicts and 10 local runs each, run 2026-12-25. Used by Sec 4.2.
