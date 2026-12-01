"""Data retention (#105): `siftwise server prune` and the scheduled prune (core/retention.py).

These tests commit (prune runs its own transactions): the ``history`` fixture builds one repo's
committed history and removes it afterwards. Times in days: the newest run is on day 400
(yesterday), so a 120-day prune cuts at day 280 and the old CI runs (days 1-8) go.
"""

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from siftwise.api.main import create_app
from siftwise.cli.main import app as cli_app
from siftwise.config import Settings, get_settings
from siftwise.core import retention
from siftwise.core.ci_stats import ci_stats
from siftwise.core.flaky import flaky_tests
from siftwise.core.history import recompute_repo_stats
from siftwise.core.retention import PruneRefused, minimum_days, parse_days, prune
from siftwise.core.selector import SelectorConfig, load_history, select_tests
from siftwise.core.shadow import recall
from siftwise.core.triage import triage_ci_run
from tests.test_triage_db import OTHER, REPO, T0, TEST, F, P, record, sha

EMPTY = "acme/empty"
ADMIN = "admin-s3cret-token"
# Day 400 is yesterday: the dashboard builds periods up to now, so no run may be in the future.
NEWEST = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
SHIFT_HOURS = (NEWEST - T0) / timedelta(hours=1) - 400 * 24
# Small count windows, so the old CI runs aren't all kept by "the newest 500 CI runs".
SMALL_WINDOWS = (("true", 2), ("changed_files_known", 2), ("is_main", 1))
# The selector with the same windows: what prune keeps is exactly what it reads.
SMALL_SELECTOR = SelectorConfig(known_test_runs=2, co_change_runs=2, recent_main_runs=1)
EXPECTED = {
    "runs": 5,  # old-1: 2 legs + attempt 2; old-2; one upload without a CI run ID
    "test_results": 9,
    "changed_files": 5,
    "run_outcomes": 1,
    "run_failures": 1,
    "ci_selections": 2,  # old-1's and an old one with no upload
    "attempt_outcomes": 3,  # old-1 attempts 1 and 2, an old one with no upload
}


def day(n: float) -> float:
    return n * 24 + SHIFT_HOURS  # record() takes hours after T0


def _selection(session: Session, repo_id: int, ci: str, created: float) -> int:
    return int(
        session.execute(
            text(
                "INSERT INTO ci_selections (repo_id, ci_run_id, run_attempt, commit_sha, "
                "created_at, mode, reason, selected_keys, go_selected_keys, go_packages, "
                "python_files, selected_count, total_known, estimated_ms_total, "
                "estimated_ms_would_run) VALUES (:r, :ci, 1, :sha, :at, 'selective', 'x', "
                "'{}', '{}', '{}', '{}', 0, 2, 0, 0) RETURNING id"
            ),
            {"r": repo_id, "ci": ci, "sha": sha(1), "at": T0 + timedelta(hours=created)},
        ).scalar_one()
    )


def _outcome(session: Session, run_id: int, selection_id: int) -> None:
    key = session.execute(text("SELECT id FROM tests WHERE test_id = :t AND repo_id = "
                               "(SELECT repo_id FROM runs WHERE id = :run)"),
                          {"t": TEST, "run": run_id}).scalar_one()  # fmt: skip
    session.execute(
        text(
            "INSERT INTO run_outcomes (run_id, selection_id, failing, flaky) "
            "VALUES (:run, :sel, 1, 0)"
        ),
        {"run": run_id, "sel": selection_id},
    )
    session.execute(
        text(
            "INSERT INTO run_failures (run_id, test_key, verdict, confidence) "
            "VALUES (:run, :k, 'new_regression', 'high')"
        ),
        {"run": run_id, "k": key},
    )


def _attempt(session: Session, repo_id: int, ci: str, attempt: int, computed: float) -> None:
    session.execute(
        text(
            "INSERT INTO attempt_outcomes (repo_id, ci_run_id, run_attempt, computed_at) "
            "VALUES (:r, :ci, :a, :at)"
        ),
        {"r": repo_id, "ci": ci, "a": attempt, "at": T0 + timedelta(hours=computed)},
    )


