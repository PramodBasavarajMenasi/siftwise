"""`siftwise` command-line interface."""

import csv
import io
import json
import math
import os
import posixpath
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from siftwise import __version__, extras
from siftwise.cli import gha, gitlab, server, token
from siftwise.cli.fixtures import fixture_refs
from siftwise.cli.gograph import build_graph, find_go_modules, merge_graphs, run_go_list
from siftwise.cli.javagraph import java_change
from siftwise.cli.jsgraph import Affected, build_js_graph
from siftwise.cli.pygraph import build_py_graph
from siftwise.cli.repoconfig import (
    FILE_NAME,
    SUGGESTED_FLAKY_DAYS,
    KnownFlakyEntry,
    RepoConfig,
    RepoConfigError,
    active_known_flaky,
    known_flaky_entry,
    load_repo_config,
    loads_repo_config,
    read_go_module,
)
from siftwise.core.junit import JUnitParseError, Status, parse_junit
from siftwise.core.risk import OfferedOrder, Order
from siftwise.core.selector import JS_EXTENSIONS, format_duration, is_ignorable, matching_glob

app = typer.Typer(help="Siftwise: test impact analysis for CI.", no_args_is_help=True)
app.add_typer(gha.app, name="gha")
app.add_typer(gitlab.app, name="gitlab")
app.add_typer(server.app, name="server")
app.add_typer(token.app, name="token")
outcomes_app = typer.Typer(help="Run outcomes stored by the server.", no_args_is_help=True)
app.add_typer(outcomes_app, name="outcomes")

# `siftwise select` exit codes, besides 0 (success, including "no tests affected").
EXIT_API_ERROR = 1
EXIT_USAGE = 2
EXIT_FULL_SUITE_NO_COMMAND = 3
# `siftwise triage --fail-on`: a failure got one of the given verdicts.
EXIT_FAIL_ON = 4

VERDICTS = ("new_regression", "pre_existing", "flaky", "unknown")

# --server, else SIFTWISE_SERVER (as for MCP and the Action's steps), else localhost.
DEFAULT_SERVER = "http://localhost:8000"
ServerOption = Annotated[
    str,
    typer.Option(
        help="siftwise server URL (default: SIFTWISE_SERVER, else http://localhost:8000).",
        envvar="SIFTWISE_SERVER",
    ),
]


class KnownFlakySource(StrEnum):
    BASE = "base"
    HEAD = "head"


class SiftwiseError(Exception):
    """The server couldn't be reached, timed out, or answered with an error."""

    def __init__(self, message: str, status: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status, if the server answered
        self.detail = detail  # the answer's JSON "detail", if it had one


def _print_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    show_version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Print the siftwise version and exit (same as `siftwise version`).",
        ),
    ] = False,
) -> None:
    """Siftwise: test impact analysis for CI."""


@app.command()
def version() -> None:
    """Print the siftwise version."""
    typer.echo(__version__)


@app.command("select")
def select_command(
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    base: Annotated[str, typer.Option(help="Base ref to diff against.")] = "main",
    head: Annotated[str, typer.Option(help="Head ref.")] = "HEAD",
    server: ServerOption = DEFAULT_SERVER,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the full API response as JSON.")
    ] = False,
    go_list: Annotated[
        bool,
        typer.Option(help="For Go repos, run `go list` to select tests of dependent packages."),
    ] = True,
    py_imports: Annotated[
        bool,
        typer.Option(
            help="When Python files changed, build a static import graph to select test files "
            "that import changed modules."
        ),
    ] = True,
    js_imports: Annotated[
        bool,
        typer.Option(
            help="When JS/TS (or files JS can import) changed, build a static import graph to "
            "select Jest test files that import changed code."
        ),
    ] = True,
    java_graph: Annotated[
        bool,
        typer.Option(
            help="For Maven/Gradle builds, read the modules and, when Java changed, build a "
            "static dependency graph to select test classes that use changed classes."
        ),
    ] = True,
    order: Annotated[
        OfferedOrder,
        typer.Option(help="'risk': likely failures first; 'default': by path and test ID."),
    ] = OfferedOrder.RISK,
    budget: Annotated[
        str | None,
        typer.Option(
            help="Time budget, an estimated target (not a cap), e.g. 90s, 5m, 1h: run only the "
            "highest-risk selected tests whose estimated time fits. The run may take longer, "
            "and it is NOT a complete check (stderr says what was left out)."
        ),
    ] = None,
) -> None:
    """Print the test command for the changes in BASE...HEAD.

    The command goes to stdout (so `eval "$(siftwise select ...)"` works); the mode and reason go
    to stderr. Needs SIFTWISE_API_TOKEN. Exit codes: 0 ok (stdout is empty if no tests are
    affected), 1 API error, 2 usage error, 3 full suite needed but no command is known.
    """
    budget_seconds = None
    if budget is not None:
        try:
            budget_seconds = parse_budget(budget)
        except ValueError as exc:
            _err(f"error: {exc}")
            raise typer.Exit(EXIT_USAGE) from exc
    token = _token()
    try:
        body = selection_request(repo, base, head, go_list=go_list, py_imports=py_imports,
                                 js_imports=js_imports, java_graph=java_graph,
                                 order=Order(order.value),
                                 budget_seconds=budget_seconds)  # fmt: skip
    except RepoConfigError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_USAGE) from exc
    try:
        result = post_select(server, token, body)
    except SiftwiseError as exc:
        if budget_seconds is not None and budget_rejected(exc):
            _err(f"error: {BUDGET_UNSUPPORTED} (--budget)")
        else:
            _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc

    if json_output:
        typer.echo(json.dumps(result, indent=2))
        return

    _err(
        f"siftwise: {result['mode']} ({result['selected_count']} of {result['total_known']} "
        f"known tests): {result['reason']}"
    )
    note = budget_note(result)
    if note:
        _err(f"siftwise: {note}")
    if result["command"]:
        typer.echo(result["command"])
    elif result["mode"] == "full":
        # Never let "run nothing" be mistaken for "run everything".
        _err("error: the full suite is needed, but siftwise knows no command for this repo's tests")
        raise typer.Exit(EXIT_FULL_SUITE_NO_COMMAND)


@app.command("record")
def record_command(
    junit: Annotated[list[Path], typer.Argument(help="JUnit XML files to upload.")],
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    branch: Annotated[str, typer.Option(help="Branch the run tested.")],
    commit: Annotated[str | None, typer.Option(help="Full commit SHA (default: HEAD).")] = None,
    main: Annotated[bool, typer.Option("--main", help="The run is on the main branch.")] = False,
    ci_run_id: Annotated[str | None, typer.Option(help="CI run ID (makes re-uploads no-ops).")] = (
        None
    ),
    run_attempt: Annotated[int, typer.Option(min=1, help="CI run attempt.")] = 1,
    variant: Annotated[str | None, typer.Option(help="Matrix leg, e.g. ubuntu-py3.12.")] = None,
    started_at: Annotated[str | None, typer.Option(help="ISO 8601 run start time.")] = None,
    base: Annotated[
        str | None, typer.Option(help="Base ref: changed files are BASE...HEAD (else unknown).")
    ] = None,
    head: Annotated[str, typer.Option(help="Head ref for the diff.")] = "HEAD",
    defer_rollup: Annotated[
        bool, typer.Option(help="Skip the stats rollup; run `siftwise rollup` after all legs.")
    ] = False,
    server: ServerOption = DEFAULT_SERVER,
    go_list: Annotated[
        bool, typer.Option(help="Record Go import links (`go list`), for triage.")
    ] = True,
    py_imports: Annotated[bool, typer.Option(help="Record Python import links, for triage.")] = (
        True
    ),
) -> None:
    """Upload a CI run's JUnit XML. Exit codes: 0 ok, 1 API error, 2 usage error.

    With --base, the change and its import graphs are recorded too, so triage can later tell
    whether this run's failures were related to its change.
    """
    token = _token()
    missing = [str(path) for path in junit if not path.is_file()]
    if missing:
        _err(f"error: not a file: {', '.join(missing)}")
        raise typer.Exit(EXIT_USAGE)
    metadata: dict[str, Any] = {
        "repo": repo,
        "commit_sha": commit or git_rev_parse("HEAD"),
        "branch": branch,
        "is_main": main,
        "ci_run_id": ci_run_id,
        "run_attempt": run_attempt,
        "variant": variant,
        "started_at": started_at,
        **recorded_change(base, head, go_list=go_list, py_imports=py_imports),
        # Which client: dropped by upload_run for a server older than 0.4.
        "client_version": __version__,
        "client": "cli",
    }
    try:
        result = upload_run(server, token, junit, metadata, defer_rollup=defer_rollup,
                            jest_root=git_toplevel() or Path.cwd(), warn=_err)  # fmt: skip
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc
    _err(f"siftwise: run {result['run_id']} {'stored' if result['created'] else 'already stored'}"
         f" ({result['counts']['total']} results)")  # fmt: skip


