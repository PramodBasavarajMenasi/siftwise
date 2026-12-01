# Architecture

How siftwise is put together: the components, what happens on one CI run, the data model,
and the design rules everything else follows. For setup, see the [README](README.md); for
how the evals measure, [eval methodology](docs/eval-methodology.md).

## Components

| Component | Runs | Does | Install |
|---|---|---|---|
| **CLI** (`siftwise`) | on a laptop or a CI runner, in the checkout; `siftwise token` on the server host | `select`, `record`, `triage`, `report`, `rollup` (`siftwise token` manages API tokens in the database): computes the git diff and the Go/Python import graphs, then calls the API | `pip install siftwise` (typer, httpx, defusedxml) |
| **GitHub Action** (`actions/select`, `record`, `rollup`) | in GitHub Actions jobs | composite actions around `siftwise gha ...` (`cli/gha.py`): run metadata, the sticky PR comment, job summaries, re-runs, `fail-on` | installs the light CLI from the action's checkout |
| **GitLab CI template** (`gitlab/siftwise.gitlab-ci.yml`) | in GitLab CI jobs | hidden jobs around `siftwise gitlab ...` (`cli/gitlab.py`): the same steps, with dotenv outputs, `.siftwise-ci/` reports and the sticky merge request note | `pip install siftwise==<the template's release>` |
| **MCP server** (`siftwise mcp`) | started by a coding agent, over stdio | `select_tests`, `triage_failure`, `explain`, `untested_changes`: the same change computation as the CLI, including uncommitted work | `siftwise[mcp]` |
| **API server** (FastAPI) | one or more stateless workers | ingest, rollups, selection, triage, shadow comparison, recall | `siftwise[server]`, or the Docker image |
| **Dashboard** (`/ui`, `api/dashboard/`) | in the API server, only with `SIFTWISE_DASHBOARD=1` | read-only HTML pages: recall by week, misses by cause, recent runs and each run's verdicts, flaky tests; a token login with a server-side session | part of `siftwise[server]` (Jinja2) |
| **Postgres** | one database | every raw result and every derived table; the only state | Postgres 16 in the compose file |

The split is deliberate: **graphs are computed by the client, in the checkout, never by the
server**, so the server needs no access to source code and the light CLI needs no database
libraries.

## One CI run, end to end

```mermaid
sequenceDiagram
    autonumber
    participant CI as CI job (or agent)
    participant CLI as siftwise CLI / Action
    participant API as siftwise server
    participant DB as Postgres
    CI->>CLI: select (base...head)
    CLI->>CLI: git diff + Go/Python import graphs + .siftwise.toml
    CLI->>API: POST /select (changed files, links, ci, shadow?)
    API->>DB: history: known tests, recent failures, co-change
    API-->>CLI: mode, tests with reasons, command
    Note over API,DB: from CI: the selection is recorded (ci_selections) - a shadow run runs the full suite
    CI->>CI: run the command (or the full suite)
    CI->>CLI: record JUnit
    CLI->>API: POST /runs?defer_rollup=true (one per matrix leg)
    API->>DB: run, changed files, links, results (append-only)
    CI->>CLI: rollup, after every leg
    CLI->>API: POST /repos/{repo}/rollup
    API->>DB: recompute test_stats over the window
    CLI->>API: POST /repos/{repo}/triage
    API->>DB: history before the run's cut-off
    API-->>CLI: a verdict per failing test → PR comment, fail-on
    CLI->>API: POST /repos/{repo}/outcome (fail-on verdicts)
    API->>DB: each leg's verdicts vs its selection (rank, ran or not) - shadow: caught / missed
```

1. **Select** (`POST /select`). The client sends the changed files, what they link to (Go
   `affected_packages`, Python `affected_files`, `[[depends]]` rules, generated globs) and
   `.siftwise.toml`'s `always_run`. The server loads history from `test_stats` and the failed
   results, and returns `mode` (`selective` or `full`), every selected test with its reasons,
   counts, an estimated time and a ready-to-run command. From CI (`ci`: the Action and the
   GitLab template send the run ID, attempt, variant, commit, branch, PR and event) and with a
   write token, it records the selection under that run (`ci_selections`): its mode, the
   full-suite reason as a code and the files behind it, the selected test keys in risk order,
   the estimates, the budget, the five highest-risk tests. A read token still gets its
   selection (`recorded: false`). With `shadow`, the row is a shadow run's (the full suite
   runs; the row is what siftwise would have run). Laptop and MCP calls are never recorded.
2. **Run.** The CI job runs the command, or its own full-suite command when `mode` is `full`.
3. **Record** (`POST /runs`). One upload per matrix leg (`variant`): JUnit files plus the run's
   metadata, changed files and the change's links (`runs.affected`) as the CLI computed them.
   Re-uploads of the same `(repo, ci_run_id, run_attempt, variant, rerun)` are no-ops.
4. **Rollup** (`POST /repos/{repo}/rollup`). Per-test history (`test_stats`: runs, failures,
   flaky score, broken on main, average duration, last seen) is recomputed over the stats
   window, once per CI run after every leg, and per (test, variant) runs and durations
   (`test_variant_stats`) from the same rows.
5. **Triage** (`POST /repos/{repo}/triage`). Every failing test of the CI run attempt, per
   variant, gets a verdict from history before the run. The Action writes them into the PR
   comment and applies `fail-on`.
6. **Outcome** (`POST /repos/{repo}/outcome`, after the attempt's last upload). The attempt
   is triaged once and each leg's outcome stored (`run_outcomes`, `run_failures`): failures by
   verdict, whether the leg's recorded selection runs each (`WouldRun`) and its rank, the best
   rank; plus the client's `fail-on` verdicts (`attempt_outcomes`). Computed once here, not on
   every page view: triage costs 0.2 to 1 s an attempt, and the stored rows make the
   dashboard's numbers cheap sums. For a shadow run, each failure is also caught, missed (with
   a cause), or flaky (counted apart); `GET /repos/{repo}/recall` and `siftwise report`
   aggregate those. `POST /repos/{repo}/shadow` does the same for clients older than 0.4 (they
   send no `fail-on`); a 0.4 client picks `/outcome` when `/healthz` reports a version.

The CI numbers (`GET /repos/{repo}/ci`, the dashboard's overview, `siftwise report`) are
computed by one module, `core/ci_stats.py`, from the stored selections, outcomes and the runs'
measured test time: a fixed number of queries per window, no triage on read. Test time saved
compares each selective leg with its own variant's full-suite legs (the median measured time
over the 30 days before it), not with `/select`'s summed per-test estimate, which the time
budget still uses.
The CI page reads the same module per UTC day or week (`ci_stats_periods`: one read, each
attempt counted in the period of its newest upload) and the slowest tests from `test_stats`.

