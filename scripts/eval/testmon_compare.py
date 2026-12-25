"""siftwise vs pytest-testmon vs the full suite, on the rdflib mutation eval's caught mutants.

    python -m scripts.eval.testmon_compare --mutation-state <rdflib state dir> \\
        --clone <scratch copy of the eval's rdflib clone> --out <results dir>
    python -m scripts.eval.testmon_compare ... --full-runs 3   # the full suite only, timed
    python -m scripts.eval.testmon_compare --out <results dir> --report

Reads the mutation eval's ``commits.jsonl`` / ``mutants.jsonl`` (scripts/eval/mutation.py) and
takes every change with a caught mutant. Per change, in the clone (never the siftwise
checkout):

1. Base commit: install the package, run the whole suite with ``--testmon`` to seed testmon's
   database (seed time, ``.testmondata`` size), and keep a copy of that database.
2. Head commit (the PR, as the eval mutates it): install again; siftwise's selection for the
   change (``mutation.prepare``: history from SIFTWISE_DATABASE_URL, before the head) and one
   unmutated run of its files (time, tests).
3. Each caught mutant: put the seeded database back (each mutant is independent of the
   others), apply the mutant, run ``pytest --testmon``, then the eval's kill rule on what that
   run failed: a test kills the mutant if it fails with it, fails again when re-run with it, and
   passes without it (``confirm``). Caught = testmon's run included a killing test. siftwise
   caught = a test the eval confirmed as a killer is one the selection runs.

Every pytest run goes through ``mutation.Pytest`` with the eval's flags (network blocked,
per-test timeout, the profile's deselections), in ONE process (testmon tracks one process), so
the full suite, siftwise's run and testmon's runs are timed alike. Results are appended as JSONL
(``changes.jsonl``, ``mutants.jsonl``, ``full.jsonl``), so a stopped run resumes; the
venv, work files and seeded databases go next to the clone (``scratch``).
"""

import os
import shutil
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any

import typer

if not __package__:  # run as a file path: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.eval.mutation import (
    CAUGHT,
    CONFIRM_CAP,
    CONFIRM_CHUNK,
    FULL,
    PROFILES,
    Change,
    Pytest,
    RunResult,
    append_jsonl,
    change_from_json,
    ensure_venv,
    executed,
    git,
    install,
    prepare,
    read_jsonl,
    wilson,
)
from scripts.eval.mutators import Mutant
from scripts.eval.run_eval import HistoryIndex
from siftwise.core.selector import SelectorConfig, WouldRun

REPO = "RDFLib/rdflib"
TESTMON_DB = ".testmondata"
TESTMON_TOOL = "pytest-testmon>=2.1,<3"
TESTMON_CAUGHT, TESTMON_MISSED = "caught", "missed"
UNDECIDED, TIMEOUT = "undecided", "timeout"


# --- pure helpers (tested) ----------------------------------------------------------------