@app.command("rollup")
def rollup_command(
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    server: ServerOption = DEFAULT_SERVER,
) -> None:
    """Recompute a repo's test stats, after uploads with --defer-rollup."""
    try:
        result = rollup_repo(server, _token(), repo)
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc
    _err(f"siftwise: {result['tests_updated']} tests updated in {result['seconds']}s")


@app.command("triage")
def triage_command(
    junit: Annotated[list[Path], typer.Argument(help="JUnit XML files of the run.")],
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    base: Annotated[str, typer.Option(help="Base ref the change is diffed against.")] = "main",
    head: Annotated[str, typer.Option(help="Head ref: the commit that was tested.")] = "HEAD",
    commit: Annotated[str | None, typer.Option(help="Full commit SHA (default: HEAD's).")] = None,
    variant: Annotated[
        str | None, typer.Option(help="Matrix leg: compare with this variant's history.")
    ] = None,
    ci_run_id: Annotated[
        str | None, typer.Option(help="CI run ID: its uploads are left out of the history.")
    ] = None,
    run_attempt: Annotated[int, typer.Option(min=1, help="CI run attempt.")] = 1,
    fail_on: Annotated[
        str,
        typer.Option(
            help="Comma-separated verdicts that fail the command (exit 4), e.g. new_regression."
        ),
    ] = "",
    server: ServerOption = DEFAULT_SERVER,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the full API response as JSON.")
    ] = False,
    go_list: Annotated[bool, typer.Option(help="For Go repos, link tests through `go list`.")] = (
        True
    ),
    py_imports: Annotated[
        bool, typer.Option(help="Link Python tests through a static import graph.")
    ] = True,
    known_flaky_source: Annotated[
        KnownFlakySource,
        typer.Option(
            help="Whose .siftwise.toml known_flaky applies: BASE's (default: a change can't "
            "mark its own failures flaky) or the checkout's."
        ),
    ] = KnownFlakySource.BASE,
) -> None:
    """Triage a run's failing tests: new regression, pre-existing on main, flaky or unknown.

    The failing tests come from the JUnit files, the change from BASE...HEAD (as in `select`).
    One line per failure on stdout (verdict, confidence, test) with its main reason; counts on
    stderr. Needs SIFTWISE_API_TOKEN. Exit codes: 0 ok, 1 API error, 2 usage error, 4 a
    failure got a --fail-on verdict.
    """
    token = _token()
    gate = {v.strip() for v in fail_on.split(",") if v.strip()}
    if gate - set(VERDICTS):
        _err(f"error: unknown --fail-on verdict(s): {', '.join(sorted(gate - set(VERDICTS)))}"
             f" (choose from {', '.join(VERDICTS)})")  # fmt: skip
        raise typer.Exit(EXIT_USAGE)
    missing = [str(path) for path in junit if not path.is_file()]
    if missing:
        _err(f"error: not a file: {', '.join(missing)}")
        raise typer.Exit(EXIT_USAGE)
    try:
        failures = junit_failures(junit)
    except (JUnitParseError, OSError) as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_USAGE) from exc
    if not failures:
        _err("siftwise: no failing tests in the JUnit report(s)")
        if json_output:
            typer.echo(json.dumps({"repo": repo, "counts": {}, "results": []}, indent=2))
        return
    try:
        change = local_change(base, head, go_list=go_list, py_imports=py_imports)
    except RepoConfigError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_USAGE) from exc
    flaky = known_flaky(change.config, base, known_flaky_source)
    if flaky.changed:
        _err("siftwise: known_flaky changes in this change apply after merge")
    for entry in flaky.expired:
        _err(f"siftwise: {expired_note(entry)}: it no longer applies")
    body: dict[str, Any] = {
        "repo": repo,
        **change.fields,
        "commit_sha": commit or git_rev_parse(head),
        "variant": variant,
        "ci_run_id": ci_run_id,
        "run_attempt": run_attempt,
        "known_flaky": list(flaky.globs),
        "failures": failures,
    }
    try:
        result = post_json(server, token, "/triage", body)
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc

    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        for item in result["results"]:
            typer.echo(f"{item['verdict']:<15} {item['confidence']:<6} {item['test_id']}")
            if item["reasons"]:
                typer.echo(f"    {item['reasons'][0]}")
    counts = result.get("counts", {})
    summary = ", ".join(f"{counts.get(v, 0)} {v.replace('_', ' ')}" for v in VERDICTS)
    _err(f"siftwise: {len(result['results'])} failing test(s): {summary}")
    hit = sorted({item["verdict"] for item in result["results"]} & gate)
    if hit:
        _err(f"siftwise: --fail-on matched: {', '.join(hit)}")
        raise typer.Exit(EXIT_FAIL_ON)


SUGGESTED_DAYS = SUGGESTED_FLAKY_DAYS  # `siftwise flaky` suggests entries that expire this far out


@app.command("flaky")
def flaky_command(
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    days: Annotated[
        int, typer.Option(min=1, max=365, help="The N days before the repo's newest run.")
    ] = 30,
    min_runs: Annotated[
        int, typer.Option(min=1, help="Only tests that ran in at least N runs of the window.")
    ] = 1,
    until: Annotated[
        str | None,
        typer.Option(
            help=f"The suggested entries' expiry, YYYY-MM-DD (default: today + "
            f"{SUGGESTED_DAYS} days; 'none' for no expiry)."
        ),
    ] = None,
    server: ServerOption = DEFAULT_SERVER,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the server's list with known_flaky matches.")
    ] = False,
) -> None:
    """Tests that both failed and passed on the same commit and variant (retries, re-runs),
    most flaky first, whether known_flaky already lists them, and ready-to-paste known_flaky
    entries for the rest. It only suggests: nothing is changed. known_flaky comes from this
    checkout's .siftwise.toml if there is one, else from the list the repo's newest main run
    applied. Needs a read token (SIFTWISE_API_TOKEN). Exit codes: 0 ok, 1 API error, 2 usage
    error."""
    expiry = _suggested_until(until)
    token = _token()
    try:
        result = get_json(server, token, f"/repos/{repo}/flaky",
                          {"days": days, "min_runs": min_runs})  # fmt: skip
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc
    listed = _listed_known_flaky(result)
    tests = []
    for test in result["tests"]:
        match = matching_glob(test["test_id"], test["file_path"], listed.globs)
        path = test["file_path"]
        gone = next((e for e in listed.expired if matching_glob(test["test_id"], path, [e.test])),
                    None)  # fmt: skip
        tests.append({**test, "known_flaky": match, "expired": gone.describe() if gone else None})
    suggested = [t["test_id"] for t in tests if t["known_flaky"] is None]
    if json_output:
        typer.echo(json.dumps({**result, "tests": tests, "known_flaky_source": listed.source,
                               "suggested": [known_flaky_entry(t, expiry) for t in suggested]},
                              indent=2))  # fmt: skip
        return
    for line in flaky_lines(result, tests, listed.source, expiry):
        typer.echo(line)


@dataclass(frozen=True)
class _Listed:
    globs: tuple[str, ...]
    expired: tuple[KnownFlakyEntry, ...]
    source: str  # where known_flaky was read from, for the output


def _listed_known_flaky(result: dict[str, Any]) -> _Listed:
    """The known_flaky list to compare with: this checkout's .siftwise.toml (as of today,
    the same expiry rule as record), else the globs the newest main run applied."""
    root = git_toplevel()
    path = root / FILE_NAME if root else None
    if path is not None and path.is_file():
        try:
            config = load_repo_config(path)
        except RepoConfigError as exc:
            _err(f"warning: {exc}: comparing with the server's list instead")
        else:
            active = active_known_flaky(config.known_flaky, known_flaky_date())
            return _Listed(active.globs, active.expired, f"{path} (as of today, UTC)")
    at = result.get("main_known_flaky_at")
    when = f" ({str(at)[:10]})" if at else ""
    return _Listed(tuple(result.get("main_known_flaky") or ()), (),
                   f"the list the newest main run applied{when}")  # fmt: skip


def _suggested_until(value: str | None) -> date | None:
    if value is None:
        return known_flaky_date() + timedelta(days=SUGGESTED_DAYS)
    if value.strip().lower() == "none":
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        _err(f"error: --until must be YYYY-MM-DD or 'none', not {value!r}")
        raise typer.Exit(EXIT_USAGE) from None


