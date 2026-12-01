"""Re-export resolution (#100) on the mutation eval's records, without re-running mutants.

For every change the mutation eval (scripts/eval/mutation.py, #74) sampled, recompute the
selection with ``[python] reexports = "module"`` (what the eval ran) and ``"resolve"``, from
the same history and the change's head commit, and check each recorded mutant against the new
selection:

* **still caught**: a recorded killing test is in the new selection (``WouldRun``);
* **unknown**: caught before, but no recorded killer is selected now. The records hold only the
  killers confirmed before the decision settled (selected candidates first, at most 20), so
  another killer may still be selected: a targeted re-run decides (not done here);
* other outcomes (not killed, full-suite fallbacks) can't change: the narrow graph only drops
  test files, never adds them, and never changes a fallback.

Read-only: the records come from ``--records`` (the eval's state dir for the repo), history
from ``SIFTWISE_DATABASE_URL`` in read-only transactions; ``--src`` must be a SCRATCH clone of
the repo (each change's head is checked out there with ``git checkout -f``).

    python -m scripts.eval.reexports_eval --repo quantumlib/Cirq --records DIR --src CLONE \\
        --out results.jsonl [--extra 8373]
    python -m scripts.eval.reexports_eval --report results.jsonl
"""

from __future__ import annotations

import json
import statistics
import subprocess
import time
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from scripts.eval.mutation import (
    Change,
    change_from_json,
    prepare,
    read_jsonl,
    wilson,
)
from scripts.eval.run_eval import HistoryIndex
from siftwise.config import get_settings
from siftwise.core.selector import Mode, SelectorConfig, WouldRun

app = typer.Typer(add_completion=False)


def git(src: Path, *args: str) -> None:
    # -C the scratch clone: never the siftwise checkout.
    subprocess.run(["git", "-C", str(src), *args], check=True, capture_output=True, timeout=600)


def read_only(url: str) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}options=-c%20default_transaction_read_only%3Don"


def share(selection: Any) -> float:
    if selection.mode is Mode.FULL or not selection.total_known:
        return 100.0
    return float(100 * selection.selected_count / selection.total_known)


def compare(
    session: Session, index: HistoryIndex, change: Change, src: Path, mutants: list[dict[str, Any]]
) -> dict[str, Any]:
    config = SelectorConfig()
    git(src, "checkout", "-q", "-f", "--detach", change.target.commit_sha)
    git(src, "clean", "-q", "-f", "-d", "-x")
    t0 = time.perf_counter()
    old = prepare(session, index, change, src, config, "module")
    t1 = time.perf_counter()
    new = prepare(session, index, change, src, config, "resolve")
    t2 = time.perf_counter()
    would_run = WouldRun(new.selection)
    old_would_run = WouldRun(old.selection)
    checked = []
    for m in mutants:
        killers = list(m.get("killers") or [])
        selected = [k for k in killers if would_run(k)]
        if m["outcome"] == "caught":
            verdict = "still_caught" if selected else "unknown"
        else:
            verdict = m["outcome"]
        checked.append({
            "key": m["key"], "outcome": m["outcome"], "verdict": verdict,
            "killers": killers, "selected_killers_new": selected,
            "killers_selected_old": [k for k in killers if old_would_run(k)],
        })  # fmt: skip
    return {
        "change": change.key,
        "pr": change.target.branch,
        "old": {"mode": old.selection.mode.value, "selected": old.selection.selected_count,
                "total": old.selection.total_known, "share": share(old.selection),
                "files": len(old.selected_files), "time_skipped": old.time_skipped_pct},
        "new": {"mode": new.selection.mode.value, "selected": new.selection.selected_count,
                "total": new.selection.total_known, "share": share(new.selection),
                "files": len(new.selected_files), "time_skipped": new.time_skipped_pct},
        "subset": all(old_would_run(t.test_id) for t in new.selection.tests),
        "seconds": {"module": round(t1 - t0, 1), "resolve": round(t2 - t1, 1)},
        "mutants": checked,
    }  # fmt: skip