The outcomes backfill (`core/outcomes_backfill.py`, `POST /repos/{repo}/outcomes/backfill`)
stores outcomes for attempts uploaded without one, through the same `compare_ci_run` with
`source = 'backfill'`. No peeking: `triage.Target.known_at` limits history to runs uploaded by
the attempt's last upload (for attempts CI uploaded itself), on top of triage's own cut-off
by run time. `compare_ci_run` holds an advisory lock per attempt (namespace 3) until it
commits, and the backfill skips an attempt that has an outcome once it holds it, so a live
outcome always wins.

The MCP server and `siftwise triage` use the stateless variants: `POST /triage` with failures
from local JUnit files, and `POST /explain` for one test. `untested_changes` calls
`POST /links`: per changed file, the tests `_select` links to it (`selector.file_links`, the
same code with a sink), no linked test, or why it isn't checked.

## Data model

| Table | Holds | Key points |
|---|---|---|
| `repos` | one row per repository name | |
| `runs` | one upload: a CI run attempt's matrix leg | unique `(repo, ci_run_id, run_attempt, variant, rerun)`; `commit_sha`, `branch`, `is_main`, `started_at`; `changed_files_known`; `affected` (the change's links, NULL if a graph failed or the run was backfilled); `known_flaky` (the globs triage applies to it) and `known_flaky_expired` (entries past their `until` when it started); `tests_run`, `measured_ms` (measured test time, computed at ingest: final attempts, Go subtests left out); `client_version` |
| `changed_files` | `(run_id, path)` | the run's diff |
| `tests` | a test's identity, once per repo | `test_id` = `classname::name`; `file_path` with the time it was reported |
| `test_results` | raw results, append-only | `(run_id, test_key, attempt)`; status, duration, message (4 KB max); partial indexes on failures, by run and by test |
| `test_stats` | per-test rollup, recomputed, never incremented | only tests seen in the stats window |
| `test_variant_stats` | the same rollup per (test, named variant): `runs`, `avg_duration_ms`, `last_seen_at` | only (test, variant) pairs seen in the stats window; none for runs without a variant; sizes a CI leg's `/select` estimate and budget |
| `ci_selections` | what /select returned in CI, per attempt and variant (NULL = every leg); `shadow` for a shadow run's | the scope `WouldRun` reads; `selected_keys` in risk order when `ranked`; `reason_code` + `reason_items`; budget, order, CI context, `top_risk`; 4 bytes per selected test |
| `run_outcomes`, `run_failures` | each triaged leg, and each of its failing tests | verdict counts, `failures_selected`, `first_failure_rank`; per failure the verdict, `would_run` (NULL without a selection), `rank`; shadow runs: caught or missed, miss cause, suggested rule |
| `attempt_outcomes` | one per triaged CI run attempt | `fail_on`: the verdicts the client gates on |
| `api_tokens` | per-repo API tokens (`siftwise token create`) | the token's SHA-256 only (unique); `repo` (a name or `*`, not a foreign key: a token can come before the repo's first upload); `scope` `read` or `write`; `last_used_at` (to 10 minutes), `revoked_at` |

- **Run time** is `COALESCE(started_at, created_at)` everywhere "latest" matters: backfill
  ingests old runs late.
- **A test's outcome in a run** is its final attempt's status; `error` counts as a failure.
- **Variants are compared only with themselves**: a test passing on Linux and failing on
  macOS is a platform difference, not flakiness. The selector ignores variants.