def flaky_lines(
    result: dict[str, Any], tests: list[dict[str, Any]], source: str, until: date | None
) -> list[str]:
    """``siftwise flaky``'s text."""
    start, end = (
        str(result.get("window_start") or "")[:10],
        str(result.get("window_end") or "")[:10],
    )
    window = f"{start} to {end}" if end else "no runs yet"
    if not tests:
        return [f"No flaky tests in {result['repo']} ({window}, the {result['days']} days "
                "before its newest run)."]  # fmt: skip
    lines = [
        f"Flaky tests in {result['repo']}, {window} (the {result['days']} days before its "
        f"newest run): {len(tests)}{'+' if result.get('truncated') else ''}",
        "A test is flaky on a commit when it both failed and passed there (same variant; "
        "retries and re-runs count).",
        "",
        f"  {'FLAKY':>9}  {'RUNS':>5}  {'LAST FLAKY':10}  TEST",
    ]
    for t in tests:
        note = (f"  [known_flaky: {t['known_flaky']}]" if t["known_flaky"]
                else f"  [expired: {t['expired']}]" if t["expired"] else "")  # fmt: skip
        flaky = f"{t['flaky']}/{t['pairs']}"
        lines.append(f"  {flaky:>9}  {t['runs']:>5}  {str(t['last_flaky_at'])[:10]:10}  "
                     f"{t['test_id']}{note}")  # fmt: skip
    lines += ["", f"FLAKY = commits (and variants) where it failed and passed / where it ran. "
              f"known_flaky compared with {source}."]  # fmt: skip
    missing = [t["test_id"] for t in tests if t["known_flaky"] is None]
    if not missing:
        lines.append("Every one is already in known_flaky.")
        return lines
    lines += ["", "Suggested known_flaky entries (paste into the list in .siftwise.toml; "
              "nothing was changed):"]  # fmt: skip
    lines += [f"    {known_flaky_entry(test_id, until)}," for test_id in missing]
    return lines


@app.command("report")
def report_command(
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    days: Annotated[int, typer.Option(min=1, max=365, help="Shadow runs of the last N days.")] = 30,
    server: ServerOption = DEFAULT_SERVER,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the full API response as JSON.")
    ] = False,
    csv_output: Annotated[bool, typer.Option("--csv", help="Print the report as CSV.")] = False,
    by: Annotated[
        str | None, typer.Option(help="'week': recall, caught, missed and time saved per week.")
    ] = None,
) -> None:
    """Live recall from shadow runs: how many failures the selection would have caught or
    missed (and why), over every shadow run and over selective ones only, the time it would
    have saved, and .siftwise.toml rules to consider. Needs SIFTWISE_API_TOKEN. Exit codes:
    0 ok, 1 API error, 2 usage error."""
    if json_output and csv_output:
        _err("error: --csv and --json cannot be used together")
        raise typer.Exit(EXIT_USAGE)

    if by not in (None, "week"):
        _err(f"error: --by must be 'week', not {by!r}")
        raise typer.Exit(EXIT_USAGE)
    token = _token()
    params: dict[str, Any] = {"days": days, **({"by": by} if by else {})}
    try:
        result = get_json(server, token, f"/repos/{repo}/recall", params)
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc
    ci: dict[str, Any] = {}
    try:
        # The CI numbers (GET /repos/{repo}/ci came with 0.4) go with the overall report, not
        # the weekly recall.
        if by is None and not csv_output and server_version(server) is not None:
            ci = {b: get_json(server, token, f"/repos/{repo}/ci", {"days": days, "branch": b})
                  for b in CI_BRANCHES}  # fmt: skip
    except SiftwiseError as exc:
        _err(f"error: {exc}")
        raise typer.Exit(EXIT_API_ERROR) from exc
    if json_output:
        typer.echo(json.dumps({**result, **({"ci": ci} if ci else {})}, indent=2))
        return
    if csv_output:
        typer.echo(csv_report(result, by == "week"), nl=False)
        return
    if by == "week":
        lines = weekly_lines(result)
    else:
        lines = [*recall_lines(result), "", *(ci_lines(ci) if ci else [CI_UNSUPPORTED])]
    for line in lines:
        typer.echo(line)


# How a backfilled outcome is labelled everywhere (the dashboard uses these too).
OUTCOME_LATER = "verdicts computed later"
OUTCOME_NO_SELECTION = "no selection recorded"


def outcome_label(selection: bool) -> str:
    """The label of an outcome the backfill computed: "no selection recorded" only when the
    attempt has none (a 0.4 run whose outcome step failed did record one)."""
    return OUTCOME_LATER if selection else f"{OUTCOME_LATER}; {OUTCOME_NO_SELECTION}"


@outcomes_app.command("backfill")
def outcomes_backfill_command(
    repo: Annotated[str, typer.Option(help="Repository name in siftwise, e.g. acme/shop.")],
    server: ServerOption = DEFAULT_SERVER,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Only count the attempts it would compute.")
    ] = False,
    batch: Annotated[
        int, typer.Option(min=1, max=100, help="Attempts per request (the server caps it).")
    ] = 20,
) -> None:
    """Store outcomes for older CI run attempts that have uploads but none (clients older
    than 0.4, or a failed outcome step), labelled "verdicts computed later". Each uses only
    what a live outcome call could have read then; a live outcome always wins. Safe to stop and
    re-run: done attempts are skipped. Needs a write token in SIFTWISE_API_TOKEN. Exit codes: 0
    ok, 1 API error or an attempt failed, 2 usage error."""
    token = _token()
    path = f"/repos/{repo}/outcomes/backfill"
    after: dict[str, Any] | None = None
    later = no_selection = skipped = 0
    failed: list[dict[str, Any]] = []
    first = True
    while True:
        body: dict[str, Any] = {"dry_run": dry_run, "limit": batch, "max_seconds": 30}
        if after is not None:
            body["after"] = after
        try:
            r = post_json(server, token, path, body, timeout=180)
        except SiftwiseError as exc:
            _err(f"error: {exc}")
            raise typer.Exit(EXIT_API_ERROR) from exc
        if first:
            typer.echo(f"{_plural(r['pending'], 'CI run attempt')} without an outcome "
                       f"({r['with_selection']:,} with a recorded selection).")  # fmt: skip
            first = False
        if dry_run:
            without = r["pending"] - r["with_selection"]
            typer.echo(f"Dry run, nothing written: {r['with_selection']:,} would be labelled "
                       f'"{outcome_label(True)}", {without:,} '
                       f'"{outcome_label(False)}".')  # fmt: skip
            return
        later += r["computed_with_selection"]
        no_selection += r["computed_without_selection"]
        skipped += r["skipped_live"]
        failed += r["failed"]
        done = r["computed_with_selection"] + r["computed_without_selection"]
        typer.echo(f"  computed {done:,}, skipped {r['skipped_live']:,}, failed "
                   f"{len(r['failed']):,}; {r['remaining']:,} left")  # fmt: skip
        after = r["next"]
        if after is None:
            break
    typer.echo(f'Computed {later + no_selection:,}: {later:,} "{outcome_label(True)}", '
               f'{no_selection:,} "{outcome_label(False)}"; skipped {skipped:,} (a live '
               f"outcome got there first); failed {len(failed):,}.")  # fmt: skip
    for f in failed:
        typer.echo(f"  failed: {f['ci_run_id']} attempt {f['run_attempt']} ({f['error']}); "
                   "run it again to retry")  # fmt: skip
    if failed:
        raise typer.Exit(EXIT_API_ERROR)


CI_BRANCHES = ("main", "prs")
CI_BRANCH_NAMES = {"main": "main", "prs": "pull requests and other branches", "all": "all"}
CI_UNSUPPORTED = "CI numbers: the server is older than 0.4 (no GET /repos/{repo}/ci)."
CI_NO_SELECTIONS = "no recorded selections in this window"
CI_RECALL_NOTE = (
    "No recall from these runs: in a selective run, a test that wasn't selected didn't run, so "
    "a failure it would have shown can't be seen. Recall comes only from shadow runs (above)."
)
CI_TIME_NOTE = "sums of test durations, not wall-clock CI time"
# core.ci_stats' BASELINE_DAYS and BASELINE_MIN_RUNS (the light CLI can't import it; a test
# keeps them in step).
CI_BASELINE_NOTE = (
    "a leg's baseline is the median measured time of its variant's full-suite runs in the 30 "
    "days before it, at least 3"
)
CI_LEGS_LEFT_OUT = "no baseline yet or nothing measured"


