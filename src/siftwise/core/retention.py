"""Data retention: prune old CI runs and every row that belongs to them (#105).

``siftwise server prune --older-than <N>d`` (cli/server.py) and the optional daily prune of
``SIFTWISE_RETENTION_DAYS`` (``siftwise server start``) call ``prune``. Never an API route: a
token must not be able to destroy history.

What goes, per repo:

* **The cutoff** is the repo's newest run minus N days (as the stats window counts back from
  the newest run), so a repo that went quiet keeps its last N days.
* **A CI run goes whole** (every attempt, variant and re-run: ``COALESCE(ci_run_id, 'run:' ||
  id)``), and only when its newest upload is older than the cutoff.
* **Never**: a CI run among the selector's count windows (the repo's newest
  ``co_change_runs`` CI runs, the newest ``co_change_runs`` with a known diff, the newest
  ``recent_main_runs`` main runs: ``selector.recent_ci_runs_sql``, the selector's own
  definition), whatever its age.
* With a CI run go its ``test_results``, ``changed_files``, ``run_outcomes`` and
  ``run_failures``, its ``ci_selections`` and ``attempt_outcomes``; also selections and
  attempt outcomes older than the cutoff whose CI run has no upload at all. Expired
  dashboard sessions go too.
* **Kept**: ``tests`` (kept ``ci_selections`` hold test keys in arrays and JSON, with no
  foreign key), ``test_stats`` / ``test_variant_stats`` (derived from the window, which the
  cutoff never reaches), ``repos``, ``api_tokens``.

``minimum_days``: N must cover every look-back that computes something from history: the
stats window W (rollup, flaky score, triage before a run, outcomes backfill) and the
dashboard's longest fixed view (90 days), plus the 30 days a leg's time-saved baseline reads
before it. W = 0 (all history in the stats) refuses any prune.

Safety: deletes go in batches (at most ``BATCH_CI_RUNS`` CI runs and about
``BATCH_RESULTS`` result rows), one transaction each, holding the repo's rollup lock only for
the batch; a stopped prune resumes by running again (each batch is complete on its own). A
session advisory lock ``PRUNE_LOCK`` keeps two prunes apart.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, Engine, text

from siftwise.core.ci_stats import BASELINE_DAYS
from siftwise.core.history import _ROLLUP_LOCK_NAMESPACE
from siftwise.core.selector import _REPO_RUNS, SelectorConfig, recent_ci_runs_sql

# pg_advisory_lock(namespace, key): 1 = the rollup's, 2 = migrations', 3 = one attempt's
# outcome (core/shadow.py), 4 = prune.
PRUNE_LOCK = (4, 0)
DASHBOARD_LONGEST_DAYS = 90  # api/dashboard/pages.py DAYS' longest fixed window
BATCH_CI_RUNS = 50
BATCH_RESULTS = 200_000
TABLES = (
    "runs",
    "test_results",
    "changed_files",
    "run_outcomes",
    "run_failures",
    "ci_selections",
    "attempt_outcomes",
)
# The selector's count windows: (condition, CI runs) that prune always keeps.
_SELECTOR = SelectorConfig()
KEPT_WINDOWS = (
    ("true", max(_SELECTOR.co_change_runs, _SELECTOR.known_test_runs)),
    ("changed_files_known", _SELECTOR.co_change_runs),
    ("is_main", _SELECTOR.recent_main_runs),
)


class PruneRefused(Exception):
    """The prune can't run as asked (a cutoff too short, an unknown repo, another prune)."""


def minimum_days(window_days: int) -> int | None:
    """The shortest ``--older-than`` allowed, or None when no prune is (W = 0)."""
    if window_days == 0:
        return None
    return max(window_days, DASHBOARD_LONGEST_DAYS) + BASELINE_DAYS