def _clean(engine: Engine) -> None:
    with Session(engine) as session:
        session.execute(text("DELETE FROM repos WHERE name IN (:a, :b)"), {"a": REPO, "b": EMPTY})
        session.execute(text("DELETE FROM ui_sessions"))
        session.commit()


@pytest.fixture
def history(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    monkeypatch.setattr(retention, "KEPT_WINDOWS", SMALL_WINDOWS)
    _clean(db_engine)
    with Session(db_engine) as s:
        old1 = record(s, commit=1, hour=day(1), ci_run_id="old-1", tests={TEST: F, OTHER: P})
        record(s, commit=1, hour=day(1), ci_run_id="old-1", variant="mac",
               tests={TEST: P, OTHER: P})  # fmt: skip
        record(s, commit=1, hour=day(1.1), ci_run_id="old-1", run_attempt=2,
               tests={TEST: P, OTHER: P})  # fmt: skip
        record(s, commit=2, hour=day(5), branch="pr", ci_run_id="old-2", tests={TEST: P})
        nameless = record(s, commit=3, hour=day(8), ci_run_id="x", tests={TEST: P, OTHER: P})
        s.execute(text("UPDATE runs SET ci_run_id = NULL WHERE id = :i"), {"i": nameless.id})
        record(s, commit=10, hour=day(330), ci_run_id="new-1", tests={TEST: P, OTHER: P})
        new2 = record(s, commit=11, hour=day(360), branch="pr", ci_run_id="new-2",
                      tests={TEST: F, OTHER: P}, changed=["src/cart.py"])  # fmt: skip
        record(s, commit=12, hour=day(390), ci_run_id="new-3", tests={TEST: P, OTHER: P})
        record(s, commit=13, hour=day(400), ci_run_id="new-4", tests={TEST: P, OTHER: F})
        record(s, commit=13, hour=day(400), ci_run_id="new-4", variant="mac",
               tests={TEST: P, OTHER: P})  # fmt: skip
        repo_id = old1.repo_id
        _outcome(s, old1.id, _selection(s, repo_id, "old-1", day(1)))
        _outcome(s, new2.id, _selection(s, repo_id, "new-2", day(360)))
        _selection(s, repo_id, "orphan-old", day(2))
        _selection(s, repo_id, "orphan-new", day(395))
        for ci, attempt, at in (("old-1", 1, 1), ("old-1", 2, 1.1), ("new-2", 1, 360),
                                ("gone-old", 1, 3), ("gone-new", 1, 399)):  # fmt: skip
            _attempt(s, repo_id, ci, attempt, day(at))
        s.execute(text("INSERT INTO repos (name) VALUES (:n)"), {"n": EMPTY})
        now = datetime.now(UTC)
        for name, expires in (("expired", now - timedelta(hours=1)),
                              ("live", now + timedelta(hours=1))):  # fmt: skip
            s.execute(
                text(
                    "INSERT INTO ui_sessions (id_hash, admin_salt, admin_digest, repo, scope, "
                    "csrf, expires_at) VALUES (:h, 's', 'd', '*', 'read', 'c', :e)"
                ),
                {"h": name.ljust(64, "0"), "e": expires},
            )
        recompute_repo_stats(s, repo_id, 90)
        s.commit()
    yield repo_id
    _clean(db_engine)


def table_counts(engine: Engine, repo_id: int) -> dict[str, int]:
    queries = {
        "runs": "SELECT count(*) FROM runs WHERE repo_id = :r",
        "test_results": "SELECT count(*) FROM test_results tr JOIN runs r ON r.id = tr.run_id "
                        "WHERE r.repo_id = :r",
        "changed_files": "SELECT count(*) FROM changed_files c JOIN runs r ON r.id = c.run_id "
                         "WHERE r.repo_id = :r",
        "run_outcomes": "SELECT count(*) FROM run_outcomes o JOIN runs r ON r.id = o.run_id "
                        "WHERE r.repo_id = :r",
        "run_failures": "SELECT count(*) FROM run_failures f JOIN runs r ON r.id = f.run_id "
                        "WHERE r.repo_id = :r",
        "ci_selections": "SELECT count(*) FROM ci_selections WHERE repo_id = :r",
        "attempt_outcomes": "SELECT count(*) FROM attempt_outcomes WHERE repo_id = :r",
        "tests": "SELECT count(*) FROM tests WHERE repo_id = :r",
        "test_stats": "SELECT count(*) FROM test_stats WHERE repo_id = :r",
        "ui_sessions": "SELECT count(*) FROM ui_sessions",
    }  # fmt: skip
    with engine.connect() as conn:
        return {t: int(conn.execute(text(q), {"r": repo_id}).scalar_one())
                for t, q in queries.items()}  # fmt: skip


def ci_keys(engine: Engine, repo_id: int) -> list[str]:
    with engine.connect() as conn:
        return sorted(conn.execute(text(
            "SELECT DISTINCT COALESCE(ci_run_id, 'none') FROM runs WHERE repo_id = :r"
        ), {"r": repo_id}).scalars())  # fmt: skip


def run_prune(engine: Engine, days: int = 120, **kwargs: Any) -> retention.PruneResult:
    return prune(engine, days, window_days=90, **kwargs)


# --- the minimum --------------------------------------------------------------------------------


def test_the_minimum_covers_the_window_the_dashboard_and_the_baseline() -> None:
    assert minimum_days(90) == 120
    assert minimum_days(30) == 120  # the dashboard's 90-day view still needs it
    assert minimum_days(200) == 230
    assert minimum_days(0) is None
    assert parse_days("180d") == 180
    for bad in ("180", "6m", "0d", "-5d", "d"):
        with pytest.raises(ValueError):
            parse_days(bad)


def test_the_minimum_matches_the_dashboards_longest_window() -> None:
    from siftwise.api.dashboard import pages

    assert max(d for d in pages.DAYS if d is not None) == retention.DASHBOARD_LONGEST_DAYS


def test_a_cutoff_under_the_minimum_is_refused_and_deletes_nothing(
    db_engine: Engine, history: int
) -> None:
    before = table_counts(db_engine, history)
    with pytest.raises(PruneRefused, match="shorter than the minimum, 120d"):
        run_prune(db_engine, 119)
    with pytest.raises(PruneRefused, match="SIFTWISE_STATS_WINDOW_DAYS is 0"):
        prune(db_engine, 400, window_days=0)
    assert table_counts(db_engine, history) == before


# --- dry run and prune ---------------------------------------------------------------------------


def test_a_dry_run_counts_and_deletes_nothing(db_engine: Engine, history: int) -> None:
    before = table_counts(db_engine, history)
    lines: list[str] = []

    result = run_prune(db_engine, dry_run=True, repo=REPO, log=lines.append)

    assert table_counts(db_engine, history) == before
    [plan] = result.plans
    assert plan.counts.rows == EXPECTED
    assert [g.key for g in plan.groups][:2] == ["old-1", "old-2"]
    assert plan.oldest_kept == NEWEST - timedelta(days=70)
    assert result.sessions == 1
    assert result.deleted.total == 0
    assert 'the dashboard\'s "all" view and 365-day reports start there' in lines[0]


def test_prune_deletes_old_ci_runs_and_all_their_rows_only(db_engine: Engine, history: int) -> None:
    before = table_counts(db_engine, history)

    result = run_prune(db_engine, repo=REPO)

    assert result.deleted.rows == EXPECTED
    after = table_counts(db_engine, history)
    assert after == {**before, **{t: before[t] - n for t, n in EXPECTED.items()},
                     "ui_sessions": before["ui_sessions"] - 1}  # fmt: skip
    assert ci_keys(db_engine, history) == ["new-1", "new-2", "new-3", "new-4"]
    with db_engine.connect() as conn:
        assert sorted(conn.execute(text(
            "SELECT ci_run_id FROM ci_selections WHERE repo_id = :r"), {"r": history}
        ).scalars()) == ["new-2", "orphan-new"]  # fmt: skip
        assert sorted(conn.execute(text(
            "SELECT ci_run_id FROM attempt_outcomes WHERE repo_id = :r"), {"r": history}
        ).scalars()) == ["gone-new", "new-2"]  # fmt: skip
    # Test keys and stats stay (kept selections refer to keys).
    assert (after["tests"], after["test_stats"]) == (before["tests"], before["test_stats"])


def test_the_selectors_count_windows_are_kept_whatever_their_age(
    db_engine: Engine, history: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The newest 5 CI runs: the 4 new ones and the upload without a CI run ID (day 8), which
    # stays though it's older than the cutoff.
    monkeypatch.setattr(retention, "KEPT_WINDOWS", (("true", 5), ("is_main", 1)))

    run_prune(db_engine, repo=REPO)

    assert ci_keys(db_engine, history) == ["new-1", "new-2", "new-3", "new-4", "none"]
    monkeypatch.setattr(retention, "KEPT_WINDOWS", (("is_main", 6),))  # every main CI run
    run_prune(db_engine, repo=REPO)
    assert ci_keys(db_engine, history) == ["new-1", "new-2", "new-3", "new-4", "none"]


def test_repos_without_old_data_are_left_alone(db_engine: Engine, history: int) -> None:
    run_prune(db_engine)
    before = table_counts(db_engine, history)
    lines: list[str] = []

    def never(_: retention.PruneResult) -> bool:
        raise AssertionError("nothing to delete: no confirmation")

    result = run_prune(db_engine, confirm=never, log=lines.append)

    assert table_counts(db_engine, history) == before
    assert result.deleted.total == 0
    assert any(line == f"{EMPTY}: no runs" for line in lines)
    assert any(line.startswith(f"{REPO}: cutoff") and "nothing to prune" in line
               for line in lines)  # fmt: skip
    with pytest.raises(PruneRefused, match="unknown repo"):
        run_prune(db_engine, repo="acme/nope")


def test_a_refused_confirmation_deletes_nothing(db_engine: Engine, history: int) -> None:
    before = table_counts(db_engine, history)

    result = run_prune(db_engine, repo=REPO, confirm=lambda _: False)

    assert result.dry_run
    assert table_counts(db_engine, history) == before


# --- the data still works ------------------------------------------------------------------------


def snapshot(engine: Engine, repo_id: int) -> dict[str, Any]:
    now = NEWEST + timedelta(days=1)
    with Session(engine) as s:
        recompute_repo_stats(s, repo_id, 90)
        s.commit()
        stats = s.execute(text(
            "SELECT test_id, runs, failures, last_failed_at, flaky_score, "
            "broken_on_main_since_sha, last_seen_run_id FROM test_stats WHERE repo_id = :r "
            "ORDER BY test_id"), {"r": repo_id}).all()  # fmt: skip
        history = load_history(s, REPO, SMALL_SELECTOR)
        assert history is not None
        selection = select_tests(history, ["src/cart.py"], True)
        return {
            "stats": stats,
            "selection": (selection.mode, [(t.test_id, t.reason) for t in selection.tests]),
            "triage": triage_ci_run(s, REPO, "new-4", 1),
            "triage_pr": triage_ci_run(s, REPO, "new-2", 1),
            "flaky": flaky_tests(s, REPO, 90),
            "recall": recall(s, REPO, 90, now),
            "ci": ci_stats(s, REPO, 90, now=now),
        }


def test_selection_triage_flaky_recall_and_ci_stats_are_unchanged_on_the_kept_data(
    db_engine: Engine, history: int
) -> None:
    before = snapshot(db_engine, history)
    assert before["selection"][1]  # something to compare
    assert before["triage"]

    run_prune(db_engine, repo=REPO)

    assert snapshot(db_engine, history) == before


def test_the_dashboard_works_after_a_prune(db_engine: Engine, db_url: str, history: int) -> None:
    run_prune(db_engine, repo=REPO)
    app = create_app(Settings(_env_file=None, database_url=db_url, api_token=ADMIN, dashboard=True))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        form = client.get("/ui/login")
        csrf = form.text.split('name="csrf" value="')[1].split('"')[0]
        assert client.post("/ui/login", data={"token": ADMIN, "csrf": csrf}).status_code == 303
        for path in ("", "/-/runs", "/-/flaky", "/-/ci", "/-/runs/new-4/1"):
            for days in ("all", "90"):
                response = client.get(f"/ui/repos/{REPO}{path}?days={days}")
                assert response.status_code == 200, (path, days, response.text[:500])
        runs = client.get(f"/ui/repos/{REPO}/-/runs?days=all").text
        assert "old-1" not in runs
        assert client.get(f"/ui/repos/{REPO}/-/runs/old-1/1").status_code == 404


# --- safety --------------------------------------------------------------------------------------


def test_two_prunes_never_run_at_once(db_engine: Engine, history: int) -> None:
    before = table_counts(db_engine, history)
    with db_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(4, 0)"))
        other.commit()
        with pytest.raises(PruneRefused, match="another prune is running"):
            run_prune(db_engine, repo=REPO)
        run_prune(db_engine, repo=REPO, dry_run=True)  # a dry run needs no lock
        other.execute(text("SELECT pg_advisory_unlock(4, 0)"))
        other.commit()
    assert table_counts(db_engine, history) == before
    run_prune(db_engine, repo=REPO)  # the lock was released
    assert table_counts(db_engine, history)["runs"] == before["runs"] - EXPECTED["runs"]


def test_a_batch_waits_for_a_rollup_of_its_repo(db_engine: Engine, history: int) -> None:
    errors: list[BaseException] = []
    with db_engine.connect() as rollup:
        rollup.execute(text("SELECT pg_advisory_xact_lock(1, :r)"), {"r": history})

        def pruning() -> None:
            try:
                run_prune(db_engine, repo=REPO)
            except BaseException as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(error)

        thread = threading.Thread(target=pruning)
        thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with db_engine.connect() as watch:
                waiting = watch.execute(text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                )).scalar_one()  # fmt: skip
            if waiting:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("the prune didn't wait for the rollup's lock")
        assert "old-1" in ci_keys(db_engine, history)  # nothing deleted while the rollup runs
        rollup.commit()  # the rollup ends
        thread.join(30)
    assert not errors
    assert "old-1" not in ci_keys(db_engine, history)


def test_a_stopped_prune_resumes_where_it_stopped(
    db_engine: Engine, history: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "BATCH_CI_RUNS", 1)
    real = retention.delete_batch
    calls = 0

    def stopping(*args: Any) -> retention.Counts:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt  # stopped in the second batch
        return real(*args)

    before = table_counts(db_engine, history)
    monkeypatch.setattr(retention, "delete_batch", stopping)
    with pytest.raises(KeyboardInterrupt):
        run_prune(db_engine, repo=REPO)
    # The first batch (old-1, the oldest) is gone whole; the rest is untouched.
    keys = ci_keys(db_engine, history)
    assert "old-1" not in keys and {"old-2", "none"} <= set(keys)

    monkeypatch.setattr(retention, "delete_batch", real)
    result = run_prune(db_engine, repo=REPO)  # the lock was released by the stop

    assert result.batches == 2
    after = table_counts(db_engine, history)
    assert after["runs"] == before["runs"] - EXPECTED["runs"]
    assert after["test_results"] == before["test_results"] - EXPECTED["test_results"]
    assert after["ci_selections"] == before["ci_selections"] - EXPECTED["ci_selections"]
    assert after["attempt_outcomes"] == before["attempt_outcomes"] - EXPECTED["attempt_outcomes"]


def test_batches_stay_under_the_result_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retention, "BATCH_RESULTS", 100)
    groups = [
        retention.CiGroup(f"c{i}", [i], results=n) for i, n in enumerate((60, 30, 20, 500, 5))
    ]

    assert [[g.key for g in b] for b in retention.batches(groups)] == [
        ["c0", "c1"], ["c2"], ["c3"], ["c4"]]  # fmt: skip