def ci_too_few(runs: int) -> str:
    """Time saved from fewer than 5 counted runs (core.ci_stats.LOW_CONFIDENCE_RUNS)."""
    return f"too few runs for a reliable figure ({_plural(runs, 'run')})"


def ci_pct(n: int | float, of: int | float, digits: int = 0) -> str:
    """A share with its counts, "39% (9 of 23)"; rounded down, so a part never reads as all."""
    if not of:
        return "n/a"
    share = math.floor(n / of * 100 * 10**digits) / 10**digits
    return f"{share:.{digits}f}% ({n:,} of {of:,})"


def ci_share(share: float) -> str:
    """A median share of tests, rounded down to 0.1%."""
    return f"{math.floor(share * 1000) / 10:.1f}%"


def ci_rank(rank: float) -> str:
    """A (median) rank: 3, or 2.5 between two."""
    return f"{rank:g}"


def ci_minutes(ms: float) -> str:
    """Test time: minutes, hours past two (sign kept: a saving can be negative)."""
    return _minutes(ms) if ms >= 0 else "-" + _minutes(-ms)


def ci_lines(ci: dict[str, Any]) -> list[str]:
    """``siftwise report``'s CI numbers, one block per branch filter (``GET /repos/{repo}/ci``
    results by branch). The dashboard's overview shows the same values."""
    first = next(iter(ci.values()))
    lines = [f"CI runs, the last {first['days']} days ({first['counting']}):"]
    for branch, r in ci.items():
        lines.append(f"  {CI_BRANCH_NAMES[branch]}: selections recorded for {r['recorded']:,} of "
                     f"{_plural(r['runs'], 'CI run')}")  # fmt: skip
        if not r["recorded"]:
            lines.append(f"    {CI_NO_SELECTIONS}")
            continue
        lines += [f"    {line}" for line in ci_detail_lines(r)]
    lines += ["", CI_RECALL_NOTE]
    return lines


def ci_detail_lines(r: dict[str, Any]) -> list[str]:
    counted = r["selective_runs"] + r["full_runs"]
    reasons = ", ".join(f"{code} {n:,}" for code, n in r["full_reasons"].items())
    lines = [
        f"selective {ci_pct(r['selective_runs'], counted)} runs; full suite "
        f"{r['full_runs']:,}{f' ({reasons})' if reasons else ''}; shadow runs "
        f"{r['shadow_runs']:,} (ran the full suite, counted apart)"
    ]
    share = r["share_selected"]
    if share["median"] is not None:
        lines.append(f"median share of tests selected: {ci_share(share['median'])} "
                     f"({_plural(share['runs'], 'selective run')})")  # fmt: skip
    saved = r["time_saved"]
    legs_left_out = saved.get("legs_left_out", 0)
    if saved["sum_ms"] is None:
        lines.append(f"test time saved (estimated): no leg of the "
                     f"{_plural(r['selective_runs'], 'selective run')} has a baseline and a "
                     f"measured time ({CI_BASELINE_NOTE})")  # fmt: skip
    else:
        lines.append(f"test time saved (estimated, {CI_TIME_NOTE}): "
                     f"{ci_minutes(saved['sum_ms'])} based on {saved['runs']:,} of "
                     f"{_plural(r['selective_runs'], 'selective run')}"
                     + (f" ({_plural(legs_left_out, 'leg')} left out: {CI_LEGS_LEFT_OUT})"
                        if legs_left_out else "")
                     + f", median {ci_minutes(saved['median_ms'])} a run"
                     + (f"; {ci_too_few(saved['runs'])}" if saved.get("low_confidence")
                        else ""))  # fmt: skip
    shadow = r["shadow"]
    if shadow["compared"]:
        lines.append(f"shadow runs would have saved {ci_minutes(shadow['would_save_ms'])} of "
                     f"{ci_minutes(shadow['measured_ms'])} measured "
                     f"({_plural(shadow['compared'], 'run')}; not in the time saved)")  # fmt: skip
    f = r["failures"]
    if not f["runs"]:
        lines.append("failures in selective runs: no selective run with a stored outcome")
    else:
        line = (f"failures in selective runs ({_plural(f['runs'], 'run')} with an outcome): "
                f"{f['failing']:,} failing tests, {f['in_selection']:,} in the selection, "
                f"{f['outside']:,} ran outside it")  # fmt: skip
        if f["median_rank"] is not None:
            line += (f"; median rank {ci_rank(f['median_rank'])} ({f['ranked']:,} ranked), first "
                     f"failure median rank {ci_rank(f['median_first_rank'])} "
                     f"({_plural(f['first_rank_runs'], 'run')})")  # fmt: skip
        lines.append(line)
    return lines


def recall_lines(result: dict[str, Any]) -> list[str]:
    """``siftwise report``'s text. The all-runs recall never appears without the selective
    one: full-suite fallbacks catch everything and flatter it."""
    every, selective = result["all"], result["selective"]
    lines = [
        f"Recall {_recall(every)} over {_plural(every['runs'], 'shadow run')}; "
        f"selective runs only: {_recall(selective)} over {selective['runs']}",
    ]
    if every["flaky_excluded"]:
        lines.append(f"Flaky failures not counted: {every['flaky_excluded']} (all runs), "
                     f"{selective['flaky_excluded']} (selective)")  # fmt: skip
    if every["missed"]:
        lines.append(f"Missed by verdict: {_verdicts(every['missed_by_verdict'])} (all runs); "
                     f"{_verdicts(selective['missed_by_verdict'])} (selective)")  # fmt: skip
        lines.append(f"Missed by cause: {_causes(every['missed_by_cause'])} (all runs); "
                     f"{_causes(selective['missed_by_cause'])} (selective)")  # fmt: skip
    linked = result.get("linked_not_selected") or 0
    if linked:
        lines.append(f"Warning: {_plural(linked, 'miss')} linked to the change but not "
                     "selected: the selector may not have known the test at select time. "
                     "This may be a selector bug.")  # fmt: skip
    budget_runs = every.get("budget_limited_runs") or 0
    if budget_runs:
        left_out = every.get("missed_by_budget") or 0
        lines.append(f"Budget-limited runs: {budget_runs}; misses a time budget left out: "
                     f"{left_out} (counted in the recall above)")  # fmt: skip
    time = result["time"]
    if time["saved"] is not None:
        lines.append(f"Time saved (measured on the shadow runs): {time['saved']:.1%} of "
                     f"{_minutes(time['total_ms'])}")  # fmt: skip
    lines.append(f"Full-suite shadow runs (siftwise would have run everything): "
                 f"{result['full_runs']}")  # fmt: skip
    not_counted = {reason: n for reason, n in result["not_counted"].items() if n}
    if not_counted or result["in_progress"]:
        parts = [f"{n} {reason.replace('_', ' ')}" for reason, n in not_counted.items()]
        if result["in_progress"]:
            parts.append(f"{result['in_progress']} in progress")
        lines.append(f"Not counted: {', '.join(parts)}")
    if result["misses"]:
        lines.append("")
        lines.append("Misses, newest first:")
        for miss in result["misses"]:
            variants = ", ".join(v or "-" for v in miss["variants"])
            lines.append(f"  {miss['at'][:10]}  {miss['verdict']:<14} {miss['test_id']}  "
                         f"(run {miss['ci_run_id']} attempt {miss['run_attempt']}, "
                         f"{miss['commit_sha'][:7]}, {variants})")  # fmt: skip
            cause = CAUSE_LABELS.get(miss.get("cause") or "unclassified", miss.get("cause"))
            detail = f": {miss['cause_detail']}" if miss.get("cause_detail") else ""
            lines.append(f"      {cause}{detail}")
        if result["misses_truncated"]:
            lines.append("  ... more not shown (--json has the first 100)")
    if result.get("suggestions"):
        lines += ["", "Suggested .siftwise.toml rules (review before adding; siftwise never "
                  "applies them):"]  # fmt: skip
        for suggestion in result["suggestions"]:
            tests = ", ".join(suggestion["test_ids"])
            lines += ["", f"# would have caught {_plural(suggestion['misses'], 'miss')}: "
                      f"{tests}", *suggestion["rule"].splitlines()]  # fmt: skip
    return lines