def check_days(days: int, window_days: int) -> None:
    least = minimum_days(window_days)
    if least is None:
        raise PruneRefused(
            "SIFTWISE_STATS_WINDOW_DAYS is 0: the stats read all history, so no run can be "
            "pruned without changing them"
        )
    if days < least:
        raise PruneRefused(
            f"--older-than {days}d is shorter than the minimum, {least}d: the stats window "
            f"(SIFTWISE_STATS_WINDOW_DAYS={window_days}) and the dashboard's "
            f"{DASHBOARD_LONGEST_DAYS}-day view, whichever is longer, plus the "
            f"{BASELINE_DAYS} days a time-saved baseline reads before a run"
        )


def parse_days(value: str) -> int:
    """``"180d"`` -> 180. Only whole days, with the ``d``."""
    raw = value.strip().lower()
    if not raw.endswith("d") or not raw[:-1].isdigit() or int(raw[:-1]) < 1:
        raise ValueError(f"expected a number of days like 180d, got {value!r}")
    return int(raw[:-1])


@dataclass
class Counts:
    rows: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TABLES, 0))

    def add(self, other: Counts) -> None:
        for table, n in other.rows.items():
            self.rows[table] = self.rows.get(table, 0) + n

    @property
    def total(self) -> int:
        return sum(self.rows.values())

    def line(self) -> str:
        return ", ".join(f"{table} {n:,}" for table, n in self.rows.items())


@dataclass
class CiGroup:
    key: str  # ci_run_id, or "run:<id>" for an upload without one
    run_ids: list[int]
    results: int = 0

    @property
    def ci_run_id(self) -> str | None:
        return None if self.key.startswith("run:") else self.key


@dataclass
class RepoPlan:
    repo: str
    repo_id: int
    newest: datetime | None
    cutoff: datetime | None
    groups: list[CiGroup]
    kept_runs: int
    oldest_kept: datetime | None
    counts: Counts

    def describe(self, days: int) -> str:
        if self.newest is None or self.cutoff is None:
            return f"{self.repo}: no runs"
        head = (
            f"{self.repo}: cutoff {self.cutoff:%Y-%m-%d} (newest run {self.newest:%Y-%m-%d} "
            f"minus {days} days)"
        )
        if not self.groups:
            return f"{head}: nothing to prune"
        oldest = f"{self.oldest_kept:%Y-%m-%d}" if self.oldest_kept else "none"
        return (
            f"{head}: {len(self.groups):,} CI runs ({self.counts.rows['runs']:,} uploads) to "
            f"delete, {self.kept_runs:,} uploads kept. Rows: {self.counts.line()}. "
            f'Afterwards the oldest run is {oldest}: the dashboard\'s "all" view and '
            f"365-day reports start there."
        )


@dataclass
class PruneResult:
    plans: list[RepoPlan]
    deleted: Counts = field(default_factory=Counts)
    sessions: int = 0  # expired dashboard sessions (deleted, or to delete in a dry run)
    batches: int = 0
    dry_run: bool = False


# --- planning -----------------------------------------------------------------------------------


def _protected(conn: Connection, repo_id: int) -> list[int]:
    """Run IDs in the selector's count windows: never pruned."""
    kept: set[int] = set()
    for condition, n in KEPT_WINDOWS:
        rows = conn.execute(
            text(
                f"WITH {_REPO_RUNS}, {recent_ci_runs_sql('repo_runs', condition)} "
                "SELECT id FROM recent"
            ),
            {"repo_id": repo_id, "n": n},
        ).scalars()
        kept.update(rows)
    return sorted(kept)


def _selection_filter(alias: str = "s") -> str:
    """ci_selections rows of a pruned CI run, or older than the cutoff with no upload at all;
    never one a kept run's outcome points at (that foreign key would delete the outcome)."""
    return f"""
        {alias}.repo_id = :repo_id
        AND ({alias}.ci_run_id = ANY(:ci_ids)
             OR ({alias}.created_at < :cutoff AND NOT EXISTS (
                    SELECT 1 FROM runs r
                    WHERE r.repo_id = {alias}.repo_id AND r.ci_run_id = {alias}.ci_run_id)))
        AND NOT EXISTS (SELECT 1 FROM run_outcomes o
                        WHERE o.selection_id = {alias}.id AND o.run_id <> ALL(:run_ids))
    """


