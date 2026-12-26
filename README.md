<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/PramodBasavarajMenasi/siftwise/main/assets/logo-dark.svg">
    <img alt="siftwise" src="https://raw.githubusercontent.com/PramodBasavarajMenasi/siftwise/main/assets/logo-light.svg" width="370">
  </picture>
</p>

<p align="center">
  <strong>Run only the tests your change needs, safely.</strong><br>
  Self-hosted test selection and failure triage for agent-driven CI.
</p>

<p align="center">
  <a href="#quickstart">Quickstart</a> ·
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md">Architecture</a> ·
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md">Eval results</a> ·
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-methodology.md">Eval methodology</a> ·
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <a href="https://github.com/PramodBasavarajMenasi/siftwise/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/PramodBasavarajMenasi/siftwise/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-blue">
  <img alt="Status: feature-complete" src="https://img.shields.io/badge/status-feature--complete-blue">
  <img alt="Visitors" src="https://visitor-badge.laobi.icu/badge?page_id=PramodBasavarajMenasi.siftwise">
</p>

<p align="center">
  
  <b>2,049 / 2,050</b> real failures caught replaying rdflib's CI (the miss: a flaky test) · <b><code>/select</code> in 0.3–1.4 s</b> on rdflib's history · <b>self-hosted</b>, Apache-2.0
</p>