# --- CLI and the scheduled prune -----------------------------------------------------------------


@pytest.fixture
def cli_env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SIFTWISE_DATABASE_URL", db_url)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("cli_env")
def test_the_cli_dry_run_confirm_and_yes(db_engine: Engine, history: int) -> None:
    runner = CliRunner()
    before = table_counts(db_engine, history)

    missing = runner.invoke(cli_app, ["server", "prune"])
    assert missing.exit_code == 2
    short = runner.invoke(cli_app, ["server", "prune", "--older-than", "30d"])
    assert short.exit_code == 2 and "minimum, 120d" in short.output
    bad = runner.invoke(cli_app, ["server", "prune", "--older-than", "6m"])
    assert bad.exit_code == 2 and "like 180d" in bad.output
    dry = runner.invoke(cli_app, ["server", "prune", "--older-than", "120d", "--dry-run",
                                  "--repo", REPO])  # fmt: skip
    assert dry.exit_code == 0, dry.output
    assert "dry run: nothing deleted" in dry.output and "5 uploads" in dry.output
    unconfirmed = runner.invoke(cli_app, ["server", "prune", "--older-than", "120d"])
    assert unconfirmed.exit_code == 2 and "without --yes" in unconfirmed.output
    assert table_counts(db_engine, history) == before

    done = runner.invoke(cli_app, ["server", "prune", "--older-than", "120d", "--yes"])

    assert done.exit_code == 0, done.output
    assert "VACUUM FULL" in done.output
    assert table_counts(db_engine, history)["runs"] == before["runs"] - EXPECTED["runs"]