def _attempt_filter(alias: str = "a") -> str:
    return f"""
        {alias}.repo_id = :repo_id
        AND ({alias}.ci_run_id = ANY(:ci_ids)
             OR ({alias}.computed_at < :cutoff AND NOT EXISTS (
                    SELECT 1 FROM runs r
                    WHERE r.repo_id = {alias}.repo_id AND r.ci_run_id = {alias}.ci_run_id)))
    """


def _params(repo_id: int, cutoff: datetime, groups: Sequence[CiGroup]) -> dict[str, Any]:
    return {
        "repo_id": repo_id,
        "cutoff": cutoff,
        "ci_ids": [g.ci_run_id for g in groups if g.ci_run_id is not None],
        "run_ids": [i for g in groups for i in g.run_ids],
    }


def plan_repo(conn: Connection, repo: str, repo_id: int, days: int) -> RepoPlan:
    newest = conn.execute(
        text("SELECT max(COALESCE(started_at, created_at)) FROM runs WHERE repo_id = :r"),
        {"r": repo_id},
    ).scalar()
    if newest is None:
        return RepoPlan(repo, repo_id, None, None, [], 0, None, Counts())
    cutoff = newest - timedelta(days=days)
    protected = _protected(conn, repo_id)
    rows = conn.execute(
        text(
            """
            SELECT ci_key, array_agg(id ORDER BY id)
            FROM (SELECT id, COALESCE(ci_run_id, 'run:' || id) AS ci_key,
                         COALESCE(started_at, created_at) AS run_at
                  FROM runs WHERE repo_id = :r) s
            GROUP BY ci_key
            HAVING max(run_at) < :cutoff AND NOT (array_agg(id) && CAST(:kept AS bigint[]))
            ORDER BY max(run_at), ci_key
            """
        ),
        {"r": repo_id, "cutoff": cutoff, "kept": protected},
    ).all()
    groups = [CiGroup(key, list(ids)) for key, ids in rows]
    run_ids = [i for g in groups for i in g.run_ids]
    per_run: dict[int, int] = {}
    if run_ids:
        counted = conn.execute(
            text(
                "SELECT run_id, count(*) FROM test_results WHERE run_id = ANY(:ids) GROUP BY run_id"
            ),
            {"ids": run_ids},
        ).all()
        per_run = {int(run_id): int(n) for run_id, n in counted}
    for g in groups:
        g.results = sum(per_run.get(i, 0) for i in g.run_ids)
    counts = _count(conn, repo_id, cutoff, groups, per_run)
    kept = conn.execute(
        text(
            "SELECT count(*), min(COALESCE(started_at, created_at)) FROM runs "
            "WHERE repo_id = :r AND id <> ALL(:ids)"
        ),
        {"r": repo_id, "ids": run_ids},
    ).one()
    return RepoPlan(repo, repo_id, newest, cutoff, groups, kept[0], kept[1], counts)


def _count(
    conn: Connection,
    repo_id: int,
    cutoff: datetime,
    groups: Sequence[CiGroup],
    per_run: dict[int, int],
) -> Counts:
    params = _params(repo_id, cutoff, groups)
    ids = {"ids": params["run_ids"]}

    def scalar(sql: str, values: dict[str, Any]) -> int:
        return int(conn.execute(text(sql), values).scalar() or 0)

    counts = Counts()
    counts.rows.update(
        runs=len(params["run_ids"]),
        test_results=sum(per_run.values()),
        changed_files=scalar("SELECT count(*) FROM changed_files WHERE run_id = ANY(:ids)", ids),
        run_outcomes=scalar("SELECT count(*) FROM run_outcomes WHERE run_id = ANY(:ids)", ids),
        run_failures=scalar("SELECT count(*) FROM run_failures WHERE run_id = ANY(:ids)", ids),
        ci_selections=scalar(
            f"SELECT count(*) FROM ci_selections s WHERE {_selection_filter()}", params
        ),
        attempt_outcomes=scalar(
            f"SELECT count(*) FROM attempt_outcomes a WHERE {_attempt_filter()}", params
        ),
    )
    return counts