siftwise is a self-hosted service for teams whose CI is flooded with pull requests, many of
them now written by coding agents. It records every CI test result, picks the tests a change
can affect (running the full suite whenever it isn't sure), and tells people and agents
whether each failure is a new regression, already broken on main, or flaky. What sets it
apart: it runs on your own Postgres with no test instrumentation; it **fails open**, so a
siftwise outage never blocks CI; it ships an **MCP server**, so coding agents ask which tests
to run and why a test failed; and its **shadow mode** measures, on your own CI, how often a
selection would have missed a real failure before you rely on it. Why now: Anthropic reports
a 25x increase in CI jobs over six months as agents sped up writing code
([Agentic coding is straining CI](https://claude.com/blog/agentic-coding-is-straining-ci-heres-how-we-scaled-test-impact-analysis-at-anthropic)),
and Linear found that as development accelerates, CI becomes a bottleneck, because every PR
still has to pass through it
([AI coding has made CI a bottleneck](https://linear.app/now/ci-bottleneck-reworked)).

## Project status

siftwise is **feature-complete as of v0.4.0**, evaluated on real repos' CI history. It is
maintained for bug and security fixes; no new large features are planned. Contributions are
welcome: see the [good first issues](https://github.com/PramodBasavarajMenasi/siftwise/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
and [CONTRIBUTING.md](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CONTRIBUTING.md).
APIs and the database schema may still change before 1.0. What it can't do:
[Known limits](#known-limits).

<p align="center">
  <img alt="siftwise select on an rdflib commit: 325 test files import the changed modules, 17921 of 18020 known tests selected, and a pytest command" src="https://raw.githubusercontent.com/PramodBasavarajMenasi/siftwise/main/assets/demo.svg" width="900">
</p>

The sticky PR comment on a [shadow run](#shadow-mode): what siftwise would have run, each
failure with its verdict, and the failure the selection would have missed, with its cause.

<p align="center">
  <img alt="siftwise PR comment: would have run 197 of 900 tests, two failures with verdicts, and one missed test with its cause, new test" src="https://raw.githubusercontent.com/PramodBasavarajMenasi/siftwise/main/docs/images/shadow-comment-2.png" width="700">
</p>

## How it works

```mermaid
flowchart LR
    A["CI run, PR or<br/>agent branch"] --> B["siftwise select<br/>(git diff + import graph)"]
    B --> C[("siftwise server<br/>Postgres per-test history")]
    C --> D["test command<br/>+ reasons"]
    D --> E["run tests"]
    E --> F["record JUnit"]
    F --> C
    F --> G["rollup: triage verdicts<br/>+ shadow compare"]
    G --> H["PR comment"]
```

Full details: [ARCHITECTURE.md](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md).

- **Record.** CI uploads JUnit XML with the commit, branch, changed files and what the change
  links to. The server keeps every result and rolls up per-test history.
- **Select.** The CLI diffs your branch and builds Go, Python, JS/TS (Jest) or Java import
  graphs locally; the server returns the tests the change can affect, each with a reason, or
  the full suite when the diff, a build file or the history leaves any doubt. The command runs
  the riskiest tests first ([risk order](#risk-order)).
- **Triage.** Each failure gets a verdict (new regression, pre-existing on main, flaky,
  unknown) with a confidence and its evidence, using only history from before the run.
- **Measure.** Shadow runs run the full suite and report what the selection would have
  caught or missed, and why.

### Risk order

The selected tests come riskiest first, so a likely failure shows up early. Each gets a score
from how directly the change reaches it, how recently and how often it failed (flaky failures
discounted), and whether it's new: a fixed, documented formula, no learning
([details and an example](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md#risk-order)).
A test whose own file imports changed code (a Python, Jest or Java test file) counts as
directly reached, like a test named after the changed file; one that reaches it only through
other files counts as indirect. Go packages that import a changed package stay indirect:
Go's graph is per package, and most dependents import the changed package themselves, so
"direct" would only lift them all over `[[depends]]` rules' tests. The CLI sends each
import's depth (`import_depths`); with an older CLI or server, every import counts as
indirect. The order never changes which tests run.

| Runner | What the order guarantees |
|---|---|
| pytest | arguments run in the order given (unless a plugin such as pytest-xdist or pytest-randomly reorders them) |
| Go | one `go test` per package, joined with `&&`: packages run one after another, riskiest first; tests within a package in source order |
| Jest | files are listed riskiest first, but Jest runs files in parallel and its sequencer reorders them: a hint, unless you run in band with your own sequencer |

`/select` returns each test's `score`, `rank` and `rank_reason` (`siftwise select --json`
shows them, MCP `select_tests` lists tests riskiest first). The PR comment and GitLab note
name the three highest-risk tests. To keep the old order (by path and test ID):
`siftwise select --order default`, the Action's `order: default`, `SIFTWISE_ORDER: default`
on GitLab, or the MCP argument `order: "default"`.

### Time budget

When there is only time for part of the selection, set a budget: siftwise runs the
highest-risk tests whose estimated time fits and says plainly what it left out. Off by
default. **A budget is an estimated target, not a hard cap**: the run can take longer.

```sh
siftwise select --repo acme/shop --base origin/main --budget 5m   # s, m or h: 90s, 5m, 1h30m
```

The Action takes `budget: 5m`, GitLab `SIFTWISE_BUDGET: 5m`, MCP `select_tests` a `budget`
argument, and `/select` `budget_seconds`.

- **What runs:** whole pytest arguments, Go packages and Jest files, taken in risk order when
  their estimated time still fits (each test's mean duration from history; a test that only
  ever skipped counts as 0, any other without a duration as the 90th percentile of the known
  ones). One that doesn't fit is skipped and the next is tried. The riskiest one always runs,
  even if it alone is over the budget.
- **Per leg:** in CI (the select step's `variant` input; GitLab `SIFTWISE_VARIANT`) a test's
  cost is its mean on that leg's variant; a test never seen on that variant within the stats
  window costs its mean over all variants (the conservative choice: a budget errs towards
  running less). The CLI and MCP send no variant, so their budgets use every variant's means,
  as do legs without a `variant` and variants the server has no stats for yet.
- **A target, not a cap:** the estimates are mean durations, so a run can take longer than the
  budget. On the eval replays, substrate runs went over in up to 31 of 72 runs, by up to 1.4×
  at 25% and 50% budgets, and by up to 3.9× (rdflib) at 10%, when the riskiest unit alone was
  over the budget. Keep a real CI timeout if you need a hard limit.
- **What you're told:** the estimated time against the target, how many selected tests were
  left out, their estimated time, and their share of the selection's risk score. The PR
  comment and GitLab note say **budget-limited (estimated 4m 50s of a 5m target): N tests left
  out**, the CLI prints the same on stderr, and MCP returns it with `budget_limited`. A
  budget-limited run is not a complete check of the change: run the full selection before
  merging.
- **Full-suite fallbacks:** when siftwise would run the full suite (unknown diff, build file
  changed, ...), a budget packs the full suite's known tests by risk and labels the run a
  *budget-limited full suite*. With no history to rank by, the budget isn't applied and the full
  suite runs.
- **Shadow mode:** misses the budget left out are counted, with the cause `budget`, and shown
  apart in `siftwise report`.
- **An older server** rejects the budget (its request schema doesn't know `budget_seconds`):
  the Action, GitLab and MCP then run the full suite with a warning that the server doesn't
  support budgets; `siftwise select` exits 1 with that error. Upgrade the server to use it.

How much a budget catches, on real history: [eval results](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#time-budget-recall-within-a-budget).

## Quickstart

From zero to a first selection in about 5 minutes, on a small example project. You need
Docker, git and [uv](https://docs.astral.sh/uv/). The commands are bash: on Windows, use Git
Bash or WSL. CI runs the blocks below on every change
([quickstart.yml](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/.github/workflows/quickstart.yml)), with the server image and the CLI built
from the checkout.

```sh
git clone https://github.com/PramodBasavarajMenasi/siftwise.git
cd siftwise
```

**1. Start the server** with Postgres, from the published image
(`ghcr.io/pramodbasavarajmenasi/siftwise:0.4.0`). The API token is a shared secret you choose;
it goes in `.env`, which `docker compose` reads:

```sh quickstart
[ -f .env ] || echo "SIFTWISE_API_TOKEN=$(openssl rand -hex 32)" > .env
docker compose up -d --wait             # pulls the image, waits until both services are healthy
curl -fsS http://localhost:8000/healthz # {"status":"ok"}
```

To run the server from your checkout instead (when you change it), add `--build`.

**2. Install the CLI** (the light install, without the server's dependencies) and give it the
token:

```sh quickstart
uv tool install --upgrade siftwise      # or: pip install -U siftwise
export SIFTWISE_API_TOKEN=$(sed -n 's/^SIFTWISE_API_TOKEN=//p' .env)
```

If `siftwise` isn't found afterwards, run `uv tool update-shell` once and open a new shell.

**3. Record a first run.** Copy [the example project](https://github.com/PramodBasavarajMenasi/siftwise/tree/main/examples/quickstart) into a git repo of
its own, run its tests with a JUnit report, and upload the report:

```sh quickstart
demo="$(mktemp -d)/shop" && cp -r examples/quickstart "$demo" && cd "$demo"
git init -q && git add -A && git commit -qm "A shop"
uv run pytest -q --junitxml=junit.xml
siftwise record junit.xml --repo demo/shop --branch main --main
```

**4. Change a file and ask what to run.** `shop/cart.py` changes; only the cart's tests import
it:

```sh quickstart
echo "# reviewed the bulk discount" >> shop/cart.py && git commit -qam "Touch the cart"
siftwise select --repo demo/shop --base HEAD~1 > selected.sh
cat selected.sh                         # pytest tests/test_cart.py
uv run sh selected.sh
```

The command goes to stdout (so `eval "$(siftwise select ...)"` works, or a file as here) and a
summary to stderr:

```text
siftwise: python imports: 1 test file(s) import changed modules
siftwise: selective (2 of 4 known tests): 2 of 4 known tests selected
```

A change to `shop/prices.py` selects both test files instead (the cart imports prices).
`--json` prints the full response with a reason per test. Exit codes: 0 ok, 1 API error, 2
usage error, 3 full suite needed but no command known. `docker compose down` stops the server
(`down -v` also deletes its data).

**On your own project:** record each CI run's JUnit report (the [GitHub Action](#github-action)
does it for you, or `siftwise record` below), then call `siftwise select` (or the Action's
select step) on a change. In CI, check out with `fetch-depth: 0` so the `base...head` diff works;
if it fails, the full suite runs.

## Install

| Install | What you get | Size |
|---|---|---|
| `pip install siftwise` | the CLI: `select`, `record`, `triage`, `report`, `rollup`, and the GitHub Action's steps | 18 MB |
| `pip install 'siftwise[server]'` | plus the API server: `siftwise server start` and `migrate` (FastAPI, SQLAlchemy, Postgres driver) | 50 MB |
| `pip install 'siftwise[mcp]'` | plus `siftwise mcp`, for [coding agents](#coding-agents-mcp) | 50 MB |

For a command-line tool, `uv tool install --upgrade siftwise` (or `pipx install siftwise`,
then `pipx upgrade siftwise`) gives it its own environment; `--upgrade` also moves an existing
install to the latest release, which a plain `uv tool install` leaves as it is. Add the extras
the same way (`uv tool install --upgrade 'siftwise[mcp]'`). From a checkout:
`uv tool install .` (or `".[server]"`, `".[mcp]"`). A command whose extra is missing
exits 2 and prints the install command. `siftwise --version` prints the version.

### Run the server

With Docker, from the published image:

```sh
docker run -d -p 8000:8000 -e SIFTWISE_API_TOKEN=... \
    -e SIFTWISE_DATABASE_URL=postgresql+psycopg://user:password@db-host:5432/siftwise \
    ghcr.io/pramodbasavarajmenasi/siftwise:0.4.0
```

To build the image from a checkout instead: `docker build -t siftwise .`, then run `siftwise`
in place of the image name.

- **The image** (about 80 MB to pull, 350 MB unpacked) runs `siftwise server start` as a
  non-root user: it applies the database migrations, then serves on port 8000. Migrations take
  a Postgres lock, so several replicas can start at once. A Docker health check calls
  `/healthz`.
- **Platforms:** since 0.4.0, one image for `linux/amd64` and `linux/arm64` (Docker picks the
  right one); 0.3.0 and earlier are `linux/amd64` only. The arm64 image is built on amd64
  runners and has been tested under QEMU emulation (it starts, migrates an empty database and
  answers `/healthz`), not on arm64 hardware. Under that emulation it
  answered after about 22 seconds, against 4 seconds for amd64 (Docker Desktop, Windows).
- **Without Docker:** `pip install -U 'siftwise[server]'`, then `siftwise server start --host
  0.0.0.0` (`siftwise server migrate` applies the migrations alone).
- **Reaching it from CI:** the quickstart's `docker-compose.yml` publishes the API on
  `127.0.0.1` only (port `SIFTWISE_PORT`, default 8000) and keeps Postgres inside Docker. Put
  the server behind a reverse proxy with TLS: the token travels in a request header. Tell the
  server the proxy's address with `--forwarded-allow-ips` (default `127.0.0.1`) so it sees the
  client's scheme and host ([Dashboard](#dashboard)).
- **Upgrading:** change the image tag to the new version (the quickstart's
  `docker-compose.yml` names it; a newer checkout already has it), then `docker compose up -d`:
  the new image migrates the database when it starts. Never go back to an older image: once
  the database has a migration that image doesn't know, its `siftwise server start` fails with
  `Can't locate revision ...` and the container restarts in a loop. If you build from a
  checkout (`--build`), rebuild after every pull for the same reason. A few migrations need a
  step after them: see [the migration notes](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CONTRIBUTING.md#upgrade-notes).

#### Pruning old data

History grows with every upload. `siftwise server prune` deletes old CI runs, with everything
that belongs to them. It runs where the server runs and talks to the database directly
(`SIFTWISE_DATABASE_URL`, like `siftwise server migrate`); no API token can do this.

**Prune can't be undone: back up the database first** (`pg_dump`). Then look before you delete:

```sh
siftwise server prune --older-than 180d --dry-run   # counts per table, deletes nothing
siftwise server prune --older-than 180d             # asks before deleting (--yes: doesn't)
```

In Docker: `docker compose exec api siftwise server prune --older-than 180d --dry-run`.

- **What goes:** each CI run (all its attempts, matrix legs and re-runs) whose newest upload is
  more than N days older than the repo's newest run, with its results, changed files, outcomes
  and failure verdicts, recorded selections and attempt outcomes; and expired dashboard
  sessions. `--repo` limits it to one repo. 180 days is a reasonable choice.
- **What stays:** everything newer; each repo's newest 500 CI runs and newest 10 main runs,
  however old (what selection reads); the test list and its stats; repos and tokens. The
  minimum is `max(SIFTWISE_STATS_WINDOW_DAYS, 90) + 30` days (120 by default): selection,
  triage, flaky detection, the stats and the dashboard's 7, 30 and 90-day views give the same
  answers afterwards. A shorter value is refused, and with `SIFTWISE_STATS_WINDOW_DAYS=0` (all
  history) prune refuses to run.
- **Afterwards:** the dashboard's "all" view, `siftwise report` and the 365-day API ranges start
  at the oldest run left (the dry run prints that date per repo). A test failing on main since
  before the cutoff is still broken on main, but its streak then starts at the oldest kept run.
- **Safe to stop:** it deletes in small batches, one transaction each, so uploads never wait on
  it and a stopped prune finishes when you run it again. Two prunes never run at once.
- **Disk space:** Postgres doesn't shrink its files on DELETE. Autovacuum (or `VACUUM`) makes
  the space reusable for new uploads, which is usually enough. To give it back to the disk, run
  `VACUUM FULL test_results` when nothing uploads (it locks the table while it runs), or use
  pg_repack. On a copy of substrate's history, deleting 24% of the results (1,523,918 of
  6,445,493) left `test_results` at 685 MB; plain `VACUUM` trimmed it to 642 MB, and `VACUUM
  FULL` (13 s) rewrote it to 432 MB
  ([measurements](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#pruning-old-data-siftwise-server-prune)).
- **On a schedule:** set `SIFTWISE_RETENTION_DAYS=180` and `siftwise server start` (the Docker
  image) prunes once a day, first 10 minutes after it starts, with the same minimum (a smaller
  value stops the server from starting). With several replicas only one prunes at a time.
  With the quickstart's compose file, add it to the `api` service's `environment:`. Started
  another way (plain `uvicorn`), run the command from cron instead, with `--yes`.

### Tokens

Every request but `/healthz` and the API docs needs `Authorization: Bearer <token>`. There
are two kinds of token:

- **The admin token**, `SIFTWISE_API_TOKEN` on the server: every repo, read and write. Setups
  from before 0.4 keep working with it unchanged.
- **Per-repo tokens**, made on the server host with the server extra installed: each one is
  for one repo (or `*` for all) and is `read` or `write`. On Windows use `--all-repos`
  instead of `--repo '*'`: Click expands a `*` argument into file names there, even quoted.

```sh
siftwise token create --repo acme/shop --scope write --name ci     # prints the token once
siftwise token create --repo acme/shop --scope read --name agents
siftwise token create --all-repos --scope read --name dashboard   # every repo (= --repo '*')
siftwise token list                                                 # never prints tokens
siftwise token revoke 2                                             # 401 from the next request
```

`token list --active` leaves out revoked tokens; `--json` prints a JSON array (`id`, `name`,
`repo`, `scope`, `created`, `last_used`, `revoked`: ISO 8601 UTC times, `null` when empty)
instead of the table. They combine.

```sh
siftwise token list --active                                        # only usable tokens
siftwise token list --json | jq -r '.[] | select(.last_used == null) | .id'  # never used
```

| Scope | Can |
|---|---|
| `read` | `select`, `triage` (also of a recorded CI run), `explain`, `report` (recall), test history and run lookups |
| `write` | all of that, plus uploading runs (`record`, backfill), rollups, storing a run's outcome (verdicts, shadow compares), and recording a CI run's selection |

- **Which to use:** CI (the Action, the GitLab template, `siftwise record`, backfill) needs a
  `write` token for its repo: it uploads runs and `rerun-unknown`'s re-runs, rolls up, records
  each run's selection and outcome for the dashboard, and in shadow mode compares the run. With
  a `read` token the select step still selects, but warns once that the selection wasn't
  recorded. Coding agents (`siftwise mcp`) and
  `siftwise select`/`triage` on a laptop need only `read`: they never upload or store
  anything.
- **What goes wrong:** an unknown or revoked token gets 401; a read token on a write call, or
  a token for another repo, gets 403 (the same answer whether that repo exists or not).
  Uploads are refused before their body is read.
- **Where tokens live:** the server stores only each token's SHA-256, its repo, scope, name
  and when it was created, last used (to 10 minutes) and revoked. `siftwise token` reads and
  writes the database (`SIFTWISE_DATABASE_URL`) directly, so only whoever runs the server can
  make tokens: there is no API for it, and the admin token can't mint new ones.
- **No admin token:** the server works with per-repo tokens alone. With neither, every request
  gets 503.
- **In a browser:** the [dashboard](#dashboard) signs in with any of these tokens; a read token
  is enough.

### Dashboard

A read-only view of what the server knows, for people rather than CI: per repo, what
siftwise selected in each CI run and what happened to its failures, shadow-mode recall (all
runs and selective runs, week by week, misses by cause), recent CI runs with their failing
tests and verdicts, and flaky tests with `known_flaky` entries to paste.
Server-rendered pages, no JavaScript. Off unless you turn it on:

```sh
SIFTWISE_DASHBOARD=1 siftwise server start            # then open http://localhost:8000/ui/
```

From the development compose stack (the API built from your checkout; the dashboard stays off
unless `SIFTWISE_DASHBOARD` is set, in the shell or in `.env`):

```sh
SIFTWISE_DASHBOARD=1 docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

- **Signing in:** paste an API token ([Tokens](#tokens)); a `read` token is enough, and the
  dashboard never writes. A token for one repo sees only that repo (another repo's pages say
  "not found", whether it exists or not); the admin token and `*` tokens see every repo.
- **The pages:** *Repos* lists the CI runs recorded per repo (a CI run is one run attempt
  with its matrix legs; re-run uploads don't count). *Overview* is recall on shadow runs, which
  run the full suite and store what siftwise would have selected, so a failure outside the
  selection is a miss. *CI* gives the same CI numbers as the overview per UTC day or week
  (Monday 00:00 UTC), for all runs, main or pull requests, with the slowest tests (their mean
  duration, "mean over the last N runs"; only tests that ran in the window). *Runs* lists the
  newest 20 CI runs on any branch with what siftwise selected for
  each. A run's page says what siftwise did in it (selected X of Y known tests, or why the full
  suite ran, the estimated and measured test time, the budget, the order, the highest-risk
  tests and why) and gives every failing test's verdict as the PR comment does, from what its
  uploads stored and with no peeking at later runs, with where it stood in the selection and
  its risk rank; plus a shadow run's comparison. *Flaky tests* are tests that failed and
  passed on one commit and variant (retries, re-runs). Long test IDs and branches are cut with
  an ellipsis; hover for the full value.
- **Windows:** every page counts back from now (7, 30 or 90 days, or all history), as
  `siftwise report` does; `siftwise flaky` instead ends its window at the repo's newest run.
  A window with nothing in it while older data exists says so and links to wider ones.
- **The session:** the browser gets a random session ID in a cookie (HttpOnly, SameSite=Strict,
  `Path=/ui`, Secure, 4 hours); the server stores only its SHA-256 and which token signed in,
  never the token. Every page checks that token again, so a revoked or deleted token's
  session (or an admin session after a new `SIFTWISE_API_TOKEN`) is refused at the next
  click; `siftwise token revoke` also deletes the token's sessions at once. Sign out deletes
  it. The API
  doesn't accept the cookie: scripts and CI still need a Bearer token.
- **HTTPS:** the cookie is Secure, so the dashboard needs HTTPS, except on `localhost`
  (plain HTTP works there, for a quick look). Behind a TLS reverse proxy, start the server
  with the proxy's address, so it believes the proxy's `X-Forwarded-Proto` and
  `X-Forwarded-Host` (the login form checks the page's public origin, and the cookie needs to
  know it's on HTTPS):

  ```sh
  SIFTWISE_DASHBOARD=1 siftwise server start --host 0.0.0.0 --forwarded-allow-ips 10.0.0.2
  ```

  (or `SIFTWISE_FORWARDED_ALLOW_IPS`; `*` trusts any peer, only safe when nothing but the proxy
  can reach the server). Headers from any other peer are ignored.
- **Recorded selections (0.4):** the Action's and the GitLab template's select step sends
  its CI run with `/select` (`ci`), and the server records the selection it returned under that
  run, attempt and variant: one row per attempt, or one per leg when the select step's
  `variant` is set. Laptop (`siftwise select`) and MCP calls never send it and are never
  recorded. After the attempt's last upload, the rollup step (or record in a single job) stores
  its outcome once (`POST /repos/{repo}/outcome`): each leg's failures by verdict, which of
  them the selection ran, and its `fail-on` verdicts. A run from a client older than 0.4, or
  whose select step didn't reach the server, has no selection, and its page says which. Every
  page says how many CI runs in the window have a recorded selection ("selections recorded for
  80 of 112 CI runs"), so partial data never looks complete.
- **Storage:** a selection keeps its selected tests as 4-byte test keys in risk order (a test's
  rank is its position), plus its five highest-risk tests with their reasons. Measured on
  replayed PR runs (2026-11-20), a selective row's median is 78 KB on rdflib (18,219 tests
  selected), 6.3 KB on substrate (630) and 1.4 KB on dropwizard (26); a full-suite row is
  under 1 KB (median 0.4 to 0.5 KB). With `variant` set on a
  big matrix, every leg stores its own row: 22 legs of rdflib would be 22 times that.
- **The numbers:** each is defined once, below; hover a heading or number for it.
- **What else it shows, and what it can't:** recall comes from shadow runs only
  ([Shadow mode](#shadow-mode)); without shadow runs the overview says so. Verdicts are
  computed when a run's page opens, as the PR comment computes them (a few seconds for a big
  matrix with thousands of failures).
- **Safety:** test names, branches and repo names are escaped everywhere; pages are sent with a
  Content-Security-Policy that allows no scripts, `frame-ancestors 'none'` and
  `Cache-Control: no-store`; sign-in and sign-out are protected against cross-site requests.
  There is no rate limit on sign-in: stored tokens are 256-bit random, but the admin token is
  as strong as you made it.

### How these numbers work

The dashboard's overview, `GET /repos/{repo}/ci` and `siftwise report` compute every CI number
with one module (`core/ci_stats.py`), so the three show the same values for the same window.

- **CI run:** one CI run attempt (run ID and attempt number) with at least one upload. Each
  attempt counts once: re-running the whole workflow is a new attempt, so a new CI run.
  Re-run uploads of failing tests (`rerun-unknown`) are not runs. An upload without a CI run
  ID is a run of its own (it can't have a selection).
- **Window:** a run is in it when any of its uploads started within the last N days, counted
  back from now (UTC). The API takes `days` from 1 to 365 (default 30).
- **Per day or week** (the CI page; the API's `by=day|week`): each run counts in the UTC day,
  or week from Monday 00:00 UTC, of its newest upload, so the periods add up to the window.
  Empty periods are listed. By day covers at most 370 days.
- **Verdicts computed later:** runs whose outcome the outcomes backfill stored
  ([Outcomes for older runs](#outcomes-for-older-runs)); counted apart, and never as a
  selection.
- **Slowest tests:** each test's mean duration from test history (its non-skipped attempts in
  the server's stats window), "mean over the last N runs" (the runs it ran in there); only
  tests with a non-skipped result in the page's window. No percentiles: history keeps the mean.
- **Main and pull requests:** *main* = a run with an upload on the repo's default branch, as
  the uploader reported it (`is_main`: the Action reads the default branch from the GitHub
  event, the GitLab template from `CI_DEFAULT_BRANCH`, `siftwise record` takes `--main`), so a
  `master` or `develop` default works; the branch's name is never compared with "main". *Pull
  requests and other branches* = every other run (the API's `branch=prs`; `all` = both).
- **Selections recorded (coverage):** runs with a recorded selection, of all runs in the
  window. Always shown. Runs without one (an older client, a select step that didn't reach the
  server) count here and nowhere else.
- **Shadow runs:** recorded runs whose selection was a shadow run's. They ran the full suite,
  so they're counted apart and never feed the numbers below except their own line.
- **Selective and full-suite runs:** of the other recorded runs, *selective* = every selection
  of the run (one, or one per matrix leg) was selective; else *full suite*, listed by reason
  code (`build_file`, `unmapped_file`, `no_history`, ...; a run with several reasons counts
  under each). Shown as "39% (9 of 23)": a share always comes with its counts, and is rounded
  down, so a part never reads as all.
- **Median share of tests selected:** in each selective run, selected tests / known tests
  (the tests history knows: seen in the last 50 CI runs); the median over selective runs, with
  how many runs.
- **Test time saved (estimated):** in a selective run, for each uploaded leg, the leg's
  *baseline* minus its measured test time (each test's final attempt, Go subtests left out).
  The baseline is the median measured test time of the same variant's full-suite legs (their
  selection was the full suite, or a shadow run's) that started in the 30 days before this
  leg, never after it, and needs at least 3 of them. Why not the full-suite estimate `/select`
  returns (each known test's mean duration, summed): matrix legs run different tests
  (platform-only tests, skips), so charging every leg every known test overstated the saving.
  On rdflib that estimate was 413 s for a leg that measured 231 s, so a selective run of 99%
  of the tests looked like it saved 45%. `/select` now sizes a CI leg by its own variant
  (see the next item), which is much closer, but the baseline stays: it is measured.
- **`/select`'s estimate for a CI leg (`estimated_ms`):** when the request names the leg's
  variant (`ci.variant` or `shadow.variant`: the Action's and GitLab's select step send the
  `variant` input, `SIFTWISE_VARIANT`), the estimate counts only the known tests seen on that
  variant within the stats window (90 days), at that variant's mean durations;
  `estimated_ms.variant` says which. A test seen only on other legs isn't in it. Without a
  variant, or for one the server has no stats for yet, it is every known test at its mean
  over all variants, as before. `siftwise select` and MCP send no variant: their estimates
  stay the all-variant ones. Checked on rdflib without peeking (stats from runs before
  2026-10-02 17:55 UTC, then the 55 full-suite legs of the 5 CI runs after it, 18 variants):
  estimate ÷ measured went from a median of 2.23 (range 0.96-5.99, 6 legs within 20%) to 1.15
  (0.89-5.02, 32 within 20%). What remains is durations drifting (the same tests ran faster
  than their 90-day mean: 3.14 on macOS and Windows at 1.6-1.7×) and one leg whose job
  changed (3.11-ubuntu-latest: 892 tests from earlier runs in the window no longer ran). Summed over runs, and the median per run, with how
  many runs. These are sums of test durations, not wall-clock CI time (tests run in parallel,
  and setup isn't counted). Legs without a baseline yet or without a measured upload are left
  out (a measured 0 means the upload reported no durations: no measured time), and the page,
  the report and the API say how many ("based on 12 of 17 selective runs (9 legs left out)",
  `time_saved.left_out` and `legs_left_out`). Under 5 counted runs the figure still shows,
  marked "too few runs for a reliable figure (N runs)" (`time_saved.low_confidence`).
  Checked on rdflib's replayed full-suite legs, where nothing was skipped so the saving should
  be 0: baseline minus measured had a median of +0.6% of the baseline and a middle half of
  -22% to +11% (213 of 301 legs had a baseline; 22 legs measuring 0 left out;
  [method](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#ci-numbers-time-saved-baseline-bias-check-85)). So no bias,
  but per-leg noise of about +-20%: read small sums and few runs with care. A leg that took longer than
  its baseline saves a negative amount, kept as it is (never clipped to 0), so the sum isn't
  biased up. The run page shows each selective run's baseline the same way.
- **Shadow runs, would have saved (measured):** on each compared shadow run, its measured test
  time minus the measured time of the tests its selection would have run. Never added to the
  test time saved: those runs ran everything.
- **Failures in selective runs:** for selective runs whose outcome is stored (the rollup step,
  or record in a single job), each run's distinct failing tests (final attempt failed or
  errored, any leg), how many the selection ran (named, or its file, package or class ran
  whole) and how many ran outside it. **Rank:** for the failing tests the selection named, the
  median of their risk rank (1 = run first), and the median over runs of each run's
  best-ranked failure.
- **No recall from selective runs.** In a selective run a test that wasn't selected didn't
  run, so a failure it would have shown can't be seen: these numbers never say how many
  failures siftwise missed. Recall comes only from [shadow runs](#shadow-mode), which run the
  full suite and compare it with the selection (`siftwise report`'s first line, the overview's
  Recall section).
- **An empty window** says "no recorded selections in this window", never 0% or 0 min.

### Outcomes for older runs

A CI run's outcome (its failures by verdict, which of them the selection ran) is stored by its
own rollup step from 0.4 on. Runs uploaded by older clients, or whose outcome step failed,
have none, so the CI numbers can't count their failures. Store them once, after upgrading:

```sh
SIFTWISE_API_TOKEN=<a write token> siftwise outcomes backfill --repo acme/shop --dry-run
SIFTWISE_API_TOKEN=<a write token> siftwise outcomes backfill --repo acme/shop
```

- **What it does:** every CI run attempt with an upload and no outcome, oldest first, gets the
  outcome the server's own outcome call computes, in batches of at most 100 attempts and
  60 seconds a request (`POST /repos/{repo}/outcomes/backfill`; a `write` token). It prints
  how many it computed, skipped and failed. Stop it any time and run it again: attempts done
  are skipped, so a second run changes nothing. `--dry-run` only counts.
- **Labels:** everywhere they appear (a run's page, the runs list, the CI page) these say
  "verdicts computed later", plus "no selection recorded" when the run has no recorded
  selection (an older client). A run whose select step recorded a selection but whose outcome
  step failed is only "verdicts computed later". A backfilled outcome never adds a selection:
  such runs still count in coverage only.
- **No peeking:** each verdict uses only what a live outcome call could have read. Triage
  reads only runs that ran before the attempt, the change links and `known_flaky` list the
  attempt's own uploads stored, and file paths reported by then. For a run uploaded by CI
  itself (its last upload within a day of the run), history is also cut at its last upload: a
  run that ran earlier but was uploaded later doesn't count.
- **What it can't recover:** a run imported later (`scripts/backfill.py`, uploads days after
  the run) had no live moment, so its history is every run that ran before it, whenever it
  was uploaded. The server's stats window (`SIFTWISE_STATS_WINDOW_DAYS`) is today's, not the
  one set then. Anything else `.siftwise.toml` held then that the uploads didn't store can't
  be read back.
- **With live CI:** a live outcome call and the backfill never write one run at once, and the
  live one wins: the backfill skips a run that has an outcome, and a later live call replaces a
  backfilled one.

### Seed history from past CI runs

Backfill a repo's past GitHub Actions runs (here rdflib, which uploads one JUnit artifact per
matrix leg) instead of waiting for new ones. `GITHUB_TOKEN` needs `actions:read` and
`contents:read`:

```sh
export GITHUB_TOKEN=...
uv run python scripts/backfill.py --repo RDFLib/rdflib --workflow validate.yaml \
    --artifact-pattern '*-pytest-junit-xml' --max-runs 20 --batch
```

### Record results from other CI systems

On GitHub, use the [GitHub Action](#github-action); on GitLab, the [CI template](#gitlab-ci).
Elsewhere, upload JUnit XML after each test run:

```sh
siftwise record junit.xml --repo acme/shop --branch feature-x --ci-run-id 1234 \
    --base origin/main --started-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
```

Uploads are idempotent per `(repo, ci_run_id, run_attempt, variant)`: a re-upload stores
nothing new. For a matrix, give each leg a `--variant` (e.g. `ubuntu-py3.12`) and
`--defer-rollup`, then run `siftwise rollup --repo acme/shop` once after all legs. With
`--base`, `record` also stores what the change links to, which triage needs to tell whether a
later failure was related to this run's change.

### Triage from the CLI

`siftwise triage` reads a run's JUnit reports and its diff, and gives each failing test a
verdict:

```sh
siftwise triage junit.xml --repo acme/shop --base origin/main --variant ubuntu-py3.12 \
    --ci-run-id 1234 --fail-on new_regression
```

```text
new_regression  high   tests.test_cart::test_total
    tests/test_cart.py tests changed src/cart.py
pre_existing    high   tests.test_db::test_query
    failing on main on ubuntu-py3.12 since 4f2a9c1 (3 main runs)
flaky           medium tests.test_net::test_fetch
    flaky 1 time in 90 days (1 unrelated fail-then-pass)
siftwise: 3 failing test(s): 1 new regression, 1 pre existing, 1 flaky, 0 unknown
```

The rules, in order, are in [the architecture doc](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md#triage-verdicts).
Only runs before the triaged one count, so triaging an old run gives the answer it would have
got live. `--json` prints the verdicts with their evidence. Exit codes: 0 ok, 1 API error, 2
usage error, 4 a failure got a `--fail-on` verdict (off by default). 500 failures on rdflib
take 0.22 to 0.24 s.

## GitHub Action

Three composite actions in this repo. They install the light CLI from the action's own
checkout and never block CI: if the server is unreachable, times out or returns an error,
`select` outputs `mode: full` and `record`/`rollup` log a warning. The only exception is
[`fail-on`](#fail-on), which you opt into.

| Action | When | What |
|---|---|---|
| `actions/select` | before tests | picks tests, riskiest first ([`order`](#risk-order)); outputs `mode`, `command`, `selected`, `total`, `reason`, `junit-dir` (and the [shadow](#shadow-mode) outputs); posts one sticky PR comment and a job summary |
| `actions/record` | after tests, `if: always()` | uploads JUnit with the run ID and attempt, the PR head commit (not the merge commit), branch, variant, start time, changed files and [`known_flaky`](#flaky-tests); optionally [re-runs unknown failures](#flaky-tests); in a single job, then [triages the failures](#failure-verdicts) and reports a [shadow run](#shadow-mode) |
| `actions/rollup` | once after a matrix | [triages the failures](#failure-verdicts) of every leg and reports a [shadow run](#shadow-mode), then updates test stats once for all legs |

**Setup:**
- **Secrets:** `SIFTWISE_URL` (your server) and `SIFTWISE_TOKEN` (a [write token](#tokens)
  for the repo, or the server's admin `SIFTWISE_API_TOKEN`).
- **Permissions:** `contents: read`, `actions: read` (the run's start time) and
  `pull-requests: write` (the comment).
- **Full history:** check out with `fetch-depth: 0`. `select` fails with a clear message on a
  shallow clone, the only way it fails.
- **Version:** pin a release tag (the examples use `@v0.4.0`) or a commit SHA for
  reproducible CI. The actions install the CLI from their own checkout, so the CLI's version
  always matches the tag.
- **Runners:** tested on GitHub-hosted `ubuntu-latest`, `macos-latest` and `windows-latest`
  ([action-os.yml](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/.github/workflows/action-os.yml)),
  not on self-hosted runners. The actions' steps are bash: on Windows that's Git Bash, which
  GitHub's Windows runners have; a self-hosted Windows runner needs Git Bash's `bash` on
  `PATH`. They install uv (`astral-sh/setup-uv`) and Python 3.12, so the runner needs network
  access.

**Advanced: `SIFTWISE_HEAD_SHA`.** For a workflow that tests another commit than the event's
(it built and checked out a different commit, or made one in the job), set
`SIFTWISE_HEAD_SHA` to that commit's full 40-character SHA, e.g. through `$GITHUB_ENV`: all
three actions then diff, record and triage that commit instead of the PR head or
`GITHUB_SHA`, and each logs a notice saying so. It must be a full hex SHA of a commit in the
checkout (`rollup` without a checkout checks only the format); anything else fails the step,
with no fallback to the event's commit. Set `base-ref` too unless the event's base is in the
same history.

**Never use these actions with `pull_request_target`.** That event runs with secrets on code
from the PR, so a fork could read your siftwise token. Use `pull_request`: on fork PRs, secrets
are empty, so `select` runs the full suite and skips the comment, `record` skips the upload,
and there are no failure verdicts.

### Single job

```yaml
name: CI
on:
  push:
    branches: [main]
  pull_request:
permissions:
  contents: read
  actions: read
  pull-requests: write
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - run: pip install -r requirements.txt   # your install step

      - id: siftwise
        uses: PramodBasavarajMenasi/siftwise/actions/select@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}

      - name: Tests
        env:
          MODE: ${{ steps.siftwise.outputs.mode }}
          COMMAND: ${{ steps.siftwise.outputs.command }}
          JUNIT_DIR: ${{ steps.siftwise.outputs.junit-dir }}
        run: |
          if [ "$MODE" = selective ]; then
            # Shell-quoted by siftwise; each pytest command writes its own report to JUNIT_DIR.
            if [ -n "$COMMAND" ]; then eval "$COMMAND"; else echo "No tests affected."; fi
          else
            pytest --junitxml="$JUNIT_DIR/full.xml"   # your normal full suite
          fi

      - if: always()
        uses: PramodBasavarajMenasi/siftwise/actions/record@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
```

Pass the command through `env:` as above, never as `${{ }}` inside `run:`, so the shell sees
it once, quoted. `record` uploads `**/junit*.xml` plus everything in the select step's
`junit-dir` (its `junit` input takes other globs). For Go, write JUnit with
`gotestsum --junitfile` or go-junit-report.

### Matrix

Give each leg a `variant` (e.g. `ubuntu-latest-py3.12`), the same value on `select` and
`record`. Each leg records its results under its own variant and skips the per-upload stats
rollup; one `rollup` job runs after every leg:

```yaml
jobs:
  test:
    strategy:
      matrix:
        os: [ubuntu-latest, macos-latest]
        python: ["3.11", "3.12"]
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      # ... set up Python and install, as above ...
      - id: siftwise
        uses: PramodBasavarajMenasi/siftwise/actions/select@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
          variant: ${{ matrix.os }}-py${{ matrix.python }}   # the same value as record's
          comment: ${{ strategy.job-index == 0 }}   # one leg comments, or they race
      # ... the Tests step, as above ...
      - if: always()
        uses: PramodBasavarajMenasi/siftwise/actions/record@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
          variant: ${{ matrix.os }}-py${{ matrix.python }}

  siftwise-rollup:
    needs: test
    if: always()
    runs-on: ubuntu-latest
    steps:
      - uses: PramodBasavarajMenasi/siftwise/actions/rollup@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
```

The rollup job needs no checkout: the server already has what each leg recorded.

Without a time budget, `variant` on `select` doesn't change which tests are selected. With one
(`budget`, sent as `budget_seconds`), the budget is packed using that variant's durations, so
a leg may fit more or fewer tests. With `variant` set (since 0.4):

- each leg's selection is [recorded](#dashboard) under its own variant, one per leg, instead
  of one for the whole run;
- `/select`'s time estimate and a [time budget](#time-budget) use that variant's own tests and
  durations ([#104](https://github.com/PramodBasavarajMenasi/siftwise/issues/104)), once the
  server has stats for it;
- the dashboard's time saved compares each leg with the same variant's full-suite runs, and
  whether a leg ran the full suite comes from its own selection (legs can differ, e.g. a
  graph that fails on one OS).

Without it, the run gets one selection for every leg, and estimates mix every variant's
durations. One row per leg costs storage: a selective row can be tens of KB per leg on a big
repo (see the Storage note under [Dashboard](#dashboard)).

### Failure verdicts

After the run's last upload (`rollup` after a matrix, `record` in a single job: its `triage`
input, `auto`, `true` or `false`), siftwise triages the failing tests from what the uploads
stored, including the change links `record` computed. The sticky PR comment gets a
**Failures** section under the selection:

- a summary line, e.g. "2 new regressions, 1 unknown, 1 flaky, 1 pre-existing", counting each
  test once, under its worst verdict over the legs;
- a table of test, verdict, confidence, legs and one reason: new regressions first, then
  unknown; flaky and pre-existing collapsed below. `all` means every recorded leg got that
  verdict;
- at most 20 rows per table, then "+N more"; the job summary has the full list (up to 500).

The comment is left alone if the PR got new commits since the run started, and a new push's
selection drops the old commit's failures. Raw failure messages are never shown (the comment
is public). Outputs: `verdicts-available`, `counts` (JSON, per verdict) and `report` (the
summary's Markdown, as a file). How each verdict is decided:
[triage verdicts](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md#triage-verdicts).

### fail-on

`fail-on` (on `rollup`, or `record` in a single job) fails the step when a failure gets one of
the listed verdicts, on any leg:

```yaml
      - uses: PramodBasavarajMenasi/siftwise/actions/rollup@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
          fail-on: new_regression,unknown
```

- **It can only add a failure.** A leg whose tests failed is already red. To let siftwise
  decide, give the test steps `continue-on-error: true` and make the rollup job the required
  check.
- **Gate on `new_regression,unknown`.** `new_regression` alone lets `unknown` through, and
  `unknown` is common (a new test, an unknown diff, an unrelated failure with no flaky history).
- **With `fail-on` set, unavailable verdicts fail the step too** (fail closed): a server
  that's down or erroring, a timeout, or nothing recorded for the attempt. A real failure
  can't pass while siftwise is unreachable.
- **Except without a siftwise token:** fork PRs get no secrets, so the step warns
  `fail-on skipped: no siftwise token (fork PR?); this run is not gated` and passes. Keep
  another required check on fork PRs. A missing `SIFTWISE_TOKEN` secret on your own repo looks
  the same: watch for that warning.
- **A PR can't excuse its own failures with `known_flaky`:** `record` applies the PR base
  commit's list ([Flaky tests](#flaky-tests)).

Without `fail-on` (the default), siftwise never fails anything.

### Flaky tests

Two ways to keep known flakes from reading as regressions, both in `record`:

```yaml
      - if: always()
        uses: PramodBasavarajMenasi/siftwise/actions/record@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
          rerun-unknown: 2         # re-run unknown failures up to twice
          rerun-prefix: uv run     # how pytest or Jest runs in your job (poetry run, npx)
```

- **`known_flaky`** in [`.siftwise.toml`](#configuration): a failing listed test not linked to
  the change is flaky (medium); linked, it's unknown ("re-run to tell"). For a pull request,
  `record` applies the **base commit's** list (`known-flaky-source: base`, the default), so a PR
  can't mark its own failures flaky; when the PR changes the list, the comment says
  "known_flaky changes in this PR apply after merge". `known-flaky-source: head` applies the
  PR's own list instead. A push always applies its own.
- **Entries can expire:** `{ test = "tests/test_db.py::test_pool", until = "2026-12-31" }`
  next to plain globs. An entry applies through its `until` date and stops applying the day
  after. What decides is the **UTC date the CI run started** (the Actions API's
  `run_started_at`; on GitLab, the pipeline's creation time), which `record` applies and
  stores with the run, so the run's verdicts stay the same whenever they're triaged again. It
  isn't a commit date, which a commit's author sets. A local `siftwise triage` and the MCP
  tools use today in UTC. An expired entry is left out, and the PR comment (or GitLab note)
  says "known_flaky entry expired: <test> (until <date>)" so it gets removed or renewed.
  Because a PR runs with its base commit's list, a PR that adds an entry or extends an
  `until` doesn't excuse its own failures: the change applies after merge.
- **Finding candidates:** `siftwise flaky --repo acme/shop` lists the tests that failed and
  passed on the same commit and variant (retries, re-runs) in the last 30 days of the repo's
  history (`--days`, `--min-runs`), with how often and when, marks the ones `known_flaky`
  already lists (or lists with an expired date), and prints entries to paste for the rest,
  each with an `until` 90 days out (`--until`, or `--until none`). It only suggests; it
  changes nothing. It compares with the `.siftwise.toml` of the checkout it runs in;
  elsewhere, with the list the repo's newest main run applied. It needs only a
  [read token](#tokens).
- **`rerun-unknown: N`** (0 to 3, default 0): after uploading, `record` triages its own leg,
  re-runs failures whose verdict is in `rerun-verdicts` (`unknown`, or
  `unknown,new_regression`) with the test's own runner, and records each re-run (all of a
  round's reports in one upload). A test that passes on one is **flaky**, high; one that fails
  again keeps its verdict, with a note. The re-runs are uploads, so `record`'s token must be a
  [write token](#tokens), as for the run itself.
- **Runners**, chosen per failing test from its ID and file and the checkout:

  | Runner | When | Re-run command | Report |
  |---|---|---|---|
  | pytest | a test ID that maps to a file in the checkout | `[prefix] pytest -p no:cacheprovider <node IDs>` | `--junitxml` in the runner's temp dir |
  | Go | an import path in one of the checkout's modules (the root's `go.mod`, a `go.mod` below it, `go.work`'s) | per package, in its module's directory: `gotestsum ... -- -count=1 -run '^(TestA\|TestB)$' <package>`, or `go test -json` with the same flags when gotestsum isn't on PATH | gotestsum's JUnit, or `go test -json` converted by siftwise |
  | Jest | a JS/TS test file under a `package.json` or `jest.config.*` with Jest: the one the JUnit names (jest-junit's `addFileAttribute` or `usePathForSuiteName`), else the one test file in the checkout whose string literals make up every test name of the report's suite | per file, from that package: `[prefix] jest --ci --runTestsByPath <file> -t '^(<full name>\|...)$'` | jest-junit (it must be installed, as for the CI run) |
  | Maven | a Java class and method, `pom.xml` at the root | `mvn -B -Dtest=Class#m1+m2,Other#m3 test` (`./mvnw` when present) | the `target/surefire-reports` files the re-run wrote, copied out (then put back as they were) |
  | Gradle | a Java class and method, `build.gradle[.kts]` or `settings.gradle[.kts]` at the root | `gradle test --continue --tests Class.method ...` (`./gradlew` when present) | the `build/test-results` files the re-run wrote, copied out (then put back as they were) |

  JUnit 5 display names (Gradle's reports name tests by them; so does Surefire's phrased
  reporter, for classes too) re-run by the method that carries them, read from the class's
  source: a method's `@DisplayName`, or a `@ParameterizedTest` / `@RepeatedTest` invocation
  that its name template (or JUnit's default) produces, which re-runs every case of the
  method. A name more than one method may carry (two equal display names, a display name
  that isn't a string literal, a `@DisplayNameGeneration`, a `@TestFactory`) isn't re-run,
  with the reason, and keeps its verdict.

  Go subtests re-run through their top-level test; Java parameter lists and `[n]` indexes are
  dropped (all of a method's cases run). Names that reach a regex are escaped; Java class and
  method names must be plain identifiers, else the test isn't re-run. A test whose runner can't
  be told isn't re-run, with a warning.
- **`rerun-prefix`** goes in front of the pytest and Jest commands, split like a shell would,
  e.g. `uv run`, `poetry run`, `npx`, `yarn`. Go, Maven and Gradle never get it (a prefix for
  one language would break another in a mixed repo): siftwise uses gotestsum if it's on PATH
  (`go install gotest.tools/gotestsum@latest` before `record`), else `go test -json`, and the
  repo's `./mvnw` or `./gradlew` if present, else `mvn` or `gradle`.
- **Limits:** at most `rerun-max-tests` tests (20) within `rerun-timeout-minutes` (10) for all
  rounds and runners. Tests whose file isn't in the checkout aren't re-run. Every command runs
  without a shell. A re-run's report must name the test as the CI run did: with custom
  jest-junit name templates (or settings only the test step had), the re-run may not match,
  and the test keeps its verdict. Without jest-junit's `addFileAttribute`, a Jest suite whose
  test names two test files could both make (or none) isn't re-run, with a warning: never a
  guess.
- **Maven and Gradle reports:** both write a re-run's reports where the CI run's are (Surefire
  can't be pointed elsewhere from the command line, and Gradle empties its results directory,
  leaving only the re-run classes'). So `record` backs up every `TEST-*.xml` under
  `target/surefire-reports` and `build/test-results` before a re-run, copies the re-run's out,
  and puts the CI run's back afterwards, also when the re-run fails or times out (a file it
  can't put back is a warning). Other output isn't restored: Surefire's `.txt` summaries,
  Gradle's HTML report (`build/reports/tests`) and binary results, compiled classes. A Gradle
  daemon can keep writing after a timeout. A build that puts its reports elsewhere (its own
  `reportsDirectory`) gets no re-runs: no report is found, and the re-runs stop with a warning.
- **Fail open:** any problem is a warning and the verdicts stay what they were. Re-runs never
  turn a red job green; the PR comment and `fail-on` use the verdicts after them. Outputs:
  `rerun-tests`, `rerun-passed`.

### Shadow mode

How often would siftwise's selection have missed a real failure? On a sampled run the full
suite runs while siftwise stores what it would have selected; after the run is recorded, the
server checks every failure against that selection:

```yaml
      - id: siftwise
        uses: PramodBasavarajMenasi/siftwise/actions/select@v0.4.0
        with:
          server-url: ${{ secrets.SIFTWISE_URL }}
          token: ${{ secrets.SIFTWISE_TOKEN }}
          shadow: 10%          # or always; off by default
```

- **Sampling:** `off` (default), `always`, or a percentage of CI runs, by a hash of the run ID,
  so every matrix leg and re-run attempt agrees. Matrix legs can set `variant` on `select` (the
  same value as `record`'s) to store a selection per leg.
- **A shadow run always runs the full suite** and records its results as usual; shadow mode
  never fails or shortens a run.
- **The report:** where verdicts are computed, the PR comment and job summary get a line like
  "**Shadow run:** would have run 197 of 900 tests (56% time saved) and caught 1 of 2
  failures", then each missed test with its cause (see the screenshot above). Time saved is
  measured on the run's own durations. Failures triage calls flaky are counted apart, never as
  misses.
- **Not counted, with a warning:** a selection the server couldn't store, siftwise unreachable
  at select time, or a comparison that failed.

Recall over time comes from `GET /repos/{repo}/recall?days=30`, or `siftwise report`
(example output):

```sh
siftwise report --repo acme/shop --days 30
# Recall 98.7% (148 of 150) over 40 shadow runs; selective runs only: 96.0% (48 of 50) over 25
```

The first figure counts every shadow run, including those where siftwise would have run the
full suite anyway, so the report always shows the selective-only figure next to it. Below come
the misses by verdict and cause, the measured time saved, the runs not counted, and each miss.
`--by week` prints the same per week:

```text
Week of     Runs  Recall (all)        Selective  Recall (selective)  Caught  Missed  Time saved
2026-09-28    11  100.0% (41 of 41)           7  100.0% (13 of 13)       41       0         38%
2026-10-05    12  98.0% (49 of 50)            8  95.0% (19 of 20)        49       1         41%
```

Each miss gets a cause, from evidence the server already has:

| Cause | Evidence |
|---|---|
| `budget` | a [time budget](#time-budget) left out a test the selection had (counted in recall, and shown apart) |
| `new_test` | no result for the test before the run |
| `flaky_history` | flaky before, but not called flaky this time |
| `config_gap` | a non-code file (data, fixture, golden file) changed in the test's own directory, which no import graph follows; the report suggests a `[[depends]]` rule for you to review |
| `no_link` | the change is known and nothing in it links to the test (the report lists what changed) |
| `unknown` | the run's change links weren't recorded, or the test was linked but not selected (the report warns: possibly a selector bug) |

[action-e2e.yml](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/.github/workflows/action-e2e.yml) runs all three actions against a real server
on every push and PR of this repo: verdicts, `fail-on`, a shadow run with a miss,
`known_flaky` and `rerun-unknown`.

#### CSV output

Use `--csv` to export the report as CSV instead of human-readable output:

```sh
siftwise report --repo acme/shop --days 30 --csv
```

The summary CSV contains five columns:

| Column | Description |
|---|---|
| `runs` | Total number of shadow runs |
| `selective_runs` | Number of selective shadow runs |
| `caught` | Failures caught across all shadow runs |
| `missed` | Failures missed across all shadow runs |
| `time_saved_min` | Measured test time saved, in minutes |

Example summary CSV:

```csv
runs,selective_runs,caught,missed,time_saved_min
40,25,148,2,40.0
```

To export one row per week, combine `--csv` with `--by week`:

```sh
siftwise report --repo acme/shop --days 30 --csv --by week
```

Weekly CSV includes an additional `week` column containing the week's starting date in UTC:

```csv
week,runs,selective_runs,caught,missed,time_saved_min
2026-10-05,3,2,49,1,40.0
2026-10-12,0,0,0,0,
```

Time saved is expressed in minutes and rounded to one decimal place. If measured time is unavailable for a period, its `time_saved_min` field is empty.

## GitLab CI

A CI template, [`gitlab/siftwise.gitlab-ci.yml`](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/gitlab/siftwise.gitlab-ci.yml),
with three hidden jobs around `siftwise gitlab select|record|rollup`. They run the same steps
as the GitHub Action, with the same rules: they fail open, use the merge request's base for
`known_flaky`, support shadow mode and `rerun-unknown`, and fail only through `fail-on`.

| Your job | `extends:` | What it does |
|---|---|---|
| `siftwise-select` | `.siftwise-select` (stage `.pre`) | picks the tests; passes `SIFTWISE_MODE`, `SIFTWISE_COMMAND_FILE`, `SIFTWISE_SELECTED`, `SIFTWISE_TOTAL`, `SIFTWISE_REASON` and `SIFTWISE_JUNIT_DIR` (plus the shadow outputs) to later jobs as a dotenv report; writes the selection into one sticky merge request note |
| your test jobs | `.siftwise-record` | its `after_script` uploads the job's JUnit (`**/junit*.xml` and `.siftwise-ci/junit/`) with the pipeline ID, the merge request's source commit (never a merged results commit), the branch, the variant, the changed files and the base commit's `known_flaky`; optionally re-runs unknown failures |
| `siftwise-rollup` | `.siftwise-rollup` (stage `.post`, `when: always`) | triages every test job's failures into the note, applies `fail-on`, reports a shadow run, then updates the test stats once |

Each job writes its reports under `.siftwise-ci/` (artifacts, kept 1 week): `select.md`,
`failures.md`, and the dotenv files. GitLab has no job summary, so these files are where to
look.

**Setup:**
1. **Include the template by a release tag and its hash**, never a branch. The tag fixes what
   runs in your pipelines with your tokens; GitLab rejects the file if it changes
   ([`include:integrity`](https://docs.gitlab.com/ci/yaml/#includeintegrity), GitLab 17.9+). Get the hash
   with `curl -sL <url> | openssl dgst -sha256 -binary | openssl base64 -A`. Each template
   installs its own release (`pip install siftwise==<version>`). Or copy the file into your
   repository and `include: local:` it.
2. **CI/CD variables** (Settings > CI/CD > Variables): `SIFTWISE_SERVER` (your server, https),
   `SIFTWISE_TOKEN` (a [write token](#tokens) for the project, or the server's admin
   `SIFTWISE_API_TOKEN`; Masked and hidden) and, for the note,
   `SIFTWISE_GITLAB_TOKEN` (Masked and hidden). Choosing between protected and not:
   [protected or unprotected](#protected-or-unprotected-variables).
3. **Full history:** the select and test jobs set `GIT_DEPTH: "0"`; new GitLab projects clone
   20 commits. On a shallow clone, `select` fails with that fix and the pipeline runs the full
   suite (the select job has `allow_failure: true`).
4. **Images:** the select job uses `python:3.12-bookworm`, which has git. For Go import graphs,
   give it an image with Go and Python 3.11+. The record step runs in your test job's image,
   which needs Python 3.11+ (`python3 -m venv`).

```yaml
include:
  - remote: https://raw.githubusercontent.com/PramodBasavarajMenasi/siftwise/v0.4.0/gitlab/siftwise.gitlab-ci.yml
    integrity: sha256-<base64 SHA-256 of that file>

workflow:  # merge request pipelines for open MRs, branch pipelines otherwise
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS
      when: never
    - if: $CI_COMMIT_BRANCH

siftwise-select:
  extends: .siftwise-select

test:
  extends: .siftwise-record
  image: python:3.12
  script:
    - pip install -r requirements.txt
    - |
      if [ "$SIFTWISE_MODE" = selective ]; then
        # Shell-quoted by siftwise; each pytest command writes its report to .siftwise-ci/junit.
        if [ -s "$SIFTWISE_COMMAND_FILE" ]; then sh "$SIFTWISE_COMMAND_FILE"; else echo "No tests affected."; fi
      else
        pytest --junitxml=.siftwise-ci/junit/full.xml   # your full suite
      fi
  artifacts:
    reports:
      junit: .siftwise-ci/junit/*.xml

siftwise-rollup:
  extends: .siftwise-rollup
  variables:
    SIFTWISE_FAIL_ON: new_regression,unknown   # optional: see fail-on
```

**The Tests tab:** GitLab's pipeline Tests tab and the merge request's test summary show only
the reports a job declares under `artifacts:reports:junit` ([unit test
reports](https://docs.gitlab.com/ci/testing/unit_test_reports/)), never what siftwise
uploads to its own server. `.siftwise-record` declares `.siftwise-ci/junit/*.xml`: siftwise's
pytest commands write their reports there, so write your full suite's report there too (as
above). Go, Jest, Maven and Gradle commands don't take a report path from siftwise: point
their JUnit output at `.siftwise-ci/junit/` (gotestsum `--junitfile`, jest-junit's
`JEST_JUNIT_OUTPUT_DIR`), or declare their own report paths in your job (a job's
`artifacts:reports:junit` replaces the template's). Reports written in `after_script` are
uploaded too: it runs before the artifact upload.

If `siftwise-select` failed or didn't run, `SIFTWISE_MODE` is empty and the test job runs the
full suite. Test jobs that use `needs:` must list `siftwise-select` to get its variables. If
your test job has its own `after_script` or artifact `paths`, add
`!reference [.siftwise-record, after_script]` and `.siftwise-ci/` to them.

**Matrix:** give each test job a `SIFTWISE_VARIANT`, set in the job (not globally). The
template's record step defers the stats and the verdicts to `siftwise-rollup`, which runs
once after every leg. The GitHub matrix above, on GitLab (`OS` picks the runner by
[tags](https://docs.gitlab.com/ci/yaml/#tags); use your runners' tags):

```yaml
siftwise-select:
  extends: .siftwise-select

test:
  extends: .siftwise-record
  image: python:$PY   # Docker runners; a shell runner ignores it
  parallel:
    matrix:
      - OS: [linux, macos]
        PY: ["3.11", "3.12"]
  tags: [$OS]
  variables:
    SIFTWISE_VARIANT: $OS-py$PY   # record uploads this leg's results under it
  script:
    - ...   # as above

siftwise-rollup:
  extends: .siftwise-rollup
```

Unlike the Action's, the template's select job runs once per pipeline, before the matrix: its
selection is recorded once for every leg, and its estimate and budget use every variant's
durations (without a budget, the selected tests are the same either way). Results, verdicts and the dashboard's time saved
are still per leg, from each job's `SIFTWISE_VARIANT`.

**Inputs** are the GitHub Action's, as variables: `SIFTWISE_REPO`, `SIFTWISE_BASE_REF`,
`SIFTWISE_SHADOW`, `SIFTWISE_ORDER`, `SIFTWISE_BUDGET`, `SIFTWISE_COMMENT`, `SIFTWISE_VARIANT`, `SIFTWISE_JUNIT_GLOB`,
`SIFTWISE_FAIL_ON`, `SIFTWISE_KNOWN_FLAKY_SOURCE`, the `SIFTWISE_RERUN_*` ones. The rollup's
outputs are `SIFTWISE_VERDICTS_AVAILABLE`, `SIFTWISE_COUNT_<VERDICT>`, `SIFTWISE_REPORT` and
the shadow ones.

**Try it on gitlab.com** with [examples/gitlab](https://github.com/PramodBasavarajMenasi/siftwise/tree/main/examples/gitlab): a small project whose
pipeline runs its own siftwise server and Postgres inside each job, with a random token, so
the only variable it needs is `SIFTWISE_GITLAB_TOKEN`. With no server between pipelines, it
keeps history only within a pipeline: a merge request pipeline first runs the full suite at
the MR's base commit and records it as a main run. A real setup runs one persistent server
and needs neither.

### The GitLab token

The note goes through the [Notes API](https://docs.gitlab.com/api/notes/). Give it the least
that works:

- **Premium or Ultimate, or Self-Managed:** a [project access token](https://docs.gitlab.com/user/project/settings/project_access_tokens/)
  with the **Reporter** role, the **`api`** scope (`read_api` can't write notes) and an expiry
  date. Its bot user writes the note. Planner is the lowest role that can comment, but not when
  merge requests are set to "Only Project Members" ([permissions](https://docs.gitlab.com/user/permissions/)).
- **GitLab.com Free** (no project access tokens): a dedicated user (a bot account, a project
  member with the Reporter role) with a [fine-grained personal access token](https://docs.gitlab.com/auth/tokens/fine_grained_access_tokens/)
  limited to this project: **Work Item** create, read and update (merge request notes are part
  of it), **Merge Request** read, and **User** read (siftwise looks up its own user so it only
  edits its own note). Set an expiry date. A classic token with the `api` scope also works, but
  it can do anything its user can, everywhere.
- **`CI_JOB_TOKEN` can't do it:** its allowlist has only `GET` endpoints for merge requests
  and notes ([job token](https://docs.gitlab.com/ci/jobs/ci_job_token/)), so it can read notes
  but not write them.

The role should stay below Maintainer: Maintainers can edit other users' comments. A token
without access just warns (`merge request comment failed: HTTP 403`), and the pipeline goes on.

### Protected or unprotected variables

- **Protected** variables reach only pipelines on protected branches and tags. A merge request
  from an unprotected branch (most of them) gets no token: siftwise runs the full suite, posts
  no note and records nothing. With `fail-on` set, `siftwise-rollup` then **fails closed**: only
  forks skip the gate, so don't combine protected variables and `fail-on`. GitLab 18.1+ can pass
  protected variables to merge request pipelines, but only when both the source and target
  branches are protected
  ([details](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#control-access-to-protected-variables-and-runners)).
- **Unprotected** (masked and hidden) variables reach every branch pipeline. Anyone who can
  push a branch (the Developer role) can change `.gitlab-ci.yml` on it and read both tokens.
  Masking hides a value in logs, not from the job's code.
- **Recommended:** unprotected, masked and hidden, when everyone with the Developer role may read
  and write siftwise history. The siftwise token reads and writes **every repo on its server**:
  run a separate siftwise server per trust boundary, so that a leaked token exposes only one
  team's repos. Otherwise use protected variables: siftwise then helps only protected branches.

### Forks

By default a fork's merge request pipeline runs **in the fork, without this project's
variables**: the full suite, no note, no upload, and `fail-on` skipped with a warning (as for
fork PRs on GitHub). Keep another required check on them. **Never run untrusted forks'
pipelines in the parent project** (Run pipeline on the merge request's Pipelines tab): that
runs the fork's code with this project's variables, so it could read both tokens. siftwise
warns when it sees one. Like GitHub's `pull_request_target`, only do it for code you've read.

### GitLab security

- **Tokens come from the environment only.** No `--token` option exists, and siftwise redacts
  every value of `SIFTWISE_TOKEN`, `SIFTWISE_API_TOKEN`, `SIFTWISE_GITLAB_TOKEN` and
  `CI_JOB_TOKEN` from its log lines, dotenv files, reports and the note, even when an error
  message echoes one. Never add `set -x` or `CI_DEBUG_TRACE` to these jobs.
- **Untrusted text is inert in the note.** Test IDs, file paths, reasons and variant names come
  from the merge request's code, so siftwise writes them as code spans, which GitLab shows
  literally: no links, images, HTML, `@` mentions, references or placeholders. No line can
  start with `/`, so none can run a quick action. Raw failure messages are never shown.
- **A merge request can't excuse its own failures:** `record` applies the `known_flaky` list
  of the MR's base commit.
- **Plain http warns:** `SIFTWISE_SERVER` with `http://` and a host other than `localhost` or a
  one-word service name (the token travels in a header) gives a warning.
- **Protect `.gitlab-ci.yml`:** a merge request that edits it can change any gate. Protect the
  default branch and, with Premium or Ultimate, require code owner approval for the file
  ([CODEOWNERS](https://docs.gitlab.com/user/project/codeowners/)).

**Limits:**
- **Retried jobs:** a retried job keeps its pipeline ID, so only the pipeline's first upload of
  each leg is stored (`record` warns). Run a new pipeline to record again.
- **No diff base:** merge trains, scheduled, manual (web), API and trigger pipelines run the
  full suite.
- **`after_script` limits:** it runs with a 5-minute limit by default (`RUNNER_AFTER_SCRIPT_TIMEOUT`),
  which caps `rerun-unknown`, and, depending on the executor, without software the `script`
  section installed. Re-runs need the test dependencies inside the project directory (a
  virtualenv there, `node_modules`), or call `siftwise gitlab record` at the end of `script`.
- **Tested mostly with mocks:** the GitLab support is tested against GitLab's documented
  variables and API, with mocks, plus the [example project](https://github.com/PramodBasavarajMenasi/siftwise/tree/main/examples/gitlab)
  on gitlab.com (Free tier). Self-Managed instances and Premium features are untested.

## Coding agents (MCP)

`siftwise mcp` is an MCP server (stdio) that gives a coding agent four tools. It keeps no
state: each call computes the change in the agent's checkout, with the same code as
`siftwise select`, and asks the siftwise server. It never records runs.

| Tool | The agent calls it | Returns |
|---|---|---|
| `select_tests` | before running tests after a change | `mode`, the command to run (riskiest tests first), the selected tests with a reason and risk rank each |
| `triage_failure` | when tests fail, before trying to fix them | a verdict per failure (from JUnit paths or test IDs), with reasons and evidence |
| `explain` | when a selection or verdict surprises it | one test's recent results, flaky evidence, broken-on-main status, and why it would (not) be selected |
| `untested_changes` | before finishing a change | the changed source files with no linked test, each with the nearest test file to extend; how many tests are linked to each other changed file; files it doesn't check, with the reason |

- **Uncommitted work counts.** The diff runs from the merge base of the base branch and HEAD
  to the working tree, untracked files included. When the tree is dirty, triage sends no
  commit, so "passed on this commit before" can't apply.
- **Fails open.** If the server is down, errors or no token is set, `select_tests` says to run
  the full suite and `triage_failure` says verdicts are unavailable.
- **Compact output.** Each result stays under 8,000 characters. The API token never appears
  in a result.
- **"No linked test" is not "no coverage".** `untested_changes` uses the links selection runs
  tests by: a file's own tests by path, the import graphs (Python, Go, Jest, Java), `[[depends]]`
  rules and fixture references, from the repo's test history (`POST /links`, the same code as
  `/select`). A source file with no linked test is one `select_tests` would run the full suite
  for. A linked test may still not exercise your new lines: siftwise doesn't measure line
  coverage. Docs, build and config files, test data (`fixtures`), generated files and
  languages selection doesn't support (Groovy, Scala, Rust, ...) come back as `not_checked`
  with the reason. The nearest test file is looked up in the checkout: a test named after the
  file in its own folder (`test_x.py` / `x_test.py`, `x_test.go`, `x.test.ts` / `x.spec.ts`,
  `XTest.java` / `XTests.java` in the same package under `src/test/java`, `XTest.kt` under
  `src/test/kotlin`), else any test file there, else a test named after it elsewhere (the
  nearest path), else none.

  ```json
  {"summary": "1 changed source file(s) with no linked test, 1 with linked tests, 0 test file(s), 1 not checked",
   "no_linked_test": [{"file": "shop/db.py", "nearest_test": "shop/test_cart.py"}],
   "linked": [{"file": "shop/cart.py", "linked_tests": 3}],
   "not_checked": [{"file": "README.md", "reason_code": "ignorable",
                    "reason": "not code (docs, licenses, lint-only configs): selection ignores it"}],
   "next_step": "Add or extend tests for the files with no linked test (nearest_test is the file to extend; none means start a new test file), then call select_tests."}
  ```

  Input: `{}` (or `{"base": "origin/main", "include_uncommitted": false}`): the same
  arguments as `select_tests` without `order`, `budget` and `max_tests` (`base`,
  `include_uncommitted`, `repo_path`). A read token is enough. An older server
  (no `POST /links`) gets "this siftwise server is too old for untested_changes".

**Install** the CLI with the `mcp` extra ([Install](#install)):

```sh
uv tool install --upgrade 'siftwise[mcp]'  # siftwise lands in ~/.local/bin (Windows: %USERPROFILE%\.local\bin)
uv tool update-shell             # once, if that directory isn't on your PATH; then restart the agent
uv tool dir --bin                # prints the directory, for a full path in the configs below
```

The server reads `SIFTWISE_SERVER` and `SIFTWISE_API_TOKEN`, and optionally `SIFTWISE_REPO`
(default: `owner/name` from the `origin` remote), `SIFTWISE_BASE_REF` (default: the branch
`origin/HEAD` points to, else `main`) and `SIFTWISE_REPO_PATH`. Give agents a **read token**
for their repo (`siftwise token create --repo acme/shop --scope read`, [Tokens](#tokens)):
the four tools only read, and a leaked read token can't change history. Keep the token out of
files you commit: use your user-level config, or environment-variable expansion where the
client has it.

**Which repository:** the first that applies of the tool's `repo_path` argument (an absolute
path the agent can pass), `SIFTWISE_REPO_PATH`, `CLAUDE_PROJECT_DIR` (set by Claude Code), the
client's workspace folders if it supports MCP roots, and the server's working directory.
A folder the client sets (`CLAUDE_PROJECT_DIR`, a root) that isn't a repository but holds
exactly one directly inside means that one, and the result says so. Outside a git repository,
every tool says so and how to fix it, listing the repositories one level down.

Tested on Windows with Claude Code, GitHub Copilot in VS Code, Cursor, Codex CLI and Gemini
CLI. Windsurf and Cline configs follow their docs but are untested. Setup for each, with
snippets: [MCP clients](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/mcp-clients.md).

| Client | Config | How it finds the repository |
|---|---|---|
| Claude Code (tested) | `claude mcp add`, or `.mcp.json` | `CLAUDE_PROJECT_DIR`, which Claude Code sets |
| GitHub Copilot in VS Code (tested) | `.vscode/mcp.json` | MCP roots, else the workspace folder it starts in |
| Cursor (tested) | `.cursor/mcp.json` or `~/.cursor/mcp.json` | MCP roots: no path to configure |
| Codex CLI (tested) | `~/.codex/config.toml` | the working directory: set `cwd` |
| Gemini CLI (tested) | `.gemini/settings.json` | the working directory: set `cwd` |
| Windsurf (untested) | `mcp_config.json` | `SIFTWISE_REPO_PATH`, or the `repo_path` argument |
| Cline (untested) | `cline_mcp_settings.json` | `SIFTWISE_REPO_PATH`, or the `repo_path` argument |

**Claude Code:**

```sh
claude mcp add siftwise --env SIFTWISE_SERVER=https://siftwise.example.com \
    --env SIFTWISE_API_TOKEN=your-token -- siftwise mcp
```

or a project `.mcp.json`, which expands `${VAR}` from your environment:

```json
{
  "mcpServers": {
    "siftwise": {
      "command": "siftwise",
      "args": ["mcp"],
      "env": {
        "SIFTWISE_SERVER": "https://siftwise.example.com",
        "SIFTWISE_API_TOKEN": "${SIFTWISE_API_TOKEN}"
      }
    }
  }
}
```

**Codex CLI** (`~/.codex/config.toml`):

```toml
[mcp_servers.siftwise]
command = "siftwise"
args = ["mcp"]
cwd = '/path/to/your/repo'   # the repository: Codex starts the server there
env = { SIFTWISE_SERVER = "https://siftwise.example.com", SIFTWISE_API_TOKEN = "your-token" }
```

If Codex says the model isn't supported with a ChatGPT account, pick another model with
`/model`.

**Cursor** (`~/.cursor/mcp.json` for every project, or `.cursor/mcp.json` in one): the same
JSON as `.mcp.json` above, with the token value written in. No repository path: Cursor sends
its workspace folders as MCP roots.

**Gemini CLI** (`.gemini/settings.json`): the same JSON with `"cwd": "/path/to/your/repo"`
added. Put the token in the server's `env` block (as above): Gemini CLI strips inherited
variables whose names contain `TOKEN`, so one set only in your shell never reaches siftwise.

**GitHub Copilot in VS Code** (`.vscode/mcp.json`): servers go under `"servers"` with
`"type": "stdio"`; see [MCP clients](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/mcp-clients.md#github-copilot-in-vs-code)
for a config that prompts for the token.

**If the agent can't find `siftwise`** (it doesn't see your shell's PATH, common on Windows),
give the full path from `uv tool dir --bin` as the command. In JSON, double the backslashes
(`"C:\\Users\\you\\.local\\bin\\siftwise.exe"`); in TOML, use a single-quoted string.

Then tell the agent when to use it, e.g. in `AGENTS.md` or `CLAUDE.md`:

```markdown
Before running tests, call the siftwise `select_tests` tool and run the command it returns.
When tests fail, call `triage_failure` before fixing anything: fix `new_regression` failures,
re-run `flaky` ones, and leave `pre_existing` ones (already failing on main).
```

## Configuration

`.siftwise.toml` at the root of the repo being tested, read by the CLI, the Action and the
MCP server:

```toml
always_run = ["tests/smoke/**", "tests.test_health::*"]  # test file paths or test IDs
generated = ["build/reports/**"]          # more files your test runs write (see below)
known_flaky = ["tests/test_net.py",       # triage: unlinked failures are flaky
               { test = "tests/test_db.py::test_pool", until = "2026-12-31" }]  # expires
fixtures = ["tests/fixtures/**"]          # test data: its build files don't force the full suite

[python]
reexports = "module"                      # or "resolve" (experimental): see below

[[depends]]                               # dependencies no import graph can see
tests = "test/cli/**"                     # test file paths, or <Go package dir>/<TestName>
on = ["**/*.go", "!**/*_test.go"]         # ! excludes
```

- **Globs:** `**` spans directories, while `*` and `?` stay within one path segment
  (`tests/*` matches `tests/test_a.py`, not `tests/unit/test_b.py`). Go test IDs contain their
  package's import path, so match them with `**::TestName` or `<import path>::*`.
- **Generated files** never count as changed code, even untracked or committed by mistake:
  `junit*.xml`, `coverage.xml`, `.coverage`, `.coverage.*`, `htmlcov/`, `*.log`,
  `.pytest_cache/` and `__pycache__/`, plus editor and coding-agent settings: `.vscode/`,
  `.cursor/`, `.idea/`, `.mcp.json`, `.codex/` and `.gemini/`, all at any depth. `generated`
  adds to that list.
- **`known_flaky`** is for triage only (selection still runs listed tests); CI applies a pull
  request's base list ([Flaky tests](#flaky-tests)). An entry is a glob, or a table with
  `test` (the glob) and `until` (`YYYY-MM-DD`, or a TOML date): it applies through that date,
  judged by the UTC date the CI run started. A bad date, an unknown field or a wrong type is
  an error, like any invalid key.
- **`fixtures`** are test data: sample projects and files your tests read. A sample
  project's `pom.xml`, `build.gradle.kts`, `tsconfig.json` or `go.mod` is not your build, so a
  change under a `fixtures` glob (same globs as `on`, `!` excludes) doesn't force the full
  suite. It runs the test files that reference the fixture, plus any `[[depends]]` rule on it:
  - **The fixture** is the first directory (or file) below the glob's fixed part:
    `tests/fixtures/java_gradle` for `tests/fixtures/java_gradle/build.gradle.kts` and
    `fixtures = ["tests/fixtures/**"]`.
  - **A test file references it** when its text has the fixture's name as a whole word
    (`"java_gradle"`, `FIXTURES / "java_gradle"`, `"tests/fixtures/java_gradle"`;
    `java_gradle2` doesn't count). The CLI reads Python, Jest, Go and Java test files, plus
    Python helpers (`conftest.py` and other modules in a `tests/` directory): a test that
    imports a helper naming the fixture references it too.
  - **Safety rule:** if nothing references a changed fixture and no `[[depends]]` rule covers
    it, the full suite runs, naming the file. A name built at run time (`f"java_{kind}"`) or a
    glob over the whole fixtures directory can't be seen: declare those with `[[depends]]`.
  - **Real modules keep today's behaviour:** a file under `fixtures` that your own build
    includes (a module of the root Maven or Gradle build, a `go.work` `use` directory, a
    package of the root JS workspace, a `.go` file of a Go module that isn't the fixture's own)
    is handled as before. So is everything when the server is older than 0.4 (it drops the
    field and runs the full suite).
- **`[python] reexports`** (experimental, default `"module"`): how an import of a package
  links. `"module"` links everything its `__init__.py` imports, so `import cirq` reaches all of
  Cirq. `"resolve"` links only the modules that define the names a file uses (`cirq.X`,
  `from cirq import X`, `cirq.sim.X`, aliases, chained re-exports, lazy loaders that name a
  module). It falls back to `"module"`'s edge whenever it can't be sure: a star import, a
  module-level `__getattr__`, a computed `__all__`, a name it can't find, a package object
  used whole (`getattr(cirq, name)`, passed as a value), a string naming the package. A
  change to an `__init__.py`, or to a module that registers something at import time (a call
  like `register(X)` at module level, a registering decorator, a write into another module's
  dict or list), keeps today's links, and a registry's users still reach what was registered.
  It never selects a test `"module"` wouldn't. Measured on the mutation eval's changes, it
  kept every mutant caught but narrowed little: Cirq's wide selections from 99.5% to 98.6% of
  the tests at best, rdflib's not at all (its plugin registry is the hub), at about 5 s more
  graph time on Cirq ([results](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#re-export-resolution-100)).

| Variable | Used by | Default |
|---|---|---|
| `SIFTWISE_API_TOKEN` | server: the admin token (every repo, write); without it and without [per-repo tokens](#tokens), every endpoint but `/healthz` returns 503. Clients: the token they send (admin or per-repo) | none |
| `SIFTWISE_SERVER` | clients: the CLI's `--server`, MCP, the Action's steps | `http://localhost:8000` |
| `SIFTWISE_REPO_PATH` | MCP: the repository, when the client starts the server elsewhere ([which repository](#coding-agents-mcp)) | none |
| `SIFTWISE_DATABASE_URL` | server | `postgresql+psycopg://siftwise:siftwise@localhost:5432/siftwise` |
| `SIFTWISE_STATS_WINDOW_DAYS` | server: per-test stats window (0 = all history) | `90` |
| `SIFTWISE_MAX_UPLOAD_BYTES` | server: request body limit | 50 MB |
| `GITHUB_TOKEN` | `scripts/backfill.py` | none |

**Supported languages:**

| Language | Selection | Commands |
|---|---|---|
| **Python** (pytest) | `foo.py` → `test_foo.py`; test files importing a changed module (static graph incl. parent packages, conftests, plugin strings); changed test files | `pytest` node IDs, whole test files, `pytest --doctest-modules` for doctests |
| **Go** | changed package and every package whose tests import it (`go list -deps -test`, in every module of the checkout: `go.work`, nested `go.mod`) | `go test ./pkg` (whole) or `-run '^(TestA\|TestB)$'`; `go test -C <module> ./pkg` for a module below the root |
| **JS/TS** (Jest) | `foo.ts` → `foo.test.*`, `foo.spec.*`, `__tests__/foo.*`; test files importing a changed file (static graph, no Node needed: relative paths, tsconfig/jsconfig `paths`, workspace packages, a JSON Jest `moduleNameMapper`) (needs each test's file: jest-junit's `addFileAttribute` or `usePathForSuiteName`, or `record` finds it, see below) | `jest <files>` |
| **Java and Kotlin** (Maven/Gradle) | `a/b/Foo.java` or `Foo.kt` → `FooTest`, `FooTests`, `TestFoo`, `FooIT` in its module (else any module); test classes that use a changed class or Kotlin top-level function (static graph, no JVM or compiler, both ways in mixed projects: imports, static, on-demand, member and alias imports, same-package names, fully-qualified names), across modules; a module's tests for its `src/test/resources` | per module: `./mvnw -B -pl <module> -am test -Dtest=A,B` (`verify -Dit.test=...` for `*IT`), `./gradlew :<module>:test --tests A` |

The JS/TS graph is safe where it can't see: a test that reaches a `require()` or `import()`
of a computed path runs for every JS change (but never counts as covering one), a changed
file no static import reaches still falls back to the full suite, and tsconfig, jsconfig,
Jest, Babel and SWC configs, root manifests and lockfiles force it as before. A
`jest.config.js`/`.ts` can't be read without Node: the selection's reasons say so, and
resolution uses tsconfig and relative paths. `--no-js-imports` turns the graph off.

A computed path with a static directory is bounded instead, like a bundler's context module:
``import(`./locales/${lang}.json`)``, `require('./plugins/' + name)`, `import.meta.glob(
'./pages/*.tsx')` (Vite) and `require.context('./icons', true, /\.svg$/)` (webpack) become
imports of every checkout file below that directory (at any depth) that matches the static
end, the glob or the regex, so their tests run only when one of those files changes. The
directory may be relative or a tsconfig `paths`/`baseUrl` alias. It stays a computed path
(today's run-for-everything) when there's no static directory, the directory is just `./` or
`../`, a bare package, outside the checkout or missing, a Jest `moduleNameMapper` matches it,
a glob is root-relative or uses braces or extglobs, nothing matches, or more than 500 files
match. Like bundlers, this assumes the computed part doesn't climb out with `..`. On
jestjs/jest, 2 of its 40 files with computed imports became bounded: almost all of them
`require` a variable.

For Java and Kotlin, siftwise reads `pom.xml` modules or `settings.gradle[.kts]` includes
(no Maven, Gradle or JVM runs) and each module's `src/{main,test}/java` and
`src/{main,test}/kotlin` (Kotlin files in either; Java files only under `java/`, as javac
compiles them). Kotlin files are read for their package, imports (classes, top-level functions
and properties, `import a.b.C as D`, `import a.b.*`), the types they declare (several per file,
under any name) and their top-level functions and properties, which Java sees as the
`FileNameKt` class (or `@file:JvmName`). A file declaring a top-level `operator fun` links to
every file of its package and every file importing it (`a + b` names no function). Kotlin test
classes come from the sources, so a file `ReceiptTests.kt` holding `class ReceiptTest` runs as
`--tests a.b.ReceiptTest` / `-Dtest=a.b.ReceiptTest`, and `rerun-unknown` re-runs a backtick
test (``fun `adds two`()``, reported as `adds two()` by Gradle) by its name. A change to a
module's own build file (its `pom.xml` or `build.gradle[.kts]`) runs the test classes of that
module and of every module that depends on it, transitively (Maven: a POM naming its
artifactId outside `<dependencyManagement>`, its parent included; Gradle: `project(':x')`,
the root build file's counting for every project). It runs the full suite instead when the
root build file or another build file changes (`settings.gradle*`, `gradle.properties`,
`gradle/`, wrappers, `.mvn/`, `lombok.config`), when the module's build file is one others
inherit from or configure through (a parent or aggregator POM, `packaging pom`,
`<dependencyManagement>`/`<pluginManagement>`, a Gradle build file with `subprojects`,
`allprojects`, `configure(...)` or the like), when the build's dependencies can't be read
(an artifactId built from a `${property}`, typesafe `projects.x` accessors, a non-literal
`project(...)`), when the scope holds a module whose tests the class lists may miss (Groovy
or Scala tests, custom source directories), when main resources change (any code may load them
at runtime), when Groovy or Scala sources change, when a Kotlin script that isn't a build file
changes (`*.main.kts`), when a changed Java or Kotlin file is in a module it doesn't analyse
(custom source directories or a Kotlin compilation's extra `srcDir`, annotation processors that
generate code (kapt, KSP); Lombok and checkers like ErrorProne don't count; Kotlin
Multiplatform: its plugin or `src/commonMain`-style source sets), when a changed Kotlin file
can't be parsed (an unclosed string, comment or brace: tests reaching an unparsable file run for
any change, never counting as covering it) or a Kotlin main file is deleted (its top-level
functions' users can't be found), or when it can't read the build (`include` of non-literals,
`projectDir`, Android, an included build that may do more than supply plugins). Convention
plugins in `buildSrc` or a plugin-only included build (`includeBuild("build-logic")` inside
`pluginManagement { }`, or one whose projects all develop plugins: `kotlin-dsl`,
`java-gradle-plugin`) are read like the root build file, and a change to any file in them runs
the full suite. An included build with a configuration block (dependency substitution), a
non-literal path, one of the build's own projects, or a project that applies plugins without
developing any still makes the build unreadable. Reflection can't
be seen statically (Spring component scanning, `ServiceLoader`, `Class.forName` of a computed
name): declare those dependencies with `[[depends]]` rules. `--no-java-graph` turns the graph
off.
Selected classes run in one command: Maven `mvn -B -pl a,b -am test -Dtest=...` (one
`-Dtest` list for every module of the invocation, so a module whose selected class has a
fully qualified name another module also has runs on its own: the copy would run too),
Gradle `gradle :a:test --tests A :b:test --tests B` (each `--tests` filters the task before
it). Maven then runs the modules in reactor order, not risk order.
On dropwizard's history (42 Maven modules) it caught 74 of 74 failures, and its selective
runs (22 of its 148 PR runs, 5 more since module POMs are scoped) skipped a median 90.6% of
the estimated test time, but most of its PRs bump the BOM and still run everything. On
fixture-monkey (a Gradle build) it caught 3 of 3, a small history
([eval results](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#java-dropwizarddropwizard-maven)).

Jest selection needs each test's file. jest-junit writes it only with `addFileAttribute:
"true"` (or `usePathForSuiteName`), so without it `record` finds it in
the checkout: jest-junit writes one `<testsuite>` per test file, and the one Jest test file
(under a package.json with Jest or a `jest.config.*`) whose string literals make up all of the suite's test names (titles joined by spaces,
`test.each` placeholders included) is the file, which `record` adds to the report it
uploads. Two files that could both be it, or none (titles built from variables or template
literals), leave the suite without a file, with a warning: its tests run with the full
suite, as before. A title made only of placeholders (`test.each(...)('%s')`) matches no name,
so such tests aren't found either. The search reads only files matching Jest's default
`testMatch` (a custom `testMatch`/`testRegex` isn't read) in a Jest project, skips
`node_modules` and build folders, reads them once per command, and stops after 20 seconds:
the suites not found by then get no file, with one warning. jestjs/jest (1,362 test files)
took about 3 s with a cold cache on Linux and 45 s on a cold Windows checkout. Setting
`addFileAttribute: "true"` avoids the search.

For Go, siftwise finds every module of the checkout: the root's `go.mod`, `go.mod` files
below it (not in `vendor/`, `testdata/` or directories starting with `.` or `_`) and
`go.work`'s `use` directories. `go list` runs in each (it never crosses into a nested module,
not even in a workspace), and the graphs are merged: a package of one module that another
imports through a local `replace` or the workspace links their tests. A package of a module
below the root runs as `go test -C <module dir> ./pkg` (from the root, Go can't build it).
`go list` runs with `-mod=mod` turned into `-mod=readonly`, so selecting tests never edits
`go.mod` or `go.sum`; `-mod=vendor` is kept. A `GOFLAGS` without a `-mod` setting gets
`-mod=readonly` too, unless the module is vendored (`vendor/modules.txt`). In workspace
mode, this checks for `vendor/modules.txt` next to the active `go.work` instead.

A Jest test file new in the change (`*.test.*`, `*.spec.*` or under `__tests__/`) runs first,
by its path, once siftwise can tell the path Jest expects from a known Jest test in the same
directory, a parent or a matching project-relative directory. Otherwise, and for a new file
outside those patterns, the full suite runs as before. Shadow mode can't credit the tests in
a new Jest file (it doesn't know their IDs yet): a failure there counts as a `new_test` miss.

## Results on real repos

Replays of real CI history with no peeking at the future, with the current code except where
noted. How they measure, and what they don't prove: [eval methodology](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-methodology.md);
full numbers: [eval results](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md).

| Repo | Failures caught | Test time skipped |
|---|---|---|
| [ipfs/kubo](https://github.com/ipfs/kubo) (Go, ~4,100 tests), measured with the week-2 code | 19 of 19 in failing PRs | 30.7% over 20 main commits replayed as PRs; 0% on recent PRs (all dependency/CI bumps) |
| [RDFLib/rdflib](https://github.com/RDFLib/rdflib) (Python, ~18,000 tests) | 2,049 of 2,050 in 39 failing PRs; 140 of 141 in selective runs. The miss is a flaky remote-service test | 10.4% on the 10 most recent PRs; 0.6% over 19 main commits |
| [quantumlib/Cirq](https://github.com/quantumlib/Cirq) (Python monorepo, 9 packages, ~30,000-42,000 tests) | not measurable: JUnit only from main, which never failed | 37.9% over 132 merged PRs; 79.8% for `cirq-google`-only PRs, 20.2% for `cirq-core` |
| [agent-substrate/substrate](https://github.com/agent-substrate/substrate) (Go, ~9,000 tests, 8 days of history) | 2,043 of 2,044 in 72 failing PRs; 38 of 39 in selective runs, with declared rules for its e2e and functional suites (26 of 38 without them, week-3 code) | 5.1% on PR runs and 13.9% over 40 main commits, with both rules (19.5% / 31.7% without rules, week-3 code) |

- **Savings follow package boundaries.** In the Cirq monorepo, a change to one integration
  package skips most of the suite; a change to the core package everything imports skips
  little. rdflib's `__init__.py` and plugin registry connect nearly every module to nearly
  every test, so safe file-level selection still runs ~99% of its suite (its 10.4% comes from
  lint-only PRs). Bigger savings need codebases with independent parts, or per-test coverage.
  Plugins a registry names by strings stay linked to every test that reaches the registry:
  formats are chosen at run time (from the content type, the file suffix, or a default), so
  which tests use a plugin can't be seen statically ([#101](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#string-named-plugins-101-not-narrowed)).
- **Mutation recall:** bugs planted on the lines real PRs changed were caught by every selection whose full suite catches them: rdflib 26 of 26, Cirq 63 of 63 (13 of 13 in its 5 narrow selections), mobx (Jest, one seeded history run) 40 of 40 (6 of 6 in 3 narrow ones), ktlint (Kotlin, one seeded run) 28 of 28 (13 of 13 in 5 narrow ones), moshi (Kotlin and Java, a partial run) 15 of 15 (3 of 3 in 1); [details](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#mutation-based-recall).
- **The misses:** substrate's are end-to-end suites that drive a deployed system (no import
  edge reaches them; a declared dependency catches them at the cost of most of the savings)
  and flaky tests. rdflib's one miss, `test_service_with_bound_solutions`, calls a remote
  SPARQL service and had failed in unrelated runs before: it's flaky, which is what
  [`rerun-unknown`](#flaky-tests) is for.

**Triage** (a verdict per failure, scored against what happened next;
[details](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#triage-eval)):

- **The worst error, a regression called flaky:** 0 on rdflib. On substrate, 5 of 406
  labelled regressions, all on tests with earlier same-commit flakes; 4 are likely label noise
  from merge diffs.
- **The prediction tests held up:** `new_regression` 319 of 319 labelled substrate failures
  (and 10 of 11 rdflib fix episodes with a known diff), and medium-confidence `pre_existing`
  759 of 759, each called after a single failing main run.
- **Flaky precision is mostly by construction:** almost every `flaky` verdict is a pass of the
  same commit seen before the failure, which is also the flaky label's evidence.

**Performance** (rdflib history; results identical before and after;
[details](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#performance)): triage of a 22-variant CI run 1,032 → 220 ms
(180 → 12 queries, no longer growing with variants); the selection inside `/select` 605 → 237
ms; ingesting a 9,891-result upload about 2.2 → 1.25 s.

### How it compares

From each project's public docs as of October 2026; corrections welcome.

| | Open source | Self-hosted | Languages | How it selects | Agent/MCP support |
|---|---|---|---|---|---|
| **siftwise** | Yes (Apache-2.0) | Yes | Python, Go, JS/TS (Jest), Java and Kotlin (Maven, Gradle) | file mapping, static import graphs, failure history | MCP server (select, triage, explain, untested changes) |
| [CloudBees Smart Tests](https://docs.cloudbees.com/docs/cloudbees-smart-tests/latest/features/predictive-test-selection) | No | Not stated | Many (runner integrations incl. Python, Go, Java, JS) | LLM analysis of changes + test history | Not documented |
| [Datadog Test Impact Analysis](https://docs.datadoghq.com/tests/test_impact_analysis/) | No | No (Datadog SaaS) | JS/TS, Java, Python, Go, Swift and more | per-test code coverage | Not documented |
| [Develocity Predictive Test Selection](https://docs.develocity.ai/current/using-develocity/predictive-test-selection/) | No | Yes (Develocity server) | Gradle and Maven builds | predictive model from past builds | Not documented |
| [pytest-testmon](https://pypi.org/project/pytest-testmon/) | Yes (MIT) | Local plugin, no server | Python (pytest) | per-test code coverage | No |

Coverage-based tools see dynamic dependencies that static graphs miss, but they need
instrumented runs. siftwise uses no instrumentation; when its graphs can't see a dependency,
the fallbacks and `.siftwise.toml` cover it.

## Security and limits

Found a vulnerability? Report it privately, as [SECURITY.md](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/SECURITY.md) describes, not in a
public issue.

- **Per-repo tokens, read or write.** Give each repo's CI a `write` token for that repo and
  agents a `read` one ([Tokens](#tokens)): a token can't touch another repo, and a read token
  can't change history. The admin `SIFTWISE_API_TOKEN` still reads and writes **every repo**:
  keep it for operators, or unset it once each client has its own token. Revoke a token with
  `siftwise token revoke`; the admin token rotates by changing it on the server and in each
  secret. Tokens aren't per user, and a `*` token reaches every repo, as the admin token does.
  Every repo's tokens are managed by whoever runs the server.
- **The dashboard is off unless `SIFTWISE_DASHBOARD=1`.** When on, it's read-only and signs in
  with the same tokens; serve it over HTTPS, and set `--forwarded-allow-ips` behind a proxy
  ([Dashboard](#dashboard)).
- **Keep the token out of fork PRs.** Use `pull_request`, never `pull_request_target`: a
  fork's code must never run with the token. On GitLab, never run untrusted forks' merge
  request pipelines in the parent project ([Forks](#forks)).
- **Protect your workflows.** The base-branch `known_flaky` rule assumes the workflow itself
  is protected. A PR that edits `.github/workflows/` (or `.gitlab-ci.yml`) can change any gate,
  so protect workflows with CODEOWNERS or a ruleset (on GitLab: protected branches, and code
  owner approval with Premium or Ultimate). GitLab's token choices:
  [protected or unprotected variables](#protected-or-unprotected-variables).
- **What the server stores:** test IDs, outcomes, durations, failure messages (truncated to 4
  KB), changed file paths, branch names and commit SHAs. Failure messages can contain whatever
  your tests print, so treat the database as you treat CI logs. Public PR comments show test
  IDs, verdicts and siftwise's own reasons, never raw failure messages.
- **Stats cover the window only.** Per-test stats use the last `SIFTWISE_STATS_WINDOW_DAYS`
  (90) days before the repo's newest run; older raw results stay, but no longer feed stats.
- **Limits to know:** see [Known limits](#known-limits).

## Known limits

- **Recall comes only from shadow runs.** A selective run doesn't run what it skipped, so
  siftwise can't know what it missed there; [shadow runs](#shadow-mode) run the full suite to
  measure it. The CI numbers never claim recall from selective runs.
- **"Linked" is not line coverage.** Selection, triage links and `untested_changes` use file
  mapping, static import graphs, `[[depends]]` rules and fixture references. A dependency
  none of them sees (a binary an e2e suite drives, a file read at run time) needs a
  `[[depends]]` rule, or the test isn't selected for it.
- **Hub modules keep selections wide.** A package `__init__.py` that imports everything links
  every module to every test that imports the package. Experimental re-export resolution
  (`[python] reexports = "resolve"`, off by default) narrowed that little: Cirq's wide
  selections from 99.5% to 98.6% of the tests at best, rdflib's not at all
  ([#100](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#re-export-resolution-100)).
- **String-named plugins stay wide.** Plugins a registry names by strings (rdflib's
  `plugin.py`) stay linked to every test that reaches the registry, because formats are
  chosen at run time ([#101](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/docs/eval-results.md#string-named-plugins-101-not-narrowed)).
- **JVM builds siftwise can't read run the full suite:** Groovy and Scala sources, Kotlin
  Multiplatform, modules with kapt or KSP (they generate code), Android builds, and other
  builds it can't read (non-literal `include`s, custom source directories).
- **GitLab's select job runs once per pipeline,** before the matrix: no per-leg selection,
  estimate or budget there (results, verdicts and time saved are still per leg). See
  [GitLab CI](#gitlab-ci).
- **No diff base, no selection:** merge-queue (`merge_group`), scheduled and manual runs
  always run the full suite.
- **Where it's tested:** the Action on GitHub-hosted `ubuntu-latest`, `macos-latest` and
  `windows-latest` runners (not self-hosted ones); the GitLab template with mocks and one
  example project on gitlab.com (Free); the arm64 server image under QEMU emulation, not on
  arm64 hardware; MCP with the clients marked tested in [Coding agents](#coding-agents-mcp).

## Contributing

Issues and pull requests are welcome: see [CONTRIBUTING.md](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CONTRIBUTING.md) for the dev
setup, the checks and the PR checklist, and [ARCHITECTURE.md](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/ARCHITECTURE.md) for
how the pieces fit. Everyone taking part follows the [Code of Conduct](https://github.com/PramodBasavarajMenasi/siftwise/blob/main/CODE_OF_CONDUCT.md).

## License

Apache-2.0