def test_the_scheduled_prune_runs_and_keeps_going(db_engine: Engine, history: int) -> None:
    stop = threading.Event()
    lines: list[str] = []

    def log(line: str) -> None:
        lines.append(line)
        if line.startswith("scheduled prune"):
            stop.set()

    retention.run_scheduled(db_engine, 120, 90, stop, log, first_delay=0, interval=3600)

    assert lines[-1].startswith("scheduled prune done")
    assert "old-1" not in ci_keys(db_engine, history)
    stop.clear()
    lines.clear()
    retention.run_scheduled(db_engine, 30, 90, stop, log, first_delay=0)  # refused: logged
    assert lines == [
        "scheduled prune skipped: --older-than 30d is shorter than the minimum, 120d: the "
        "stats window (SIFTWISE_STATS_WINDOW_DAYS=90) and the dashboard's 90-day view, "
        "whichever is longer, plus the 30 days a time-saved baseline reads before a run"
    ]


@pytest.mark.usefixtures("cli_env")
def test_server_start_refuses_a_retention_under_the_minimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    monkeypatch.setenv("SIFTWISE_RETENTION_DAYS", "60")
    get_settings.cache_clear()
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))

    result = CliRunner().invoke(cli_app, ["server", "start", "--no-migrate"])

    assert result.exit_code == 2
    assert "SIFTWISE_RETENTION_DAYS=60" in result.output and "minimum, 120d" in result.output


@pytest.mark.usefixtures("cli_env")
def test_server_start_schedules_the_prune(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from siftwise.cli import server

    monkeypatch.setenv("SIFTWISE_RETENTION_DAYS", "180")
    get_settings.cache_clear()
    started: list[tuple[str, int, int]] = []
    monkeypatch.setattr(server, "start_scheduled_prune", lambda *a: started.append(a))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)

    result = CliRunner().invoke(cli_app, ["server", "start", "--no-migrate"])

    assert result.exit_code == 0, result.output
    assert [(days, window) for _, days, window in started] == [(180, 90)]