Migrations live in `src/siftwise/migrations` and ship in the wheel; see
[CONTRIBUTING.md](CONTRIBUTING.md#migrations).

## Selection

- **Signals:** path mapping (`foo.py` → `test_foo.py`, Go package directories, JS/TS test
  files, Java test classes by name), Go, Python and JS/TS import graphs and the Java
  dependency graph, `[[depends]]` rules, nested build files (scoped to their
  directory), co-change from past failing runs, tests that failed recently on main, and
  `always_run`.
- **Python re-exports** (`[python] reexports = "resolve"`, experimental, off by default;
  `cli/pyreexports.py`): the graph keeps today's module edges and adds narrow ones, where an
  import of a package links to the modules defining the names used (attribute chains,
  aliases, chained re-exports, string-named lazy loaders). Unsure uses fall back to today's
  edge. Hubs, modules that register at import (module-level calls of non-pure repo functions
  or external ones, registering decorators, writes into another module's objects; not test
  modules' decorators or own data) and what an unknown effect touches are `wide_only`: a
  change there is traced through today's edges. A registry gets narrow edges to what was
  registered. A changed file's linked tests are always cut to those today's edges reach, and
  import depths stay today's, so risk order doesn't change. The server is unchanged: it gets
  the same `affected_files`.
- **Whole files and packages:** a changed or imported test file runs whole, and a changed Go
  package runs without `-run`, so tests added by the change run too.
- **Several Go modules:** the CLI finds every module of the checkout (`go.mod` files, `go.work`
  `use` lines; `cli/gograph.py`), runs `go list` in each module's directory (read-only:
  `-mod=mod` becomes `-mod=readonly`, and a `GOFLAGS` without a `-mod` setting gets
  `-mod=readonly` too, unless the module is vendored; in workspace mode, this checks for
  `vendor/modules.txt` next to the active `go.work` instead) and merges the graphs; packages of
  another module of the checkout (a local `replace`, a workspace module) link across modules.
  `/select` alone gets `go_modules` (directory -> module path): a package then maps to its
  directory through its module, and a nested module's package runs as `go test -C <dir> ./pkg`.
  An older server's 422 on it gets the request again without it.
- **Full-suite fallbacks**, when anything is uncertain: an unknown or empty diff, no history,
  a root build or CI file changed, a changed source file no signal covers, or a selected test
  with no known runner. Docs, lint-only configs and generated files never force it.

### The JS/TS import graph

`cli/jsgraph.py`, built by the CLI in the checkout like the Python graph, with no Node.js.

- **Parser:** a small tokenizer that skips comments, strings, template literals (their
  `${...}` is code), regular expressions (a `/` where an operand is expected) and JSX text (a
  `<` in an expression position in .js/.jsx/.tsx; never in .ts, where it is a type
  assertion). It finds `import ... from`, `import '...'`, `import type`, `export ... from`,
  `require('...')`, `require.resolve`, `import('...')` and `jest.mock`/`requireActual`/...
  with a literal. A `require` or `import()` of anything else makes the file *dynamic*,
  unless its target is bounded (below).
- **Bounded non-literal imports** (`ContextImport`, `Resolver.context`, #51): a template or a
  `+` concatenation whose static start names a directory (``import(`./locales/${l}.json`)``,
  `require('./plugins/' + n)`, `require(require.resolve(...))`), `import.meta.glob` with
  literals (Vite; `!` exclusions are ignored, so never fewer files) and `require.context`
  with a literal directory (webpack; its regex literal is applied when Python can compile it,
  else every file) become edges to every checkout file below the directory, at any depth,
  that matches the static name start and end (Node's extensions, `/index.*`, `.js` → `.ts`),
  the glob or the regex: as bundlers' context modules include. The directory resolves
  relatively or through tsconfig `paths` (every target: TypeScript tries them in turn) or
  `baseUrl`. It stays dynamic, never guessed, for: no static start; a directory of only
  `./`/`../`; a bare package; outside the checkout or not a directory in it; the repo root;
  a Jest `moduleNameMapper` matching it; root-relative globs (Vite's root isn't known),
  braces or extglobs; a concatenation with anything but `+` and member access outside
  brackets (`?:`, `||`, `-` could change the value); no matching file; more than
  `MAX_CONTEXT_FILES` (500). Assumed, as bundlers do: the computed part doesn't climb out of
  the directory with `..`. Before #51 `import('./a/' + x)` was read as a literal `./a/` and
  `import.meta.glob`/`require.context` were ignored: their files had no edges at all.
- **Resolution**, first that applies: a JSON Jest `moduleNameMapper` (`jest.config.json` or
  package.json `jest`; a match that maps outside the checkout, like a CSS stub, is no edge);
  relative paths (exact, TS ESM's `.js` → `.ts`, `.ts .tsx .js .jsx .mts .cts .mjs .cjs
  .json`, then `index.*`); the nearest tsconfig.json/jsconfig.json's `paths` and `baseUrl`
  (JSONC, `extends` within the repo; a child's `paths` replace its parent's, as in
  TypeScript); workspace packages (package.json `workspaces`, pnpm-workspace.yaml,
  lerna.json, `!` exclusions) by `exports`/`source`/`module`/`main`, a built entry
  (`dist/`, `lib/`, `build/`) mapped back to `src/`, else `src/index.*`, `index.*`, and the
  package's package.json as an edge. Anything else is external or not in the checkout: no
  edge, never an error. node_modules is never read. A deleted file counts as existing, so its
  importers are selected.
- **What is sent:** `affected_files` gets Jest test file → changed files it imports, at any
  depth (every server takes it; one from before the JS graph ignores JS keys). `/select`
  alone also gets `js_graph`: each test's nearest changed file, the file it imports on the
  way and the depth (for reasons like "imports changed module src/price.ts (via
  src/cart.ts)"), the tests that reach a dynamic file, and notes (a `jest.config.ts` it
  couldn't read). An older server's 422 on `js_graph` gets the request again without it.
- **On the server:** a key matches a known Jest test by its repo path, or by the project-
  relative path jest-junit reports (`packages/web/src/a.test.ts` ends with `src/a.test.ts`).
  Imports cover the changed file (no fallback) and link it for triage (medium), like
  Python's. Tests that reach a dynamic file are selected for any JS change but cover
  nothing, so a change only a dynamic import might reach still falls back.
- **New test files:** a changed file matching Jest's default patterns with no known test in
  it runs whole and first (a unit with no ranked test), under the path the known tests use:
  repo-relative when a known test lives in its directory or above it, else project-relative
  when a known test directory ends its directory (the deepest such match gives the project
  root). With none (or no known Jest tests at all) the path can't be trusted: the full suite.
  A changed known test file that jest-junit reports from its project's root matches its tests
  the same way (and triage links it). `WouldRun` can't credit a new file's tests in shadow
  mode: no test IDs yet.
- **Test files without `addFileAttribute`:** jest-junit writes one `<testsuite>` per test
  file but no file unless asked. `core/junit.py` takes a suite named by a JS/TS test path
  when the classname equals the name (jest-junit's `usePathForSuiteName` with its default
  templates), and the name of a "Test suite failed to run" result; not a path-like
  classname (Vitest writes those, and isn't Jest). For the default templates (classname = name = describe
  titles + test title), `record` (`cli/jestfiles.py`) finds the one Jest test file in the
  checkout whose string literals make up every test name of the suite (titles joined by
  spaces; `test.each` placeholders match anything) and adds `file` to the testcases of the
  report it uploads; re-runs use the same search. Two candidate files, or none, leave the
  suite without a file, with a warning: never a guess. A placeholder-only title (`'%s'`)
  matches nothing (it would make every suite ambiguous). One `JestFinder` per checkout per
  command (`jestfiles.finder`) reads the Jest-project test files once, within
  `TIME_LIMIT_S` (20 s, walk included); past it the search stops for good and no later suite
  gets a file (a partial read could leave one wrong file as the only match), with one
  warning per command.
- **Depth:** the nearest change's depth goes to `/select` twice: in `js_graph` (the
  reason's "via") and in `import_depths`, which the risk order reads (depth 1 = a direct
  link), as for the other graphs.

### Java and Kotlin (Maven and Gradle)

`cli/javagraph.py` (Kotlin files: `cli/kotlinsrc.py`), built by the CLI in the checkout, with
no JVM, Maven, Gradle or Kotlin compiler.

- **Build model** (`detect_build`): Maven's `pom.xml` and its `<modules>` (profiles' too),
  recursively; Gradle's `settings.gradle[.kts]` `include` of string literals (a single project
  without one). Each module's sources are `src/{main,test}/java` (Java and Kotlin) and
  `src/{main,test}/kotlin` (Kotlin only). Settings are inherited along `<parent>`
  (relativePath) for Maven, from the root build file and buildSrc for Gradle. A module is *not
  analysed* (a change to its sources runs the full suite) with custom source directories
  (`<sourceDirectory>` other than the conventional ones, kotlin-maven-plugin `<sourceDirs>`,
  any Gradle `srcDir`), annotation processors that may generate code (kapt, KSP, anything but
  Lombok and checkers: ErrorProne, NullAway, the Checker Framework; a `buildscript {}` classpath
  or `apply false` doesn't count), Kotlin Multiplatform (its plugin, `src/commonMain`-style
  source sets), or Groovy or Scala sources. Plugin-only included builds
  (`_plugin_builds`: `includeBuild("x")` of a literal path in the checkout with no block,
  inside `pluginManagement { }` or naming a build whose every build file develops plugins or
  applies none, never one of the build's own projects) are read like buildSrc (shared build
  logic for the flags) and sent as `java.build_logic` with buildSrc: any changed file in one is
  a build file (the full suite). A build it can't read (an
  `include` of anything but literals, any other `includeBuild`, `projectDir`, Android, Maven and Gradle
  side by side with no wrapper to decide) is *unsupported*: every Java change runs the full
  suite.
- **Graph:** a tokenizer skips comments, strings, text blocks and char literals; each file's
  `package`, imports (single-type, static, on demand), top-level types, identifiers, dotted
  names and string literals are resolved to the repo's classes: imports (a nested class's
  file, a static import's class), on-demand imports by the simple names used, same-package
  names, fully-qualified names in code, and strings that name a class (`Class.forName`).
  Edges are reversed from the changed files to the test classes, across modules, with the
  nearest change, the file on the way and the depth. An import of a class no source declares
  in one of the repo's packages (generated code) makes the file *dynamic*: tests that reach it
  run for any Java change but never count as covering it.
- **Kotlin** (#102): a tokenizer (nested comments, strings and raw strings whose `$name` and
  `${...}` templates are code, char literals, backtick names; newlines end an `import`) and
  `parse_kotlin` read the package, imports (a class or a top-level member, `as` aliases, star
  imports), the top-level types (several per file, any name) and top-level functions and
  properties. Types and the file's facade class (`FileNameKt`, or `@file:JvmName`) join the
  Java index, so Java and Kotlin resolve each other; members are indexed per package and by
  fully qualified name, overloads in several files linking to all of them. Same-package and
  star-imported simple names match types and members; a file with a top-level `operator fun`
  links every file of its package and every star importer (an operator call names no
  function). A file the tokenizer or brace count can't close is *unparsed*: dynamic, and a
  change to it runs the full suite. Test classes of Kotlin files come from the source
  (classes and objects, not interfaces, enums or annotations), sent as `java.kotlin_files`
  (every test file and the changed main files: package and classes), with `java.unparsed`;
  both only when non-empty, so a Java-only payload is unchanged.
- **What is sent:** `affected_files` gets test file → changed files (every server takes it;
  one from before Java support ignores them), and `/select` alone gets `java`: the tool,
  wrapper, modules (with why one isn't analysed), every module's test classes (from file
  names, so even history-selected tests get a runner), and the graph's details. An older
  server's 422 on `java` gets the request again without it (Java tests then run in full).
- **On the server:** a known test whose outer class (before `$`) is a test class of the
  checkout gets the build's runner and its module. A changed main class selects its tests by
  name (`FooTest`, `FooTests`, `TestFoo`, `FooTestCase`, `FooIT`, `FooITCase`) in its module,
  else in any module (direct links); a changed or new test class runs itself; the graph's
  users are import links, like imports (direct when the test class uses the changed class
  itself, else indirect: see "Import depth"). `src/test/resources` selects the module's test
  classes. A Kotlin file is its classes (`selector.jvm_file`): a test file's classes run, a
  main file maps by each type's name and by its file name (tests of top-level functions);
  without `kotlin_files` (a deleted file, an older CLI) the path names the class, as for
  Java. Main resources, Groovy and Scala, Kotlin scripts that aren't build files, unanalysed
  modules, an unparsed or deleted Kotlin main file and an unsupported build run the full
  suite; so does a changed class nothing reaches.
- **Module build files** (#54, `javagraph.build_scopes`): the build model also reads which
  modules depend on which. Maven: any `<artifactId>` a POM names outside
  `<dependencyManagement>` and comments (dependencies, plugins and their dependencies,
  profiles, exclusions, its `<parent>`: more dependents, never fewer); a BOM's managed list
  isn't a dependency (the BOM doesn't change when a module's POM does). Gradle:
  `project(':x')` / `project(path: ':x')` in a project's build file, and in the root build
  file or buildSrc for every project. A changed module `pom.xml` or `build.gradle[.kts]`
  (never the root's) gets a scope: its module and every module depending on it,
  transitively, sent as `java.build_scopes` (only when there is one: an older server rejects
  the key and with it all of `java`, but it ran the full suite for any build file anyway).
  The server runs every test class of the scope's modules (a class with no history as a new
  one; `JavaBuildInfo.module_classes` keeps each module's own list, since `test_classes`
  keeps one module per class) instead of the full suite. Unscoped, so the full suite as
  before: a parent or aggregator POM (`packaging pom`, `<modules>`, a `<parent>` of another
  module by relativePath or artifactId), a POM with `<dependencyManagement>` or
  `<pluginManagement>`, an artifactId siftwise can't read, a Gradle build file that
  configures other projects (`subprojects`, `allprojects`, `rootProject`, `childProjects`,
  `configure`, `evaluationDependsOn`), a scope with a module whose tests the class lists may
  miss (other languages, custom source dirs or sets, build-helper sources; an annotation
  processor alone doesn't hide test classes), a build file the model doesn't place (a POM
  under test resources), and every module when one POM names an artifactId by
  `${property}` or a Gradle build uses `projects.x` or a non-literal `project(...)`.
  Triage still links a module build file like a root build file (low, every test): recorded
  runs keep no build model.
- **Commands** (#54: one for all modules where that's safe), classes and modules in risk
  order, packed by the budget like any unit (a unit is still a module's class): Maven
  `./mvnw -B -pl a,b -am test -Dtest=A,B -Dsurefire.failIfNoSpecifiedTests=false` (no `-pl`
  when the root project is one of them; `-am` builds the modules they depend on, their tests
  filtered out by the same `-Dtest`, so no installed snapshot is needed; `verify` with
  `-Dit.test=... -Dit.failIfNoSpecifiedTests=false` when Failsafe's `*IT` classes are in it);
  Gradle `./gradlew :a:test --tests A :b:test --tests B` (`:test` for the root project).
  Checked for real (Maven 3.9.9, Gradle 8.10.2, `tests/test_java_commands_real.py`): one
  Maven `-Dtest` list of fully qualified names runs exactly those classes in every module of
  the invocation (a same-named class in another package doesn't run), so a class name two
  modules share runs in both: such a module (`JavaBuildInfo.shared_classes`) keeps its own
  command. Gradle's `--tests` filters only the task before it, so one command is always
  safe. Maven runs one invocation in reactor (dependency) order: across modules the risk
  order only orders the commands. The full suite is `mvn -B verify` (with integration tests
  in history; else `test`) or `gradle test`.
- **Triage** links Java tests without the build model (recorded runs keep only the edges): a
  changed test class (high), name mapping (high), a graph user (medium). A Kotlin test file
  maps to the class its path names: one holding other classes links them only through the
  graph's edges of the path-named class.
- **Limits:** reflection by computed name (Spring component scanning, `ServiceLoader`),
  resources loaded by name, and code generated outside annotation processors are invisible:
  declare them with `[[depends]]` rules. A module per command means Maven builds shared
  upstream modules once per module that needs them. A known test reported under a class no
  test file is named after (a second top-level class in a file) has no runner: selecting it
  falls back to the full suite. Shadow mode credits every test of a class it runs
  (`java_classes`, migration 0012), new ones too.

### Test fixtures

`.siftwise.toml` `fixtures` (globs) marks test data. The CLI (`cli/fixtures.py`) sends
`/select`'s `fixture_refs`: each changed file under a fixture glob -> the test files that
reference its fixture. The fixture is the path component after the glob's literal prefix
(`tests/fixtures/java_gradle`, or a file directly there); a file references it when its text
contains the fixture's name as a token (not preceded by `[A-Za-z0-9_.-]` nor followed by
`[A-Za-z0-9_-]`). Read: Python test files and helpers (`conftest.py`, non-test modules in a
`tests`/`test`/`testing` directory), Jest test files, `_test.go` and `src/test/**.java`, never
inside the fixtures. A helper's importers count through the Python graph. Files the root build
includes (a Maven/Gradle module, a `go.work` `use`, a JS workspace package, a `.go` file of a
module other than the fixture's own; or any file when the root Java build is unreadable) are
not sent, so they stay build files.

The selector takes those files out of the build-file, nested-manifest and Java checks; they
still go through path mapping and `[[depends]]`. Each referencing test file runs whole
(`fixture X, referenced by Y`, an indirect link; the summary names them too). A fixture file
nothing covers runs the full suite with a reason naming it. The selection keeps its
`fixture_files`, which shadow mode stores (`ci_selections.fixture_files`, migration
0014); a failure such a selection missed, linked to nothing but those files, gets the miss
cause `fixture` with a `[[depends]]` suggestion. `fixture_refs` is `/select`-only (an older
server's 422 drops it: the full suite, as before); triage's `change_links` doesn't read it.

## Risk order

Every selected test gets a risk score, a rank and a short reason (`core/risk.py`). With
`order: risk` (the default) the commands list the riskiest tests first, so a likely failure
shows up early. The score only orders what was already selected: the same tests run either
way. It's a fixed sum, with no learning, of data siftwise already has (the selection's
reasons and `test_stats` over the stats window):

```
score = link + 3 × recency × (1 − flaky) + 2 × failure_rate × (1 − flaky) + new
```

| Term | Value |
|---|---|
| `link` | the test's strongest reason: **6** direct (its own file changed; path mapping: `test_x.py` for `x.py`, the changed file's Go package, a JS test named after it; or its test file (Python, Jest, Java) imports changed code itself, import depth 1); **3** indirect (an import of changed code through other files, or of unknown depth; a Go package importing a changed package, at any depth; a `[[depends]]` rule; a nested build file); **0** history only (co-change, recently failed or broken on main, `always_run`) |
| `recency` | `0.5 ^ (days / 7)`: days from the test's last failure to the repo's newest run (not to now, so the answer doesn't drift with the clock); 0 if it hasn't failed in the window |
| `failure_rate` | failures ÷ runs in the window |
| `flaky` | `test_stats.flaky_score`: recency and rate count only failure evidence that isn't flakiness |
| `new` | **2** if the test has fewer than 3 runs in the window |

Ties go to the shorter average duration (unknown last), then the test ID. Scores are rounded to
3 decimals, so the order is the same everywhere.

**Example.** A change to `src/shop/cart.py` selects three tests. `tests/test_cart.py::test_total`
maps to it by path, has 50 runs and no failures: 6. `tests/test_zip.py::test_zip` imports
`shop.cart` through another module: 3 (had it imported `shop.cart` itself, import depth 1:
6). `tests/test_tax.py::test_rate` only failed alongside
`cart.py` before (co-change), most recently 10 days before the newest run, in 10 of its 50
runs: 0 + 3 × 0.5^(10/7) + 2 × 0.2 = 1.51. So the command is
`pytest tests/test_cart.py::test_total tests/test_zip.py tests/test_tax.py::test_rate`. Had
`test_rate` failed a day earlier than the newest run, it would score 3.12 and come before
`test_zip`. A recent failure can outrank an indirect link, but for a test with 3 or more runs
never a direct one: failures add at most 5.

**What the order guarantees, per runner:**
- **pytest:** it runs its arguments in the order given (files, then a file's tests in definition
  order). Plugins that reorder or parallelise tests (pytest-randomly, pytest-xdist) undo it.
- **Go:** one `go test` command per package, joined with `&&`, so packages run one after another
  in risk order. Within a package, Go runs tests in source order. A plain `go test ./a ./b` would
  build and run packages in parallel, which is why siftwise keeps one command per package.
- **Jest:** files are listed in risk order, but Jest runs files in parallel across workers and
  its default sequencer reorders them (failed and slow files first). Use `--runInBand` and a
  custom `testSequencer` to keep the given order; otherwise treat it as a hint.
- **Commands** come by their best-ranked test. A pytest argument with no selected test (a changed
  or added test file, a module run with `--doctest-modules`) ranks first: it is the change
  itself.

`order: default` (`siftwise select --order default`, the Action's `order` input,
`SIFTWISE_ORDER` on GitLab, the MCP `order` argument) keeps the old order: by path, package
and test ID. Clients send `order` only for `default`, so a new client still works with an
older server.

**Risk per unit of time** (a unit's best score divided by its estimated duration, with
or without link tiers) was evaluated and not adopted: on the rdflib and substrate replays it
wasn't clearly faster by time and was slower by test count
([eval results](docs/eval-results.md#risk-order-time-to-first-failure)). It stays in the
eval only.

**Import depth.** `/select` takes an optional `import_depths`: test file (Python, Jest, Java)
or Go package -> the shortest import depth from it to a changed file, 1 = it imports changed
code itself. The CLI computes it with the graphs it already builds:
- **Python** (`PyGraph.depths`): the shortest chain over the import edges (a parent package's
  `__init__.py` is an edge, so `from pkg import core` imports `pkg/__init__.py` directly); a
  `conftest.py` pytest loads for the test is one hop.
- **Go** (`GoGraph.depths`): direct edges from `go list`'s `Imports` (non-test files) and the
  tested package's `TestImports` and `XTestImports`; depth 1 = the package changed, or it or
  its tests import a changed package. `Deps` (transitive) still decides what is affected.
- **Jest, Java:** the graphs' `nearest.depth`.

Depth 1 makes a test file's import a direct link (Python, Jest, Java); deeper, or a test with
no depth sent, stays indirect. **Go packages are never promoted:** the CLI sends their depth,
but the selector keeps every Go dependent indirect. Go's graph is package-level, and a
package importing the changed package itself is the common case (83% of the import-linked
packages in the substrate replays, against 16% of rdflib's test files at depth 1), so depth
didn't single out the closest tests; it lifted every importer over the e2e suites a
`[[depends]]` rule selects, which made substrate's risk order worse (docs/eval-results.md,
"With import depths"). Only the three file-graph import signals read it: path mapping stays
direct and Go imports, `[[depends]]`, nested build files and dynamic imports stay indirect
whatever the depth. It is order only, so
`order: default` and the selected tests are the same with or without it (a time budget does
pack in risk order, so it can keep other tests). An older server rejects the field; the
clients send the request again without it (`OPTIONAL_SELECT_FIELDS`), and every import is
indirect, as before. It isn't stored (`runs.affected`, shadow selections) and triage doesn't
read it.

**Limits:** depth counts import hops, not how much of the changed code a test exercises: a
test that imports a large module for one constant is as "direct" as one testing it. Measured
on Python (rdflib) and Go (substrate) only: the Jest and Java depths have no replay with
failures to measure time to first failure on. Recency counts
failures on any branch: the request doesn't say
which branch it is on, and other PRs' failures count as well. Measured on rdflib and substrate
PR runs in [eval results](docs/eval-results.md#risk-order-time-to-first-failure).

## Time budget

A time budget (`siftwise select --budget 5m`, the Action's `budget` input, `SIFTWISE_BUDGET` on
GitLab, the MCP `budget` argument, `budget_seconds` in `/select`) runs only the highest-risk
part of the selection that fits. It is off by default; without it nothing changes. It is the
one thing that makes siftwise run *less* than its selection, so every result says so
(`budget_limited`, `budget`). It is an estimated **target, not a cap**: estimates are mean
durations, the first unit runs even when it alone is over, and every surface shows the
estimated time against the target ("budget-limited (estimated 4m 50s of a 5m target): N tests
left out").

- **Packing.** The selection's runnable units (a pytest argument, a module under
  `--doctest-modules`, a Go package, a Jest file) are walked in risk order (a unit by its best
  rank; a changed file with no known test first). Each is kept if its estimate still fits in
  what's left of the budget; one that doesn't is skipped and the walk goes on, so a single big
  unit high in the order doesn't leave the rest of the budget unused (a smaller, lower-ranked
  unit may then run while a bigger, higher-ranked one is left out). The first unit always
  runs, even alone over the budget, so a budget never runs nothing when tests were selected.
- **Estimates.** A unit costs the mean durations (`test_stats.avg_duration_ms`) of the known
  tests it runs: a whole file or package counts every known test in it, Go subtests count
  inside their parent. A test skipped in every run of the stats window counts as 0 (it will
  most likely skip again). Any other test with no known duration counts as the 90th
  percentile of the repo's known per-test means, a unit with no known test (a new test file)
  as one such test. That errs towards running less than fits, not more. Without any durations the budget
  isn't applied (`budget.applied: false`, with a note). For a CI leg whose variant has stats
  (`ci.variant` or `shadow.variant`), a test seen on that variant costs its
  `test_variant_stats` numbers by the same rules, and one not seen on it costs its
  all-variant mean; the full-suite estimate (`estimated_ms`) then counts only the known tests
  seen on that variant. Without a variant, or one with no rows, nothing changes.
- **Full-suite fallbacks.** When siftwise would run the full suite (an unknown diff, a build
  file, an unmapped file), a budget packs the full suite's known tests the same way, every
  test ranked as history-only, and the result is a *budget-limited full suite*: mode
  `selective`, the full-suite reason kept in the reason. If the full suite fits, it runs as it
  is (its own commands also run tests not known yet). Known tests no runner can name (e.g.
  doctests siftwise can't map to a file) can't be packed: they're counted as left out. With no
  history or no durations to rank and estimate by, the budget isn't applied and the full suite
  runs.
- **Honesty.** The response gives the tests left out, their estimated time and their share of
  the selection's total risk score. The PR comment and GitLab note show a bold
  "budget-limited (estimated X of a Y target): N tests left out" line, the CLI prints it on
  stderr, and MCP returns it (`budget`) and adds it to the next step. A budget-limited run is never called a complete check.
- **Shadow mode.** A budget-limited shadow selection is stored as what would have run, plus
  the selection the budget cut (`ci_selections.budget`). A miss that selection would have
  run gets the cause `budget`, ahead of every other cause, and recall counts it like any miss.
  `/recall` and `siftwise report` show the budget-limited runs and their misses separately.
- **Older servers.** `/select` forbids unknown fields, so a server from before budgets
  answers `budget_seconds` with a 422 naming it (`cli.budget_rejected`). The Action and GitLab
  glue and MCP fail open: the full suite, with a warning that the server doesn't support
  budgets. `siftwise select --budget` exits 1 with that error. Clients send the field only when
  a budget is set.

Measured on the rdflib and substrate replays (budgets of 10%, 25% and 50% of each run's
measured time) in [eval results](docs/eval-results.md#time-budget-recall-within-a-budget).

## Triage verdicts

The first rule that applies decides:

| # | Situation | Verdict | Confidence |
|---|---|---|---|
| 1 | The same commit and variant passed before, or passed on one of this run's re-runs | **flaky** | high |
| 2 | Failing on main for this variant at the last main run before this one | **pre-existing** (a `known_flaky` listing is only noted) | high for a streak of 2+ main runs or a matching message, else medium; at most medium if the change also links to the test |
| 3 | The diff is unknown | **unknown** | low |
| 3b | Listed in `known_flaky` | linked to the change: **unknown**, re-run to tell; else **flaky** | low; flaky: medium, high with strong flaky history |
| 4 | No history before this run | **new regression** if the test's own file changed (medium), else **unknown** | |
| 5 | Linked to the change, with flaky evidence | **unknown**: re-run to tell | low |
| 6 | Linked to the change | **new regression** | high: the test's file or path mapping; medium: an import, a `[[depends]]` rule or a nested build file; low: a root build/CI file. One level lower without a passing main run to compare with |
| 7 | Not linked, with flaky evidence | **flaky** | high with 2+ events or a matching message, else medium |
| 8 | Not linked, no flaky evidence | **unknown** | low |

- **Linked** means the selector's change-based signals only (file, path mapping, imports,
  `[[depends]]`, build files). History signals (co-change, recently failed, always-run) never
  link a failure to *this* change.
- **Flaky evidence** comes in two kinds, counted apart: a fail and a pass on one commit and
  variant; or a failure on a run whose change didn't link to the test, then a pass on the
  branch's next run, whose change didn't either.
- **Failure messages** are evidence only: normalised, a match raises confidence and a mismatch
  is noted, never decisive.
- `unknown` always has low confidence. Triage never guesses.

### known_flaky expiry and `siftwise flaky`

- **One rule:** `repoconfig.active_known_flaky(entries, on)`: an entry applies while
  `on <= until` (no `until` = always). Every reader goes through `cli.main.known_flaky`
  (record via `gha.recorded_known_flaky`, `siftwise triage`, MCP triage and explain), which
  picks BASE's list for a change and returns the globs in force, whether the checkout's
  entries (globs or dates) differ, and the expired entries. The server only ever sees globs.
- **The date:** `cli.main.known_flaky_date`: the UTC date the CI run started (record's
  `started_at`: the Actions API's `run_started_at`, GitLab's pipeline creation), else today
  in UTC (local triage, agents). A CI clock, not a commit date (author-set). Record stores
  the globs it applied (`runs.known_flaky`) and the expired entries
  (`runs.known_flaky_expired`, migration 0015; sent only when non-empty, and dropped on an
  older server's 422), so re-triaging a run later gives the same verdicts and the failures
  section (written by rollup, with no checkout) can say "known_flaky entry expired".
- **`GET /repos/{repo}/flaky`** (read scope; `core/flaky.py`): per test, the (commit,
  variant) pairs in the window (the days before the repo's newest run) where it both failed
  and passed, across attempts and runs (re-run uploads included): `test_stats.flaky_score`'s
  definition, counted. Failures come through `ix_test_results_failed`; passes and run counts
  through primary-key probes of only the tests that failed (one key-array lookup per window
  run, fenced with `OFFSET 0`: without the fence the planner sorted all 42M substrate
  results). Measured 2026-11-18, warm: rdflib 0.09 s, dropwizard 0.06 s, substrate 3.2 s
  (627 flaky tests, subtests included). It also returns the `known_flaky` the newest main
  run applied, for `siftwise flaky` outside a checkout. `siftwise flaky` matches with
  `selector.matching_glob`, the function triage's `known_flaky_match` uses.

## Shadow comparison

- The unit is a test in one CI run attempt. It's flaky only if triage called it flaky on every
  failing leg, and missed if any non-flaky failing leg's selection wouldn't have run it.
- Whether a selection "would have run" a test is decided by the same code (`WouldRun`) that
  the evals use, from the stored selection, never by re-selecting.
- Each miss gets a cause, the first that the evidence supports: `budget` (a time budget left
  out a test the selection had), `new_test`, `flaky_history`, `unknown`, `config_gap`,
  `no_link`. Only `config_gap` gets a suggested `[[depends]]` rule,
  shown and never applied.
- A run counts as selective only if every compared leg's selection was; full-suite fallbacks
  catch everything, so the report always shows the selective-only recall next to the overall
  one.

## Dashboard

```mermaid
flowchart LR
    B[Browser] -->|HTTPS| P[TLS proxy]
    P -->|X-Forwarded-Proto/-Host| F[ForwardedMiddleware]
    F --> A[BearerAuthMiddleware]
    A -->|"/ui paths"| D[DashboardAuthMiddleware]
    A -->|API paths: Bearer only| R[API routes]
    D -->|valid session| U["/ui pages"]
    D -->|no session| L["303 to /ui/login"]
    U --> C[core: shadow.recall, flaky.flaky_tests, triage.triage_ci_run]
    D -.->|every request| S[(ui_sessions + api_tokens)]
```

- **Its own auth, before any body is read.** `BearerAuthMiddleware` leaves `/ui` paths to
  `DashboardAuthMiddleware`, which needs a session cookie on every page but the login page,
  the login POST and the stylesheet. The login POST is the one body read before auth: a form
  of at most 4 KB. The API never accepts the cookie, so a browser session can't be used for a
  cross-site API call. Every `/ui` route is in `ROUTE_SCOPES` as a read.
- **Server-side sessions** (`core/ui_sessions.py`, migration 0016): the cookie holds a random
  ID, `ui_sessions` its SHA-256 plus the token that signed in (`api_tokens.id`, or a salted
  digest of the admin token). Every request checks that token again, so revoking it (or
  changing `SIFTWISE_API_TOKEN`) ends the session at once. Chosen over a signed cookie: the
  workers keep no state but Postgres, a signed cookie can't be revoked before it expires, and
  it would need a new shared secret.
- **Repo binding:** a page of a repo the token can't see answers the same 404 as a repo that
  doesn't exist; the repos page lists other repos only for admin and `*` tokens.
- **One window rule:** every page's window is the last N days back from now (`?days=7|30|90|
  all`), like `GET /recall`. The flaky page passes `end=now` to `flaky.flaky_tests`, whose
  default (the API route, `siftwise flaky`) ends at the repo's newest run. Counts come from
  one query per page (`data.activity`: CI runs in all and in the window, newest and oldest
  run, the same for shadow runs), which also tells an empty window from an empty repo.
- **The public origin:** `ForwardedMiddleware` (`api/forwarded.py`) applies a trusted proxy's
  `X-Forwarded-Proto`, `-For` and `-Host` (`--forwarded-allow-ips`); the login and logout
  forms check `Origin` against that public origin, and the cookie is Secure unless the page
  is plain HTTP on localhost (anything else on plain HTTP is refused).
- **No maths of its own:** recall and weeks come from `shadow.recall`, flaky tests from
  `flaky.flaky_tests` (entries to paste formatted like `siftwise flaky`'s), a run's verdicts
  from `triage.triage_ci_run`. The runs list shows failing tests only: counting 20 runs'
  verdicts in one batched load (`triage.triage_ci_runs`) took 11 s on rdflib's history.
- **Rendering:** Jinja2 with autoescape forced on, no `|safe` on data; a Content-Security-
  Policy with no scripts and no inline styles (`default-src 'none'; style-src 'self'`), one
  versioned stylesheet, inline SVG bars with the numbers beside them.

## Design rules

- **No peeking.** Triage, the replay evals and shadow verdicts use only runs strictly before
  the cut-off (by run time, then id), and never another upload of the same CI run attempt; the
  one exception is the attempt's own re-runs, for rule 1. A test's file path counts only if it
  was reported before the cut-off. `test_stats` (which includes later runs) is never used in
  triage. Triaging an old run gives the answer it would have got live.
- **Fail open.** An unreachable server, a timeout, an HTTP error or a missing token makes
  `select` run the full suite and `record`/`rollup` warn; the MCP tools say to run the full
  suite or that verdicts are unavailable. siftwise never fails CI, except through `fail-on`,
  which the user opts into and which then fails closed: unavailable verdicts fail the step, so
  an outage can't let a regression through.
- **Base-branch `known_flaky`.** For a pull request, `record` stores the base commit's
  `known_flaky` list (`git show <base>:.siftwise.toml`), so a PR can't mark its own failures
  flaky and pass `fail-on`; its own changes to the list apply after merge. This assumes the
  workflow file itself is protected.
- **Change links are stored at record time.** `record` sends the links the change had in that
  checkout (`runs.affected`); triage on the server reuses them instead of rebuilding graphs. A
  graph that failed or was skipped stores NULL, which triage treats as an unknown change,
  never as "known, with no links" (that would make an import-only regression look unrelated,
  and so flaky).
- **Conservative selection.** When unsure, run the full suite: missing a real failure is worse
  than running extra tests.
- **Stateless workers, append-only raw data.** All state is in Postgres; raw results are never
  changed; `test_stats` can be rebuilt from them at any time. Ingest is idempotent, and a
  concurrent duplicate upload loses a unique-index race and returns the winner's run.
- **Retention deletes whole CI runs, outside every look-back** (`core/retention.py`,
  `siftwise server prune`, an admin command on the database, never an API route). The cutoff
  is each repo's newest run minus N days, N >= max(stats window, 90) + 30 (the dashboard's
  longest fixed view and a time-saved baseline's look-back); the selector's count windows
  (newest 500 CI runs, 500 with a known diff, 10 main runs) are always kept. A CI run goes
  whole (attempts, variants, re-runs) with its results, changed files, outcomes, failures,
  selections and attempt outcomes; `tests` rows stay (kept selections hold test keys without a
  foreign key). Batches of at most 50 CI runs / ~200K results, one transaction each under the
  repo's rollup lock; advisory lock (4, 0) keeps prunes apart. `SIFTWISE_RETENTION_DAYS` runs
  it daily from `siftwise server start`.
- **Deferred rollups.** A matrix leg's upload skips the rollup (`defer_rollup=true`); one repo
  rollup runs after all legs, under a per-repo advisory lock, in memory-bounded batches.
- **Tokens checked before the body, failing closed.** Every path but `/healthz` and the API
  docs needs a bearer token: the admin `SIFTWISE_API_TOKEN` (every repo, write) or a stored
  per-repo token (`api_tokens`, looked up by its SHA-256; only `sw_` tokens are looked up).
  `BearerAuthMiddleware` (`api/auth.py`) resolves it and checks the route's scope
  (`ROUTE_SCOPES`, by method and path template; an unlisted route needs `write`) and, for
  `/repos/{repo}/...` routes, the repo, all before the body is read: unknown or revoked = 401,
  read token on a write route or another repo = 403. Routes with the repo in the body or the
  query call `deps.authorize` before any lookup, so a token for another repo gets the same 403
  whether the repo exists or not. `/select` is a read, except that storing a shadow selection
  (`shadow` in the body) needs `write`. With no admin token and no active stored token: 503;
  a failing token lookup: 503. No token cache: a revocation applies to the next request, and
  each stored-token request costs one indexed lookup, plus an UPDATE of `last_used_at` at most
  every 10 minutes per token. Tokens are made with `siftwise token` against the database
  directly, never over the API, so the admin token can't mint tokens.
- **Migrations at start, once.** `siftwise server start` migrates under a Postgres advisory
  lock, so replicas starting together migrate once.
- **One CI flow, two providers.** `select`, `record` and `rollup` are the same code for GitHub
  Actions and GitLab CI (`gha.run_select`, `run_record`, `run_rollup`). A `Provider` decides only
  how a step reports: outputs (`$GITHUB_OUTPUT`, or a dotenv file for later GitLab jobs), logs,
  summaries, the comment (issue comments, or merge request notes) and Markdown escaping. GitLab
  reads the pipeline from its predefined variables. A merge request records its source commit,
  never a merged results commit, as GitHub records the PR head.
- **Secrets from the environment only; untrusted text inert.** The GitLab jobs take no token
  options and redact every token value from logs, files and the note. Test IDs, paths and
  reasons come from the change's code. Both the GitHub comment and the GitLab note show them as
  code spans only (no links, HTML, mentions or autolinks), and the GitLab note lets no line
  start a quick action. A fork merge
  request's pipeline has no tokens; elsewhere, a missing token makes `fail-on` fail closed.
- **Re-runs through each test's own runner.** `record`'s `rerun-unknown` (`cli/reruns.py`)
  picks a runner per failing test from its recorded ID and file and the checkout (pytest, Go,
  Jest, Maven, Gradle), builds commands that run exactly those tests (escaped regexes, Java
  names restricted to identifiers, no shell), and reads back JUnit reports that must name the
  tests as the CI run did; `go test -json` output is converted to JUnit by siftwise. Each
  round's reports are one upload (`rerun = n`); triage rule 1 then reads a pass as flaky.
  Maven's and Gradle's re-runs write into the CI run's report directories, so those reports
  are backed up first and put back after, whatever happened. A test that can't be matched (no runner, a different name in the re-run's report) keeps its
  verdict. Go tests re-run in their module's directory (a nested module, a `go.work`
  workspace's). JUnit 5 display names (Gradle's names, Surefire's phrased ones) re-run by the
  method that carries them, read from the class's source (`cli/javatests.py`: `@DisplayName`
  literals, `@ParameterizedTest`/`@RepeatedTest` name templates, nested classes); a name two
  methods may carry isn't re-run.

## Performance

A fixed number of queries per request, whatever the number of failures or matrix legs:
triage of a CI run attempt uses at most 17 queries (12 on rdflib's 22-leg attempt), and a
shadow comparison 27. `/select` reads
passing results only through `test_stats`. Measurements and the before/after numbers:
[eval results, Performance](docs/eval-results.md#performance).