@app.command()
def main(
    repo: Annotated[str, typer.Option()] = "",
    records: Annotated[Path | None, typer.Option(help="The eval's state dir for the repo.")] = None,
    src: Annotated[Path | None, typer.Option(help="A SCRATCH clone of the repo.")] = None,
    out: Annotated[Path | None, typer.Option(help="Results, one JSON line per change.")] = None,
    extra: Annotated[list[str] | None, typer.Option(help="PR numbers to add (no mutants).")] = None,
    report: Annotated[Path | None, typer.Option(help="Summarize a results file.")] = None,
) -> None:
    if report is not None:
        for line in report_lines(read_jsonl(report)):
            typer.echo(line)
        return
    assert records and src and out and repo
    commits = [c for c in read_jsonl(records / "commits.jsonl") if c.get("chosen")]
    mutants = read_jsonl(records / "mutants.jsonl")
    changes = {c.key: c for c in (change_from_json(d) for d in
                                  json.loads((records / "changes.json").read_text()))}  # fmt: skip
    keys = [c["key"] for c in commits]
    for pr in extra or []:
        keys += [k for k, c in changes.items() if c.target.branch == f"#{pr}" and k not in keys]
    done = {r["change"] for r in read_jsonl(out)}
    engine = create_engine(read_only(get_settings().database_url))
    with Session(engine) as session:
        repo_id = session.execute(text("SELECT id FROM repos WHERE name = :n"),
                                  {"n": repo}).scalar_one()  # fmt: skip
        index = HistoryIndex(session, repo_id)
        for key in keys:
            if key in done:
                continue
            found = compare(session, index, changes[key], src,
                            [m for m in mutants if m["change"] == key])  # fmt: skip
            found["has_mutants"] = any(c["key"] == key for c in commits)
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(found) + "\n")
            typer.echo(f"{found['pr']}: {found['old']['share']:.1f}% -> "
                       f"{found['new']['share']:.1f}%", err=True)  # fmt: skip


def _ci(k: int, n: int) -> str:
    bounds = wilson(k, n)
    return f"{k} of {n}" + (f" (95% CI {100 * bounds[0]:.1f}-{100 * bounds[1]:.1f}%)"
                            if bounds else "")  # fmt: skip


def report_lines(rows: list[dict[str, Any]]) -> list[str]:
    with_mutants = [r for r in rows if r.get("has_mutants")]
    mutants = [m for r in with_mutants for m in r["mutants"]]
    killed = [m for m in mutants if m["outcome"] in ("caught", "missed")]
    caught_old = [m for m in killed if m["outcome"] == "caught"]
    still = [m for m in killed if m["verdict"] == "still_caught"]
    unknown = [m for m in killed if m["verdict"] == "unknown"]
    selective = [r for r in with_mutants if r["old"]["mode"] == "selective"]

    def med(values: list[float]) -> str:
        return f"{statistics.median(values):.1f}%" if values else "n/a"

    def narrow(r: dict[str, Any], side: str) -> bool:
        return bool(r[side]["mode"] == "selective" and r[side]["share"] < 90)

    old_share = med([r["old"]["share"] for r in selective])
    new_share = med([r["new"]["share"] for r in selective])
    narrow_old = sum(narrow(r, "old") for r in with_mutants)
    narrow_new = sum(narrow(r, "new") for r in with_mutants)

    lines = [
        f"changes with mutants: {len(with_mutants)} ({len(selective)} selective before)",
        f"killed mutants: {len(killed)}; caught by the old selection: "
        f"{_ci(len(caught_old), len(killed))}",
        f"new selection: proven still caught {_ci(len(still), len(killed))}; unknown "
        f"(no recorded killer selected) {len(unknown)}",
        f"share of tests selected (selective before), median: {old_share} -> {new_share}",
        f"narrow selections (selective, < 90% of tests): {narrow_old} -> {narrow_new}",
        f"every new selection within the old one: {all(r['subset'] for r in rows)}",
        "",
        "per change (selective before):",
    ]  # fmt: skip
    for r in sorted(rows, key=lambda r: -r["old"]["share"]):
        if r["old"]["mode"] != "selective":
            continue
        ks = [m for m in r["mutants"] if m["outcome"] in ("caught", "missed")]
        still_here = sum(m["verdict"] == "still_caught" for m in ks)
        tail = (
            f"; killed {len(ks)}, still caught {still_here}"
            if r.get("has_mutants")
            else ("; no mutants")
        )
        lines.append(
            f"  {r['pr']:>7} {r['old']['share']:5.1f}% -> {r['new']['share']:5.1f}% "
            f"({r['old']['selected']:,} -> {r['new']['selected']:,} of {r['old']['total']:,} "
            f"tests; files {r['old']['files']} -> {r['new']['files']}){tail}"
        )
    for m in unknown:
        lines.append(f"  unknown: {m['key']} killers {m['killers'][:3]}")
    return lines


if __name__ == "__main__":
    app()