def caught_changes(
    commits: Sequence[Mapping[str, Any]], mutants: Sequence[Mapping[str, Any]]
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """The eval's changes that have a caught mutant, each with those mutants, in the order the
    commits file lists them. A change record listed twice: the last wins."""
    by_key = {c["key"]: dict(c) for c in commits if c.get("chosen")}
    caught: dict[str, list[dict[str, Any]]] = {}
    for m in mutants:
        if m["outcome"] == CAUGHT and m["change"] in by_key:
            caught.setdefault(m["change"], []).append(dict(m))
    return [(by_key[k], caught[k]) for k in by_key if k in caught]


def confirm_order(failed: Iterable[str], known_killers: Iterable[str]) -> list[str]:
    """Candidates to check, the eval's confirmed killers first (most likely to settle it),
    then the rest, each group sorted; at most CONFIRM_CAP."""
    known = set(known_killers)
    return sorted(set(failed), key=lambda t: (t not in known, t))[:CONFIRM_CAP]


@dataclass(frozen=True)
class Verdict:
    outcome: str  # TESTMON_CAUGHT, TESTMON_MISSED, UNDECIDED or TIMEOUT
    killers: tuple[str, ...] = ()
    unconfirmed: tuple[str, ...] = ()  # failed once, passed when re-run with the mutant
    baseline_failed: tuple[str, ...] = ()  # fail without the mutant too
    not_rerun: tuple[str, ...] = ()  # a re-run didn't execute them


def confirm(
    candidates: Sequence[str],
    rerun: Callable[[list[str], bool], RunResult],
    baseline: dict[str, bool],
) -> Verdict:
    """The eval's kill rule over a run's failed tests: in chunks, re-run with the mutant
    (``rerun(tests, mutant=True)``) and, for those failing again, without it (``baseline``
    caches test -> passed without the mutant). The first confirmed killer settles it: caught.
    No candidate confirmed: missed, unless one couldn't be re-run (undecided)."""
    unconfirmed: list[str] = []
    baseline_failed: list[str] = []
    not_rerun: list[str] = []
    for start in range(0, len(candidates), CONFIRM_CHUNK):
        chunk = list(candidates[start : start + CONFIRM_CHUNK])
        again = rerun(chunk, True)
        if again.timed_out:
            return Verdict(TIMEOUT)
        failed = again.failed
        not_rerun += [t for t in chunk if not executed(again, t)]
        unconfirmed += [t for t in chunk if executed(again, t) and t not in failed]
        unknown = [t for t in chunk if t in failed and t not in baseline]
        if unknown:
            base = rerun(unknown, False)
            if base.timed_out:
                return Verdict(TIMEOUT)
            not_rerun += [t for t in unknown if not executed(base, t)]
            baseline.update((t, t in base.passed) for t in unknown if executed(base, t))
        baseline_failed += [t for t in chunk if t in failed and baseline.get(t) is False]
        killers = tuple(t for t in chunk if t in failed and baseline.get(t))
        if killers:
            return Verdict(TESTMON_CAUGHT, killers, tuple(unconfirmed), tuple(baseline_failed),
                           tuple(not_rerun))  # fmt: skip
    outcome = UNDECIDED if not_rerun else TESTMON_MISSED
    return Verdict(outcome, (), tuple(unconfirmed), tuple(baseline_failed), tuple(not_rerun))


def summary_lines(
    full: Sequence[Mapping[str, Any]],
    changes: Sequence[Mapping[str, Any]],
    mutants: Sequence[Mapping[str, Any]],
) -> list[str]:
    """The comparison table (Markdown) from the JSONL records. Shares are per run, averaged
    over the mutants (testmon) or the changes (siftwise); times are medians."""
    lines = ["| | caught | tests run (mean share) | run time (median) | setup cost |",
             "|---|---:|---:|---:|---|"]  # fmt: skip
    full_s = [r["seconds"] for r in full if not r.get("timed_out")]
    full_tests = [r["tests"] for r in full]
    lines.append(
        "| full suite | - | 100% "
        + (f"({statistics.median(full_tests):,.0f} tests)" if full_tests else "")
        + f" | {_fmt_s(full_s)} | none |"
    )
    decided = [m for m in mutants if m["siftwise_caught"] is not None]
    s_caught = sum(1 for m in decided if m["siftwise_caught"])
    s_share = [c["siftwise_tests"] / c["seed_tests"] for c in changes if c.get("seed_tests")]
    s_time = [c["siftwise_seconds"] for c in changes]
    lines.append(
        f"| siftwise | {s_caught}/{len(decided)} {_ci(s_caught, len(decided))} | "
        f"{_pct(s_share)} | {_fmt_s(s_time)} | history of CI results (no extra run) |"
    )
    t_decided = [m for m in mutants if m["testmon"] in (TESTMON_CAUGHT, TESTMON_MISSED)]
    t_caught = sum(1 for m in t_decided if m["testmon"] == TESTMON_CAUGHT)
    t_share = [m["testmon_tests"] / m["seed_tests"] for m in mutants if m.get("seed_tests")]
    t_time = [m["testmon_seconds"] for m in mutants]
    seeds = [c["seed_seconds"] for c in changes]
    sizes = [c["testmondata_bytes"] for c in changes]
    setup = (
        f"seed run median {_fmt_s(seeds)}, .testmondata median "
        f"{statistics.median(sizes) / 2**20:.1f} MiB"
        if seeds
        else "-"
    )
    lines.append(
        f"| pytest-testmon | {t_caught}/{len(t_decided)} {_ci(t_caught, len(t_decided))} | "
        f"{_pct(t_share)} | {_fmt_s(t_time)} | {setup} |"
    )
    other = len(mutants) - len(t_decided)
    if other:
        lines.append(f"\ntestmon undecided or timed out: {other} (not in its caught figure)")
    return lines


def _fmt_s(values: Sequence[float]) -> str:
    return f"{statistics.median(values):.0f} s" if values else "MISSING"


def _pct(shares: Sequence[float]) -> str:
    return f"{100 * statistics.fmean(shares):.1f}%" if shares else "MISSING"


def _ci(k: int, n: int) -> str:
    interval = wilson(k, n)
    return f"(95% CI {100 * interval[0]:.1f}-{100 * interval[1]:.1f}%)" if interval else ""


def testmon_args(pytest_args: Sequence[str]) -> tuple[str, ...]:
    """The profile's pytest arguments plus testmon's. ``--testmon-forceselect``: testmon turns
    its selection off when ``-m`` or ``-k`` is given (rdflib's profile deselects network tests
    with ``-m``), and would then run every test; this keeps both selections."""
    return (*pytest_args, "--testmon", "--testmon-forceselect")


def scratch(clone: Path) -> Path:
    """Where the venv, pytest work files and seeded databases go: next to the clone, so the
    results directory holds only the JSONL records."""
    return clone.parent / f"{clone.name}-work"


def restore_db(src: Path, seeded: Path) -> None:
    """Put the seeded testmon database back (removing what a later run left)."""
    for path in src.glob(TESTMON_DB + "*"):
        path.unlink()
    for path in seeded.parent.glob(seeded.name + "*"):
        shutil.copy2(path, src / (TESTMON_DB + path.name[len(seeded.name) :]))


# --- runs (need the clone, a venv and the database) ---------------------------------------


def _checkout(src: Path, sha: str) -> None:
    git(src, "checkout", "-q", "-f", "--detach", sha)
    git(src, "clean", "-q", "-f", "-d", "-x", "-e", TESTMON_DB + "*")


def _install(python: Path, src: Path) -> None:
    install(PROFILES[REPO], python, src)
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    subprocess.run(["uv", "pip", "install", "-q", "--python", str(python), TESTMON_TOOL],
                   check=True, env=env, timeout=600)  # fmt: skip


def _suites(
    python: Path, src: Path, work: Path, timeouts: tuple[float, int]
) -> tuple[Pytest, Pytest]:
    profile = PROFILES[REPO]
    testmon = replace(profile, pytest_args=testmon_args(profile.pytest_args))
    run_timeout, test_timeout = timeouts
    return (Pytest(python, src, work / "testmon", testmon, run_timeout, test_timeout, 1),
            Pytest(python, src, work / "plain", profile, run_timeout, test_timeout, 1))  # fmt: skip


def run_full(clone: Path, out: Path, sha: str, runs: int, timeouts: tuple[float, int]) -> None:
    python = ensure_venv(PROFILES[REPO], scratch(clone) / "venv")
    _checkout(clone, sha)
    _install(python, clone)
    _, plain = _suites(python, clone, scratch(clone) / "work", timeouts)
    done = len([r for r in read_jsonl(out / "full.jsonl") if r["sha"] == sha])
    for k in range(done, runs):
        run = plain._pytest([], parallel=False)
        record = {"sha": sha, "run": k + 1, "seconds": round(run.seconds, 1),
                  "tests": len(run.statuses), "failed": len(run.failed),
                  "timed_out": run.timed_out}  # fmt: skip
        append_jsonl(out / "full.jsonl", record)
        typer.echo(f"full suite run {k + 1}: {record}", err=True)


def run_compare(state: Path, clone: Path, out: Path, timeouts: tuple[float, int]) -> None:
    from sqlalchemy import text

    from siftwise.db import get_sessionmaker

    python = ensure_venv(PROFILES[REPO], scratch(clone) / "venv")
    pairs = caught_changes(read_jsonl(state / "commits.jsonl"), read_jsonl(state / "mutants.jsonl"))
    done_changes = {c["key"] for c in read_jsonl(out / "changes.jsonl")}
    done_mutants = {m["key"] for m in read_jsonl(out / "mutants.jsonl")}
    with get_sessionmaker()() as session:
        repo_id = session.execute(
            text("SELECT id FROM repos WHERE name = :n"), {"n": REPO}
        ).scalar_one()
        index = HistoryIndex(session, repo_id)
        config = SelectorConfig()
        for record, mutants in pairs:
            if record["key"] in done_changes and all(m["key"] in done_mutants for m in mutants):
                continue
            change = change_from_json(record)
            _compare_change(change, record, mutants, clone, out, python, session, index, config,
                            timeouts, done_mutants)  # fmt: skip


def _compare_change(
    change: Change,
    record: Mapping[str, Any],
    mutants: Sequence[Mapping[str, Any]],
    src: Path,
    out: Path,
    python: Path,
    session: Any,
    index: HistoryIndex,
    config: SelectorConfig,
    timeouts: tuple[float, int],
    done_mutants: set[str],
) -> None:
    typer.echo(f"\n## {record['pr']} {change.base[:9]}...{change.target.commit_sha[:9]}", err=True)
    seeded = scratch(src) / "seeded" / record["key"].replace("#", "").replace("@", "-") / TESTMON_DB
    work = scratch(src) / "work"
    testmon, plain = _suites(python, src, work, timeouts)
    # 1. seed at the base
    for path in src.glob(TESTMON_DB + "*"):
        path.unlink()
    _checkout(src, change.base)
    _install(python, src)
    seed = testmon._pytest([], parallel=False)
    seeded.parent.mkdir(parents=True, exist_ok=True)
    for path in src.glob(TESTMON_DB + "*"):
        shutil.copy2(path, seeded.parent / (seeded.name + path.name[len(TESTMON_DB) :]))
    size = sum(p.stat().st_size for p in seeded.parent.glob(seeded.name + "*"))
    typer.echo(f"  seed: {seed.seconds:.0f}s, {len(seed.statuses)} tests, {size} bytes", err=True)
    # 2. head: siftwise's selection, one unmutated run of its files
    _checkout(src, change.target.commit_sha)
    _install(python, src)
    prepared = prepare(session, index, change, src, config)
    would_run = WouldRun(prepared.selection)
    plain.selected_files = prepared.selected_files
    sift = (
        plain.run("selected") if prepared.selection.mode.value == "selective" else plain.run(FULL)
    )
    plain.restore()
    change_row = {
        "key": record["key"], "pr": record["pr"], "base": change.base,
        "head": change.target.commit_sha, "seed_seconds": round(seed.seconds, 1),
        "seed_tests": len(seed.statuses), "seed_failed": len(seed.failed),
        "seed_timed_out": seed.timed_out, "testmondata_bytes": size,
        "siftwise_mode": prepared.selection.mode.value,
        "siftwise_selected": prepared.selection.selected_count,
        "siftwise_total_known": prepared.selection.total_known,
        "siftwise_files": len(prepared.selected_files),
        "siftwise_seconds": round(sift.seconds, 1), "siftwise_tests": len(sift.statuses),
        "original_selected": record.get("selected_count"),
        "original_total_known": record.get("total_known"),
    }  # fmt: skip
    append_jsonl(out / "changes.jsonl", change_row)
    typer.echo(f"  siftwise: {change_row['siftwise_mode']}, {len(sift.statuses)} tests, "
               f"{sift.seconds:.0f}s", err=True)  # fmt: skip
    # 3. each caught mutant
    baseline: dict[str, bool] = {}
    for m in mutants:
        if m["key"] in done_mutants:
            continue
        mutant = Mutant.from_json(m["mutant"])
        restore_db(src, seeded)
        testmon.use(mutant)
        try:
            run = testmon.run(FULL)  # nothing named: the whole suite, testmon deselects
        finally:
            testmon.restore()
        if run.timed_out:
            verdict = Verdict(TIMEOUT)
        else:
            plain.use(mutant)
            try:
                verdict = confirm(
                    confirm_order(run.failed, m.get("killers", ())),
                    lambda tests, mutated: plain.tests(tests, mutant=mutated),
                    baseline,
                )
            finally:
                plain.restore()
        known = set(m.get("killers", ())) | set(m.get("selected_killers", ()))
        row = {
            "key": m["key"], "change": record["key"], "mutant": m["mutant"],
            "testmon": verdict.outcome, "testmon_killers": list(verdict.killers),
            "testmon_unconfirmed": list(verdict.unconfirmed)[:20],
            "testmon_not_rerun": list(verdict.not_rerun)[:20],
            "testmon_tests": len(run.statuses), "testmon_failed": len(run.failed),
            "testmon_seconds": round(run.seconds, 1), "seed_tests": len(seed.statuses),
            "original_outcome": m["outcome"],
            # v0.4.0's selection, against the eval's confirmed killers
            "siftwise_caught": any(would_run(t) for t in known) if known else None,
        }  # fmt: skip
        append_jsonl(out / "mutants.jsonl", row)
        done_mutants.add(m["key"])
        typer.echo(f"  {verdict.outcome:>9}  testmon ran {len(run.statuses)} tests in "
                   f"{run.seconds:.0f}s  {mutant.describe()}", err=True)  # fmt: skip
    restore_db(src, seeded)


def main(
    out: Annotated[Path, typer.Option(help="Results directory (the JSONL records).")],
    mutation_state: Annotated[
        Path | None, typer.Option(help="The rdflib mutation eval's state dir (read only).")
    ] = None,
    clone: Annotated[
        Path | None, typer.Option(help="A scratch copy of the eval's rdflib clone (git runs here).")
    ] = None,
    full_runs: Annotated[int, typer.Option(help="Only time the full suite this many times.")] = 0,
    full_sha: Annotated[str | None, typer.Option(help="--full-runs: at this commit.")] = None,
    run_timeout: Annotated[float, typer.Option(help="Seconds per pytest run.")] = 3600,
    test_timeout: Annotated[int, typer.Option(help="Seconds per test.")] = 120,
    report: Annotated[bool, typer.Option("--report", help="Print the table and exit.")] = False,
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    if report:
        for line in summary_lines(read_jsonl(out / "full.jsonl"), read_jsonl(out / "changes.jsonl"),
                                  read_jsonl(out / "mutants.jsonl")):  # fmt: skip
            typer.echo(line)
        return
    if clone is None:
        raise typer.BadParameter("--clone is required")
    timeouts = (run_timeout, test_timeout)
    started = time.perf_counter()
    if full_runs:
        if full_sha is None:
            raise typer.BadParameter("--full-runs needs --full-sha")
        run_full(clone.resolve(), out.resolve(), full_sha, full_runs, timeouts)
    else:
        if mutation_state is None:
            raise typer.BadParameter("--mutation-state is required")
        run_compare(mutation_state, clone.resolve(), out.resolve(), timeouts)
    typer.echo(f"done in {(time.perf_counter() - started) / 60:.1f} min", err=True)


if __name__ == "__main__":
    typer.run(main)