def weekly_lines(result: dict[str, Any]) -> list[str]:
    """``siftwise report --by week``: the overall line, then one row per week, oldest first.
    Each row has the selective-only recall next to the all-runs one."""
    lines = recall_lines(result)[:1]
    header = (
        f"{'Week of':<10}  {'Runs':>4}  {'Recall (all)':<18}  {'Selective':>9}  "
        f"{'Recall (selective)':<18}  {'Caught':>6}  {'Missed':>6}  {'Time saved':>10}"
    )
    lines += ["", header]
    for period in result.get("periods") or []:
        every, selective = period["all"], period["selective"]
        saved = period["time"]["saved"]
        lines.append(
            f"{period['start'][:10]:<10}  {period['shadow_runs']:>4}  {_recall(every):<18}  "
            f"{period['selective_runs']:>9}  {_recall(selective):<18}  {every['caught']:>6}  "
            f"{every['missed']:>6}  {('-' if saved is None else f'{saved:.0%}'):>10}"
        )
    return lines


def _saved_minutes(time: dict[str, Any]) -> float | None:
    """Return measured time saved in minutes, or None when durations are unavailable."""
    if time["saved"] is None:
        return None

    total_ms = float(time["total_ms"])
    would_run_ms = float(time["would_run_ms"])

    return round((total_ms - would_run_ms) / 60_000, 1)