def plan(conn: Connection, days: int, repo: str | None = None) -> list[RepoPlan]:
    if repo is None:
        repos = conn.execute(text("SELECT name, id FROM repos ORDER BY name")).all()
    else:
        repos = conn.execute(text("SELECT name, id FROM repos WHERE name = :n"), {"n": repo}).all()
        if not repos:
            raise PruneRefused(f"unknown repo {repo!r}")
    return [plan_repo(conn, name, repo_id, days) for name, repo_id in repos]


def expired_sessions(conn: Connection, now: datetime) -> int:
    return int(
        conn.execute(
            text("SELECT count(*) FROM ui_sessions WHERE expires_at <= :now"), {"now": now}
        ).scalar() or 0
    )  # fmt: skip


# --- deleting -----------------------------------------------------------------------------------


def batches(groups: Sequence[CiGroup]) -> list[list[CiGroup]]:
    """Oldest first: at most ``BATCH_CI_RUNS`` CI runs, and no more than about
    ``BATCH_RESULTS`` result rows (a bigger CI run goes alone)."""
    out: list[list[CiGroup]] = []
    current: list[CiGroup] = []
    rows = 0
    for g in groups:
        if current and (len(current) >= BATCH_CI_RUNS or rows + g.results > BATCH_RESULTS):
            out.append(current)
            current, rows = [], 0
        current.append(g)
        rows += g.results
    if current:
        out.append(current)
    return out


def delete_batch(
    conn: Connection, repo_id: int, cutoff: datetime, batch: Sequence[CiGroup]
) -> Counts:
    """Delete one batch of CI runs and their rows, in one transaction (the caller commits),
    holding the repo's rollup lock so a rollup never reads a half-pruned CI run."""
    conn.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :key)"),
        {"ns": _ROLLUP_LOCK_NAMESPACE, "key": repo_id},
    )
    params = _params(repo_id, cutoff, batch)
    # Only this batch's selections and attempts here; older ones with no upload at all go at
    # the end (delete_orphans), once.
    in_batch = {**params, "cutoff": datetime.min.replace(tzinfo=UTC)}
    ids = {"ids": params["run_ids"]}
    counts = Counts()

    def run(table: str, sql: str, values: dict[str, Any]) -> None:
        counts.rows[table] += conn.execute(text(sql), values).rowcount

    run("run_failures", "DELETE FROM run_failures WHERE run_id = ANY(:ids)", ids)
    run("run_outcomes", "DELETE FROM run_outcomes WHERE run_id = ANY(:ids)", ids)
    run("ci_selections", f"DELETE FROM ci_selections s WHERE {_selection_filter()}", in_batch)
    run("attempt_outcomes", f"DELETE FROM attempt_outcomes a WHERE {_attempt_filter()}", in_batch)
    run("test_results", "DELETE FROM test_results WHERE run_id = ANY(:ids)", ids)
    run("changed_files", "DELETE FROM changed_files WHERE run_id = ANY(:ids)", ids)
    run("runs", "DELETE FROM runs WHERE id = ANY(:ids)", ids)
    return counts


def delete_orphans(conn: Connection, repo_id: int, cutoff: datetime) -> Counts:
    """Selections and attempt outcomes older than the cutoff whose CI run has no upload."""
    params = _params(repo_id, cutoff, [])
    counts = Counts()
    counts.rows["ci_selections"] = conn.execute(
        text(f"DELETE FROM ci_selections s WHERE {_selection_filter()}"), params
    ).rowcount
    counts.rows["attempt_outcomes"] = conn.execute(
        text(f"DELETE FROM attempt_outcomes a WHERE {_attempt_filter()}"), params
    ).rowcount
    return counts


def _try_lock(conn: Connection) -> bool:
    namespace, key = PRUNE_LOCK
    got = conn.execute(
        text("SELECT pg_try_advisory_lock(:ns, :key)"), {"ns": namespace, "key": key}
    ).scalar()
    conn.commit()
    return bool(got)


