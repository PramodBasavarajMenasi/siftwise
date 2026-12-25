from pathlib import Path
from typing import Any

from scripts.eval import testmon_compare as tc
from scripts.eval.mutation import CONFIRM_CAP, CONFIRM_CHUNK, RunResult
from siftwise.core.junit import Status


def _run(
    passed: tuple[str, ...] | list[str] = (),
    failed: tuple[str, ...] | list[str] = (),
    timed_out: bool = False,
) -> RunResult:
    statuses = {t: Status.PASSED for t in passed} | {t: Status.FAILED for t in failed}
    return RunResult(statuses, 1.0, timed_out)


def test_caught_changes_keeps_changes_with_a_caught_mutant_and_their_caught_mutants() -> None:
    commits: list[dict[str, Any]] = [
        {"key": "a", "chosen": [1]},
        {"key": "b", "chosen": [1]},
        {"key": "c", "chosen": []},  # no mutants
        {"key": "a", "chosen": [1], "pr": "#2"},  # listed again: the last wins
    ]
    mutants = [
        {"key": "a|1", "change": "a", "outcome": "caught"},
        {"key": "a|2", "change": "a", "outcome": "not_killed"},
        {"key": "b|1", "change": "b", "outcome": "not_killed"},
    ]
    pairs = tc.caught_changes(commits, mutants)
    assert [(c["key"], c.get("pr"), [m["key"] for m in ms]) for c, ms in pairs] == [
        ("a", "#2", ["a|1"])
    ]


def test_confirm_order_puts_known_killers_first_and_caps() -> None:
    assert tc.confirm_order(["z", "b", "a", "b"], ["z"]) == ["z", "a", "b"]
    assert len(tc.confirm_order([f"t{i:04}" for i in range(CONFIRM_CAP + 5)], [])) == CONFIRM_CAP


def test_confirm_a_test_failing_again_and_passing_without_the_mutant_is_a_killer() -> None:
    calls: list[tuple[list[str], bool]] = []

    def rerun(tests: list[str], mutant: bool) -> RunResult:
        calls.append((tests, mutant))
        if mutant:  # a fails again, b passes (flaky), c fails again
            return _run(passed=["b"], failed=["a", "c"])
        return _run(passed=["a"], failed=["c"])  # c fails without the mutant too

    baseline: dict[str, bool] = {}
    verdict = tc.confirm(["a", "b", "c"], rerun, baseline)
    assert verdict.outcome == tc.TESTMON_CAUGHT
    assert verdict.killers == ("a",)
    assert verdict.unconfirmed == ("b",)
    assert verdict.baseline_failed == ("c",)
    assert calls == [(["a", "b", "c"], True), (["a", "c"], False)]
    assert baseline == {"a": True, "c": False}


def test_confirm_no_killer_is_missed_and_a_test_not_rerun_is_undecided() -> None:
    flaky = tc.confirm(["a"], lambda tests, mutant: _run(passed=["a"]), {})
    assert flaky.outcome == tc.TESTMON_MISSED
    assert tc.confirm([], lambda tests, mutant: _run(), {}).outcome == tc.TESTMON_MISSED
    lost = tc.confirm(["a"], lambda tests, mutant: _run(), {})  # no result for a
    assert lost.outcome == tc.UNDECIDED and lost.not_rerun == ("a",)


def test_confirm_uses_the_baseline_cache_and_chunks() -> None:
    tests = [f"t{i:03}" for i in range(CONFIRM_CHUNK + 1)]
    seen: list[int] = []

    def rerun(chunk: list[str], mutant: bool) -> RunResult:
        assert mutant, "the cache answers the baseline"
        seen.append(len(chunk))
        return _run(failed=chunk)

    baseline = {t: False for t in tests[:-1]} | {tests[-1]: True}
    verdict = tc.confirm(tests, rerun, baseline)
    assert verdict.outcome == tc.TESTMON_CAUGHT and verdict.killers == (tests[-1],)
    assert seen == [CONFIRM_CHUNK, 1]


def test_confirm_a_timed_out_rerun_is_a_timeout() -> None:
    assert tc.confirm(["a"], lambda t, m: _run(timed_out=True), {}).outcome == tc.TIMEOUT


def test_summary_lines_reports_each_tool() -> None:
    full = [{"seconds": 100.0, "tests": 1000}, {"seconds": 120.0, "tests": 1000}]
    changes = [{"seed_tests": 1000, "siftwise_tests": 990, "siftwise_seconds": 99.0,
                "seed_seconds": 300.0, "testmondata_bytes": 2 * 2**20}]  # fmt: skip
    mutants: list[dict[str, Any]] = [
        {"siftwise_caught": True, "testmon": "caught", "testmon_tests": 50,
         "testmon_seconds": 20.0, "seed_tests": 1000},
        {"siftwise_caught": True, "testmon": "missed", "testmon_tests": 10,
         "testmon_seconds": 10.0, "seed_tests": 1000},
        {"siftwise_caught": None, "testmon": "undecided", "testmon_tests": 0,
         "testmon_seconds": 5.0, "seed_tests": 1000},
    ]  # fmt: skip
    lines = tc.summary_lines(full, changes, mutants)
    assert "| full suite | - | 100% (1,000 tests) | 110 s | none |" in lines
    assert lines[3].startswith("| siftwise | 2/2 ") and "| 99.0% | 99 s |" in lines[3]
    assert lines[4].startswith("| pytest-testmon | 1/2 ")
    assert "| 2.0% | 10 s | seed run median 300 s, .testmondata median 2.0 MiB |" in lines[4]
    assert lines[-1] == "\ntestmon undecided or timed out: 1 (not in its caught figure)"


def test_summary_lines_without_records_says_missing() -> None:
    lines = tc.summary_lines([], [], [])
    assert "MISSING" in lines[2] and "MISSING" in lines[4]


def test_restore_db_puts_the_seeded_files_back(tmp_path: Path) -> None:
    src, seeded_dir = tmp_path / "src", tmp_path / "seeded"
    src.mkdir()
    seeded_dir.mkdir()
    (seeded_dir / ".testmondata").write_text("seed")
    (seeded_dir / ".testmondata-wal").write_text("wal")
    (src / ".testmondata").write_text("later run")
    (src / ".testmondata-shm").write_text("stale")
    tc.restore_db(src, seeded_dir / ".testmondata")
    assert sorted(p.name for p in src.iterdir()) == [".testmondata", ".testmondata-wal"]
    assert (src / ".testmondata").read_text() == "seed"


def test_scratch_files_go_next_to_the_clone(tmp_path: Path) -> None:
    assert tc.scratch(tmp_path / "rdflib-clone") == tmp_path / "rdflib-clone-work"


def test_testmon_keeps_its_selection_with_the_profiles_marker_filter() -> None:
    args = tc.testmon_args(("-m", "not webtest"))
    assert args == ("-m", "not webtest", "--testmon", "--testmon-forceselect")