def csv_report(result: dict[str, Any], by_week: bool = False) -> str:
    """Return the report as CSV, with one summary row or one row per week."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    headers = ["runs", "selective_runs", "caught", "missed", "time_saved_min"]

    if by_week:
        writer.writerow(["week", *headers])
        for period in result.get("periods") or []:
            writer.writerow(
                [
                    period["start"][:10],
                    period["shadow_runs"],
                    period["selective_runs"],
                    period["all"]["caught"],
                    period["all"]["missed"],
                    _saved_minutes(period["time"]),
                ]
            )
    else:
        writer.writerow(headers)
        writer.writerow(
            [
                result["shadow_runs"],
                result["selective_runs"],
                result["all"]["caught"],
                result["all"]["missed"],
                _saved_minutes(result["time"]),
            ]
        )

    return output.getvalue()


CAUSE_LABELS = {
    "budget": "left out by a time budget",
    "new_test": "new test",
    "flaky_history": "flaky history",
    "fixture": "uses a changed fixture it doesn't name",
    "config_gap": "config gap",
    "no_link": "no link",
    "unknown": "unknown cause",
    "unclassified": "unclassified (compared before causes existed)",
}


def _causes(counts: dict[str, int]) -> str:
    parts = [f"{n} {CAUSE_LABELS.get(cause, cause)}" for cause, n in counts.items() if n]
    return ", ".join(parts) or "none"


def _recall(stats: dict[str, Any]) -> str:
    counted = stats["caught"] + stats["missed"]
    if not counted:
        return "n/a (no failures)"
    return f"{stats['recall']:.1%} ({stats['caught']} of {counted})"


def _verdicts(counts: dict[str, int]) -> str:
    words = {"pre_existing": "pre-existing"}
    return ", ".join(
        f"{n} {words.get(verdict, verdict.replace('_', ' '))}" for verdict, n in counts.items()
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _minutes(ms: float) -> str:
    minutes = ms / 60_000
    return f"{minutes:.1f} min" if minutes < 120 else f"{minutes / 60:.1f} h"


@app.command("mcp")
def mcp_command() -> None:
    """Serve siftwise's tools to coding agents over MCP (stdio): select_tests, triage_failure,
    explain. Reads SIFTWISE_SERVER and SIFTWISE_API_TOKEN (optional: SIFTWISE_REPO,
    SIFTWISE_BASE_REF). Needs the mcp extra; exit 2 without it."""
    try:
        from siftwise.mcp.server import main as serve
    except ImportError as exc:
        if not (exc.name or "").startswith("mcp"):
            raise
        _err(f"error: `siftwise mcp` needs the mcp extra: {extras.install_hint('mcp')}")
        raise typer.Exit(EXIT_USAGE) from exc
    serve()


# --- reusable steps (also used by siftwise.cli.gha) ----------------------------------------


@dataclass(frozen=True)
class LocalChange:
    """BASE...HEAD in the current checkout, as /select and /triage describe a change."""

    # changed_files, changed_files_known, deleted_files, depends, generated, go_module, affected_*
    fields: dict[str, Any]
    config: RepoConfig
    # Every import graph that applies was built: none failed or was turned off.
    graph_complete: bool
    # /select's `js_graph` (the JS/TS graph's reasons and blind spots), or None. Only /select
    # takes it: /triage and recorded runs need the edges alone (in affected_files).
    js_graph: dict[str, Any] | None = None
    # /select's `java`: the Maven/Gradle build (modules, test classes) and the graph's details.
    java: dict[str, Any] | None = None
    # /select's `go_modules`: directory -> module path, when the checkout has Go modules other
    # than the root's (go.work, nested go.mod): Go commands run in the package's module.
    go_modules: dict[str, str] | None = None
    # /select's `import_depths`: test file (Python, Jest, Java) or Go package -> the shortest
    # import depth to a changed file (1 = it imports changed code itself), for the risk order.
    import_depths: dict[str, int] | None = None
    # /select's `fixture_refs`: changed fixture file (.siftwise.toml `fixtures`) -> the test
    # files that reference it (cli/fixtures.py), so its build files don't force the full suite.
    fixture_refs: dict[str, list[str]] | None = None

    def select_only(self) -> dict[str, Any]:
        """The fields only /select takes (an older server rejects them with a 422 naming
        them: ``post_select`` then drops them, see OPTIONAL_SELECT_FIELDS)."""
        extra: dict[str, Any] = {}
        if self.js_graph:
            extra["js_graph"] = self.js_graph
        if self.java:
            extra["java"] = self.java
        if self.go_modules:
            extra["go_modules"] = self.go_modules
        if self.import_depths:
            extra["import_depths"] = self.import_depths
        if self.fixture_refs:
            extra["fixture_refs"] = self.fixture_refs
        return extra

    def graph(self) -> dict[str, Any] | None:
        """``runs.affected`` (schemas.ChangeGraph) to record, or None if the change's links are
        unknown: the diff is, or a graph failed or was skipped."""
        if not (self.fields["changed_files_known"] and self.graph_complete):
            return None
        return {
            "affected_packages": self.fields.get("affected_packages", {}),
            "affected_files": self.fields.get("affected_files", {}),
            "depends": self.fields["depends"],
            "go_module": self.fields.get("go_module"),
            "generated": self.fields["generated"],
        }


def local_change(
    base: str | None,
    head: str,
    *,
    go_list: bool = True,
    py_imports: bool = True,
    working_tree: bool = False,
    cwd: Path | None = None,
    js_imports: bool = True,
    java_graph: bool = True,
) -> LocalChange:
    """The change BASE...HEAD with its import graphs and .siftwise.toml. ``base`` None (or a
    failing git diff) means the changed files are unknown. ``working_tree``: the change from
    the merge base of BASE and HEAD to the working tree instead, so uncommitted (staged,
    unstaged and untracked) changes count too; ``head`` is then unused. ``cwd``: the
    checkout (default: the current directory).

    Raises RepoConfigError for an invalid .siftwise.toml.
    """
    root = git_toplevel(cwd) or cwd or Path.cwd()
    config = local_config(root)

    if not base:
        diff = None
    else:
        diff = git_worktree_diff(base, root) if working_tree else git_diff(base, head, cwd=root)
    changed = diff[0] if diff else None
    fields: dict[str, Any] = {
        "changed_files": changed or [],
        "changed_files_known": changed is not None,
        "depends": [{"tests": r.tests, "on": list(r.on)} for r in config.depends],
        # Reports and caches a test run leaves behind (untracked or not) never count as
        # changed source: the server ignores the built-in list plus these.
        "generated": list(config.generated),
    }
    complete = True
    depths: dict[str, int] = {}
    if diff and diff[1]:
        fields["deleted_files"] = diff[1]
    modules = go_modules_of(root, changed)
    go_module = modules.get("")
    if go_module:
        fields["go_module"] = go_module
    if modules and changed:
        packages = go_dependents(root, changed, modules) if go_list else None
        complete = packages is not None
        if go_list:
            fields["affected_packages"] = packages[0] if packages else {}
        if packages:
            depths.update(packages[1])
    go_modules = modules if set(modules) - {""} else None
    if changed and any(p.endswith(".py") for p in changed):
        files = python_dependents(root, changed, config.python_reexports) if py_imports else None
        complete = complete and files is not None
        if py_imports:
            fields["affected_files"] = files[0] if files else {}
        if files:
            depths.update(files[1])
    js_graph = None
    if changed and wants_js_graph(root, changed, config.generated):
        js = js_dependents(root, changed, diff[1] if diff else []) if js_imports else None
        complete = complete and js is not None
        if js is not None:
            fields["affected_files"] = {**fields.get("affected_files", {}), **js.files}
            depths.update((test, n.depth) for test, n in js.nearest.items())
            if not any(_js_loadable(p, config.generated) for p in changed):
                js = Affected(js.files, js.nearest, {}, js.notes)  # nothing dynamic to reach
            js_graph = js.js_graph()
    java = None
    if changed is not None and java_graph:
        found = java_dependents(root, changed, diff[1] if diff else [])
        if found is False:
            complete = False
        elif found is not None:
            if found.files:
                fields["affected_files"] = {**fields.get("affected_files", {}), **found.files}
                depths.update((test, n.depth) for test, n in found.nearest.items())
            java = found.payload()
    elif changed and any(p.endswith((".java", ".kt")) for p in changed):
        complete = False  # --no-java-graph: the Java and Kotlin links are unknown
    refs = fixture_refs(root, changed, config) if changed and config.fixtures else None
    return LocalChange(
        fields, config, complete, js_graph, java, go_modules, depths or None, refs or None
    )


def go_modules_of(root: Path, changed: Sequence[str] | None) -> dict[str, str]:
    """The checkout's Go modules (directory -> module path), looked for when the root has a
    go.mod or go.work, or the change touches Go files; else none."""
    go_files = any(p.endswith((".go", "/go.mod", "/go.work")) or p in ("go.mod", "go.work")
                   for p in changed or ())  # fmt: skip
    if not (go_files or (root / "go.mod").is_file() or (root / "go.work").is_file()):
        return {}
    try:
        return find_go_modules(root)
    except OSError:
        module = read_go_module(root)
        return {"": module} if module else {}


def java_dependents(root: Path, changed: list[str], deleted: Sequence[str]) -> Any:
    """The checkout's Java build and the test classes that use changed classes: a
    ``javagraph.JavaChange``, None without a Java build, or False if reading it failed (then
    Java tests can't run selectively: the server falls back)."""
    try:
        found = java_change(root, changed, deleted)
    except (OSError, ValueError, RecursionError) as exc:
        _err(f"warning: could not read the Java build or build its graph ({exc}); Java tests "
             "will run in full")  # fmt: skip
        return False
    if found is None:
        return None
    if found.build.unsupported:
        _err(f"siftwise: java: {found.build.unsupported}; Java changes run the full suite")
    if found.files:
        _err(f"siftwise: java: {len(found.files)} test class(es) use changed classes")
    for note in found.notes:
        _err(f"siftwise: java: {note}")
    return found


def _js_loadable(path: str, generated: Sequence[str]) -> bool:
    """A changed file a JS import could load: anything but Python, Go and ignorable files."""
    return not path.endswith((".py", ".go")) and not is_ignorable(path, generated)


def wants_js_graph(root: Path, changed: Sequence[str], generated: Sequence[str] = ()) -> bool:
    """Whether the change could reach JS imports: a JS/TS file changed, or a file JS might
    import (JSON, styles, a package.json) in a repo with a JS/TS project at its root."""
    if any(posixpath.splitext(p)[1] in JS_EXTENSIONS for p in changed):
        return True
    has_project = any((root / name).is_file() for name in JS_PROJECT_FILES)
    return has_project and any(_js_loadable(p, generated) for p in changed)


JS_PROJECT_FILES = ("package.json", "tsconfig.json", "jsconfig.json")


def js_dependents(root: Path, changed: list[str], deleted: Sequence[str]) -> Affected | None:
    """Jest test files that import a changed file; None (fallbacks apply) if the graph fails."""
    try:
        graph = build_js_graph(root, deleted)
    except (OSError, ValueError, RecursionError) as exc:
        _err(f"warning: could not build the JS/TS import graph ({exc}); not selecting importers")
        return None
    affected = graph.affected(changed)
    if affected.files:
        _err(f"siftwise: js imports: {len(affected.files)} test file(s) import changed files")
    for note in affected.notes:
        _err(f"siftwise: js imports: {note}")
    return affected


def local_config(root: Path | None = None) -> RepoConfig:
    """The checkout's .siftwise.toml (at the git top level), or an empty config if there is
    none. Raises RepoConfigError for an invalid file."""
    path = (root or git_toplevel() or Path.cwd()) / FILE_NAME
    return load_repo_config(path) if path.is_file() else RepoConfig()


@dataclass(frozen=True)
class KnownFlaky:
    globs: tuple[str, ...]  # what triage applies: the entries in force on the date
    changed: bool  # the checkout's list (entries or their dates) differs (applies after merge)
    expired: tuple[KnownFlakyEntry, ...] = ()  # entries of the applied list past their date


def known_flaky_date(started_at: str | datetime | None = None) -> date:
    """The date that decides a ``known_flaky`` entry's expiry: the UTC date the CI run started
    (``started_at``, as recorded), else today in UTC (a local triage, an agent). A CI clock,
    not a commit date: commit dates are whatever the author's git says, so a commit could
    claim an earlier day."""
    if isinstance(started_at, str):
        try:
            started_at = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        except ValueError:
            started_at = None
    if isinstance(started_at, datetime):
        moment = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
        return moment.astimezone(UTC).date()
    return datetime.now(UTC).date()


def known_flaky(
    config: RepoConfig,
    base: str | None,
    source: str = KnownFlakySource.BASE,
    cwd: Path | None = None,
    on: date | None = None,
) -> KnownFlaky:
    """The ``known_flaky`` globs triage applies, in force on ``on`` (``known_flaky_date()``
    by default). From BASE's .siftwise.toml by default, so a change (a PR, an agent's edit)
    can't mark its own failures flaky, nor add or extend an ``until`` for itself. Without a
    base the diff is unknown and triage never calls a listed test flaky anyway, so the
    checkout's list is used. A missing or invalid file at BASE has no list."""
    day = on or known_flaky_date()
    head = config.known_flaky
    if source == KnownFlakySource.HEAD or not base:
        active = active_known_flaky(head, day)
        return KnownFlaky(active.globs, False, active.expired)
    content = git_output("show", f"{base}:{FILE_NAME}", cwd=cwd)
    entries: tuple[KnownFlakyEntry, ...] = ()
    if content is not None:
        try:
            entries = loads_repo_config(content.decode("utf-8", "replace"),
                                        f"{base}:{FILE_NAME}").known_flaky  # fmt: skip
        except RepoConfigError as exc:
            _err(f"siftwise: ignoring known_flaky at {base}: {exc}")
    active = active_known_flaky(entries, day)
    return KnownFlaky(active.globs, set(head) != set(entries), active.expired)


def expired_note(entry: KnownFlakyEntry) -> str:
    """What every surface says about an expired entry, so it gets cleaned up."""
    return f"{gha.EXPIRED_NOTE}: {entry.describe()}"


# A budget: one or more <number><unit> parts, e.g. 90s, 5m, 1.5h, 1h30m.
_BUDGET_PART = re.compile(r"(\d+(?:\.\d+)?)([smh])")
_BUDGET_UNITS = {"s": 1, "m": 60, "h": 3600}
MAX_BUDGET_SECONDS = 7 * 24 * 3600  # the API's limit


def parse_budget(text: str) -> float:
    """A time budget in seconds, from ``90s``, ``5m``, ``1.5h`` or ``1h30m``. Raises
    ValueError for anything else (a bare number is ambiguous), zero, or more than a week."""
    value = text.strip().lower().replace(" ", "")
    parts = _BUDGET_PART.findall(value)
    if not value or "".join(number + unit for number, unit in parts) != value:
        raise ValueError(f"invalid budget {text!r}: use a duration such as 90s, 5m or 1h")
    seconds = sum(float(number) * _BUDGET_UNITS[unit] for number, unit in parts)
    if not 0 < seconds <= MAX_BUDGET_SECONDS:
        raise ValueError(f"invalid budget {text!r}: it must be more than 0 and at most 7 days")
    return seconds


# A budget is an estimated target, never a cap: every surface says so.
BUDGET_IS_A_TARGET = (
    "The budget is a target, not a cap: estimates are mean durations, so the run may take longer."
)
# A server from before time budgets: its request schema forbids unknown fields.
BUDGET_UNSUPPORTED = (
    "the siftwise server doesn't support time budgets (it rejected budget_seconds: it's older "
    "than this client); upgrade the server or run without a budget"
)


def budget_rejected(exc: SiftwiseError) -> bool:
    """The server rejected ``budget_seconds`` as an unknown field (a 422 naming it)."""
    return exc.status == httpx.codes.UNPROCESSABLE_ENTITY and "budget_seconds" in str(exc)


def budget_note(result: dict[str, Any]) -> str:
    """What a time budget did, in a line (empty without one). The estimated time against the
    target, never a promise; never calls a budget-limited run complete."""
    budget = result.get("budget")
    if not budget:
        return ""
    limit = format_duration(budget["seconds"] * 1000)
    estimated = format_duration(budget["estimated_ms"])
    if not budget["applied"]:
        return f"budget target {limit} not applied: {budget['note']}"
    if not budget["limited"]:
        return (f"budget target {limit}: everything fits (estimated {estimated}). "
                f"{BUDGET_IS_A_TARGET}")  # fmt: skip
    what = "known tests of the full suite" if budget["full_suite"] else "selected tests"
    left_ms, share = format_duration(budget["left_out_ms"]), budget["left_out_risk_share"]
    return (
        f"budget-limited (estimated {estimated} of a {limit} target): {budget['left_out']:,} "
        f"{what} left out (~{left_ms} estimated, {share:.0%} of the risk score). "
        f"{BUDGET_IS_A_TARGET} This run is not a complete check of the change."
    )


def selection_request(
    repo: str,
    base: str | None,
    head: str,
    *,
    go_list: bool = True,
    py_imports: bool = True,
    junit_dir: str | None = None,
    order: Order = Order.RISK,
    budget_seconds: float | None = None,
    js_imports: bool = True,
    java_graph: bool = True,
) -> dict[str, Any]:
    """The ``POST /select`` body for BASE...HEAD in the current checkout. ``base`` None (or a
    failing git diff) means the changed files are unknown, so the server picks the full suite.
    ``order`` is sent only when it isn't the server's default (risk), so a request still suits
    a server from before risk ordering. ``budget_seconds`` is sent only when set: an older
    server rejects it (the request fails rather than silently ignoring the budget).

    Raises RepoConfigError for an invalid .siftwise.toml.
    """
    change = local_change(base, head, go_list=go_list, py_imports=py_imports,
                          js_imports=js_imports, java_graph=java_graph)  # fmt: skip
    body: dict[str, Any] = {
        "repo": repo,
        **change.fields,
        "always_run": list(change.config.always_run),
    }
    body.update(change.select_only())
    if junit_dir:
        body["junit_dir"] = junit_dir
    if order is not Order.RISK:
        body["order"] = order.value
    if budget_seconds is not None:
        body["budget_seconds"] = budget_seconds
    return body


def recorded_change(
    base: str | None, head: str, *, go_list: bool = True, py_imports: bool = True
) -> dict[str, Any]:
    """``changed_files``, ``changed_files_known`` and ``affected`` for ``POST /runs``.

    An invalid .siftwise.toml never blocks an upload: the run is recorded without links.
    """
    if not base:
        return {"changed_files": [], "changed_files_known": False, "affected": None}
    try:
        change = local_change(base, head, go_list=go_list, py_imports=py_imports)
    except RepoConfigError as exc:
        _err(f"warning: {exc}; recording the run without its change links")
        diff = git_diff(base, head)
        return {
            "changed_files": diff[0] if diff else [],
            "changed_files_known": diff is not None,
            "affected": None,
        }
    return {
        "changed_files": change.fields["changed_files"],
        "changed_files_known": change.fields["changed_files_known"],
        "affected": change.graph(),
    }


def junit_failures(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """Failing tests in JUnit reports: tests whose final attempt (the last one reported, files
    in order) failed or errored, with that attempt's message and file.

    Raises JUnitParseError or OSError.
    """
    final: dict[str, Any] = {}
    for path in paths:
        for result in parse_junit(path.read_bytes()):
            final[result.test_id] = result
    return [
        {"test_id": r.test_id, "message": r.message, "file_path": r.file_path}
        for r in final.values()
        if r.status in (Status.FAILED, Status.ERROR)
    ]


def post_select(
    server: str, token: str, body: dict[str, Any], timeout: float = 60
) -> dict[str, Any]:
    """``POST /select``. A server older than the JS/TS graph, the Java build, Go workspaces
    or import depths rejects ``js_graph``, ``java``, ``go_modules`` or ``import_depths``: then
    once more without them (the graphs' edges are in affected_files/affected_packages, which
    every server takes; Java tests then run in full, Go commands name packages as before, and
    every import ranks as an indirect link)."""
    try:
        return post_json(server, token, "/select", body, timeout=timeout)
    except SiftwiseError as exc:
        unknown = unknown_fields(exc)
        rejected = sorted(unknown or ())
        # Only a server that doesn't know these fields: every error is one of them, unknown.
        # Any other 422 (a bad value, even inside one of them) is shown as it is.
        if not rejected or not set(rejected) <= {k for k in OPTIONAL_SELECT_FIELDS if k in body}:
            raise
    _err(f"siftwise: the server doesn't take {', '.join(rejected)} (it's older than this "
         "client): selecting without them")  # fmt: skip
    rest = {key: value for key, value in body.items() if key not in rejected}
    return post_json(server, token, "/select", rest, timeout=timeout)


def unknown_fields(exc: SiftwiseError, where: str = "body") -> set[str] | None:
    """The top-level fields a 422 rejects as unknown (``extra_forbidden`` at ``[where,
    field]``: what an older server answers for a field it doesn't have; ``where`` is "body",
    or "metadata" for an upload), or None if the 422 is about anything else, alone or among
    them."""
    if exc.status != httpx.codes.UNPROCESSABLE_ENTITY or not isinstance(exc.detail, list):
        return None
    fields = set()
    for error in exc.detail:
        if not isinstance(error, dict):
            return None
        loc = error.get("loc")
        if error.get("type") != "extra_forbidden" or not (
            isinstance(loc, list) and len(loc) == 2 and loc[0] == where
        ):
            return None
        fields.add(str(loc[1]))
    return fields or None


# /select fields a server older than this client may not know; dropped on its 422.
OPTIONAL_SELECT_FIELDS = ("js_graph", "java", "go_modules", "import_depths", "fixture_refs",
                          "ci")  # fmt: skip


def post_json(
    server: str, token: str, path: str, body: dict[str, Any] | None, timeout: float = 60
) -> dict[str, Any]:
    """POST to the siftwise API. Raises SiftwiseError on any transport or HTTP error."""
    try:
        response = httpx.post(
            f"{server.rstrip('/')}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise SiftwiseError(f"could not reach siftwise at {server}: {exc}") from exc
    return _ok(response)


def get_json(
    server: str, token: str, path: str, params: dict[str, Any] | None = None, timeout: float = 60
) -> dict[str, Any]:
    """GET from the siftwise API. Raises SiftwiseError on any transport or HTTP error."""
    try:
        response = httpx.get(
            f"{server.rstrip('/')}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise SiftwiseError(f"could not reach siftwise at {server}: {exc}") from exc
    return _ok(response)


def upload_run(
    server: str,
    token: str,
    junit: list[Path],
    metadata: dict[str, Any],
    *,
    defer_rollup: bool = False,
    timeout: float = 300,
    jest_root: Path | None = None,
    warn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """``POST /runs`` with these JUnit files. With ``jest_root`` (the checkout), Jest suites
    reported without a file get it from the checkout (``jestfiles``), and ``warn`` hears about
    those that can't. Raises SiftwiseError."""
    reports = [(path.name, path.read_bytes()) for path in junit]
    if jest_root is not None:
        from siftwise.cli import jestfiles

        finder = jestfiles.finder(jest_root)  # one per command: read once
        unresolved: dict[str, str] = {}
        for k, (name, data) in enumerate(reports):
            data, found = jestfiles.with_files(data, finder)
            reports[k] = (name, data)
            unresolved.update(found.unresolved)
        stop_only = all(why == jestfiles.STOPPED for why in unresolved.values())
        if unresolved and warn is not None and not (stop_only and finder.stop_warned):
            warn(jestfiles.unresolved_note(unresolved, finder.time_limit))
            finder.stop_warned = finder.stop_warned or finder.stopped

    def post(meta: dict[str, Any]) -> httpx.Response:
        try:
            return httpx.post(
                f"{server.rstrip('/')}/runs",
                params={"defer_rollup": "true"} if defer_rollup else None,
                files=[("files", (name, data, "application/xml")) for name, data in reports],
                data={"metadata": json.dumps(meta)},
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise SiftwiseError(f"could not reach siftwise at {server}: {exc}") from exc

    response = post(metadata)
    unknown = unknown_fields(
        SiftwiseError("", response.status_code, _json_detail(response)), where="metadata"
    )
    rejected = sorted(unknown or ())
    if rejected and set(rejected) <= {key for key in OPTIONAL_RUN_FIELDS if key in metadata}:
        # A server older than 0.4: the run counts the same, only these notes are lost.
        if warn is not None and "known_flaky_expired" in rejected:
            warn("siftwise: the server doesn't take known_flaky_expired (older than 0.4): "
                 "recorded without the expired-entry note")  # fmt: skip
        response = post({k: v for k, v in metadata.items() if k not in rejected})
    return _ok(response)


# Run metadata a server older than this client may not know; dropped on its 422.
OPTIONAL_RUN_FIELDS = ("known_flaky_expired", "client_version", "client")


def server_version(server: str, timeout: float = 30) -> str | None:
    """The server's version from ``GET /healthz`` (no token needed), or None for a server
    older than 0.4, which doesn't report one. Raises SiftwiseError if it can't be reached."""
    try:
        response = httpx.get(f"{server.rstrip('/')}/healthz", timeout=timeout)
    except httpx.HTTPError as exc:
        raise SiftwiseError(f"could not reach siftwise at {server}: {exc}") from exc
    body = _ok(response)
    version = body.get("version")
    return version if isinstance(version, str) and version else None


def rollup_repo(server: str, token: str, repo: str, timeout: float = 1800) -> dict[str, Any]:
    """``POST /repos/{repo}/rollup``. Raises SiftwiseError."""
    return post_json(server, token, f"/repos/{repo}/rollup", None, timeout=timeout)


def _ok(response: httpx.Response) -> dict[str, Any]:
    if not response.is_success:
        raise SiftwiseError(
            f"siftwise returned {response.status_code}: {_detail(response)}",
            response.status_code,
            _json_detail(response),
        )
    result: dict[str, Any] = response.json()
    return result


def _token() -> str:
    token = os.environ.get("SIFTWISE_API_TOKEN")
    if not token:
        _err("error: set SIFTWISE_API_TOKEN")
        raise typer.Exit(EXIT_USAGE)
    return token


def git_rev_parse(ref: str) -> str:
    """The full SHA of ``ref`` in the current checkout."""
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        _err(f"error: git rev-parse {ref} failed")
        raise typer.Exit(EXIT_USAGE)
    return proc.stdout.decode().strip()


def checkout_files(cwd: Path | None = None) -> list[str]:
    """The checkout's files, repo-relative with ``/``: tracked plus untracked ones git doesn't
    ignore (a new test file counts). Empty if git fails: callers then suggest nothing."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=cwd,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [p for p in proc.stdout.decode(errors="replace").split("\0") if p]


def git_toplevel(cwd: Path | None = None) -> Path | None:
    """The checkout's root, or None outside a git repository (``cwd``: default the current
    directory)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.decode(errors="replace").strip())


def go_dependents(
    root: Path, changed: list[str], modules: Mapping[str, str] | None = None
) -> tuple[dict[str, list[str]], dict[str, int]] | None:
    """Packages whose tests import a changed package, and each one's import depth
    (``GoGraph.depths``), over every module of the checkout (``go list`` in each module's
    directory); None (fallbacks apply) if any go list fails."""
    graphs = []
    for directory in sorted(modules or {"": ""}):
        packages = run_go_list(root / directory if directory else root)
        if packages is None:
            where = f" in {directory}/" if directory else ""
            _err(f"warning: `go list -deps -test -json ./...` failed{where}; not selecting "
                 "dependents")  # fmt: skip
            return None
        graphs.append(build_graph(packages, root))
    graph = merge_graphs(graphs, (modules or {}).get(""))
    affected = graph.affected(changed)
    if affected:
        _err(f"siftwise: go list: {len(affected)} package(s) depend on changed Go code")
    return affected, graph.depths(changed)


def python_dependents(
    root: Path, changed: list[str], reexports: str = "module"
) -> tuple[dict[str, list[str]], dict[str, int]] | None:
    """Test files that import a changed module, and each one's import depth
    (``PyGraph.depths``); None (fallbacks apply) if the graph fails. ``reexports``:
    .siftwise.toml's [python] reexports (cli/pyreexports.py)."""
    try:
        graph = build_py_graph(root, reexports)
    except (OSError, ValueError, RecursionError) as exc:
        _err(f"warning: could not build the Python import graph ({exc}); not selecting importers")
        return None
    affected = graph.affected(changed)
    if affected:
        _err(f"siftwise: python imports: {len(affected)} test file(s) import changed modules")
    return affected, graph.depths(changed)


def git_output(*args: str, cwd: Path | None = None, timeout: float = 30) -> bytes | None:
    """A git command's stdout, or None if it fails or git can't run."""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def git_worktree_diff(base: str, root: Path) -> tuple[list[str], list[str]] | None:
    """``(changed, deleted)`` from the merge base of ``base`` and HEAD to the working tree:
    committed, staged, unstaged and untracked changes. None if git fails."""
    merge_base = git_output("merge-base", base, "HEAD", cwd=root)
    if merge_base is None:
        _err(f"warning: no merge base of {base} and HEAD; asking for the full suite")
        return None
    diff = git_output(
        "diff", "--name-status", "-z", "-M", merge_base.decode().strip(), cwd=root, timeout=120
    )
    untracked = git_output(
        "ls-files", "--others", "--exclude-standard", "--full-name", "-z", cwd=root, timeout=120
    )
    if diff is None or untracked is None:
        _err("warning: git diff of the working tree failed; asking for the full suite")
        return None
    added = [path for path in untracked.decode("utf-8", errors="replace").split("\0") if path]
    return list(dict.fromkeys([*parse_name_status(diff), *added])), parse_deleted(diff)


def git_is_dirty(cwd: Path | None = None) -> bool | None:
    """Whether the working tree differs from HEAD (untracked files included); None if git
    fails."""
    status = git_output("status", "--porcelain", "-z", "--untracked-files=normal", cwd=cwd)
    return None if status is None else bool(status.strip(b"\0"))


def git_head(cwd: Path | None = None) -> str | None:
    """HEAD's full SHA, or None."""
    out = git_output("rev-parse", "--verify", "HEAD^{commit}", cwd=cwd)
    return out.decode().strip() if out else None


_REMOTE_REPO = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/*$")


def origin_repo(cwd: Path | None = None) -> str | None:
    """``owner/name`` from the ``origin`` remote's URL (https or ssh), or None."""
    out = git_output("remote", "get-url", "origin", cwd=cwd)
    match = _REMOTE_REPO.search(out.decode().strip()) if out else None
    return match.group(1) if match else None


def default_base(cwd: Path | None = None) -> str:
    """The branch ``origin/HEAD`` points to (e.g. ``origin/main``), else ``main``."""
    out = git_output("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=cwd)
    return out.decode().strip() if out and out.strip() else "main"


def git_diff(base: str, head: str, cwd: Path | None = None) -> tuple[list[str], list[str]] | None:
    """``(changed, deleted)`` files in ``base...head``, or None if git fails.

    Renames give both paths in ``changed``, and the old path in ``deleted``.
    """
    args = ["git", "diff", "--name-status", "-z", "-M", f"{base}...{head}"]
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _err(f"warning: could not run git diff ({exc}); asking for the full suite")
        return None
    if proc.returncode != 0:
        message = proc.stderr.decode(errors="replace").strip().splitlines()
        _err(
            f"warning: git diff {base}...{head} failed ({message[0] if message else 'no output'});"
            " asking for the full suite"
        )
        return None
    return parse_name_status(proc.stdout), parse_deleted(proc.stdout)


def _name_status_entries(output: bytes) -> list[tuple[str, list[str]]]:
    """``(status letter, paths)`` from ``git diff --name-status -z``."""
    fields = output.decode("utf-8", errors="replace").split("\0")
    entries = []
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i]
        count = 2 if status[0] in "RC" else 1
        entries.append((status[0], fields[i + 1 : i + 1 + count]))
        i += 1 + count
    return entries


def parse_name_status(output: bytes) -> list[str]:
    """Paths from ``git diff --name-status -z``, de-duplicated in order.

    Renames contribute both the old and the new path; copies only the new one (the source
    is unchanged).
    """
    paths: list[str] = []
    for status, entry in _name_status_entries(output):
        paths.extend(entry[1:] if status == "C" else entry)
    return list(dict.fromkeys(paths))


def parse_deleted(output: bytes) -> list[str]:
    """Paths that no longer exist at head: deleted files and the old side of renames."""
    deleted = [entry[0] for status, entry in _name_status_entries(output) if status in "DR"]
    return list(dict.fromkeys(deleted))


def _json_detail(response: httpx.Response) -> Any:
    try:
        return response.json().get("detail")
    except (ValueError, AttributeError):
        return None


def _detail(response: httpx.Response) -> str:
    try:
        return str(response.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return response.text[:300]


def _err(message: str) -> None:
    typer.echo(message, err=True)