def _unlock(conn: Connection) -> None:
    namespace, key = PRUNE_LOCK
    conn.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), {"ns": namespace, "key": key})
    conn.commit()


def prune(
    engine: Engine,
    days: int,
    *,
    window_days: int,
    repo: str | None = None,
    dry_run: bool = False,
    confirm: Callable[[PruneResult], bool] | None = None,
    log: Callable[[str], None] = lambda line: None,
    now: datetime | None = None,
) -> PruneResult:
    """Plan, then (unless ``dry_run``, or ``confirm`` says no) delete in batches.

    Raises ``PruneRefused`` for a cutoff under the minimum, an unknown repo, or another prune
    holding the lock. Returns what was deleted (a dry run: what would be, in ``plans``)."""
    check_days(days, window_days)
    now = now or datetime.now(UTC)
    with engine.connect() as lock_conn:
        if not dry_run and not _try_lock(lock_conn):
            raise PruneRefused("another prune is running (it holds the prune lock); try later")
        try:
            with engine.connect() as conn:
                plans = plan(conn, days, repo)
                sessions = expired_sessions(conn, now)
                conn.rollback()
            result = PruneResult(plans, sessions=sessions, dry_run=dry_run)
            for p in plans:
                log(p.describe(days))
            if sessions:
                log(f"expired dashboard sessions: {sessions:,}")
            if dry_run or (not sessions and not any(p.counts.total for p in plans)):
                return result
            if confirm is not None and not confirm(result):
                result.dry_run = True  # nothing deleted
                return result
            _delete(engine, result, now, log)
            return result
        finally:
            if not dry_run:
                _unlock(lock_conn)


def _delete(engine: Engine, result: PruneResult, now: datetime, log: Callable[[str], None]) -> None:
    touched = False
    with engine.connect() as conn:
        for p in result.plans:
            if p.cutoff is None:
                continue
            todo = batches(p.groups)
            for n, batch in enumerate(todo, start=1):
                started = time.monotonic()
                counts = delete_batch(conn, p.repo_id, p.cutoff, batch)
                conn.commit()
                took = time.monotonic() - started
                result.deleted.add(counts)
                result.batches += 1
                touched = True
                log(f"{p.repo}: batch {n}/{len(todo)} ({took:.1f} s): {counts.line()}")
            orphans = delete_orphans(conn, p.repo_id, p.cutoff)
            conn.commit()
            if orphans.total:
                touched = True
                result.deleted.add(orphans)
                log(f"{p.repo}: selections/outcomes with no upload: {orphans.line()}")
        result.sessions = conn.execute(
            text("DELETE FROM ui_sessions WHERE expires_at <= :now"), {"now": now}
        ).rowcount
        conn.commit()
    log(f"deleted: {result.deleted.line()}; expired dashboard sessions {result.sessions:,}")
    if touched:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("ANALYZE " + ", ".join(TABLES)))


# --- scheduled (SIFTWISE_RETENTION_DAYS) --------------------------------------------------------

FIRST_DELAY_S = 600.0  # after `siftwise server start`
INTERVAL_S = 24 * 3600.0


def run_scheduled(
    engine: Engine,
    days: int,
    window_days: int,
    stop: threading.Event,
    log: Callable[[str], None],
    first_delay: float = FIRST_DELAY_S,
    interval: float = INTERVAL_S,
) -> None:
    """Prune every ``interval`` seconds (the first after ``first_delay``) until ``stop`` is
    set. Another replica pruning means this round is skipped; an error is logged, never
    raised (the next round tries again)."""
    delay = first_delay
    while not stop.wait(delay):
        delay = interval
        try:
            result = prune(engine, days, window_days=window_days, log=log)
            log(f"scheduled prune done: {result.deleted.total:,} rows in {result.batches} batches")
        except PruneRefused as refused:
            log(f"scheduled prune skipped: {refused}")
        except Exception as error:  # noqa: BLE001 - a failed round must not stop the server
            log(f"scheduled prune failed: {error!r}")
