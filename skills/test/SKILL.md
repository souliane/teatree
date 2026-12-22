---
name: test
description: Testing, QA, and CI — running tests, analyzing failures, quality checks, CI interaction, test plans, and posting testing evidence. Use when user says "run tests", "pytest", "lint", "CI failed", "pipeline", "test plan", "QA", or any test/CI task.
compatibility: Linux, pytest, linting tools, CI CLI (glab).
requires:
  - workspace
  - rules
  - platforms
metadata:
  version: 0.0.1
---

# Testing, QA & CI

Running tests, analyzing failures, quality checks, CI interaction, test plans, and testing evidence.

## Dependencies

- **t3:workspace** (required) — provides server and environment context. **Load `/t3:workspace` now** if not already loaded.

## Writing New Tests

When adding a new test, default to an integration or E2E test — not a unit test. Concretely:

- **Django test client** (`client.get(...)`, `client.post(...)`) for views and URL endpoints.
- **`call_command("name", ...)`** for management commands (Typer + Django glue).
- **Real overlay against `tmp_path`** with real `git init` for provisioning, worktrees, env files.
- **Playwright** for browser-visible behavior (the spec meets `/t3:e2e` § "Four rules every spec meets"). The spec goes in the project's dedicated E2E repo — a sibling checkout (`../<project>-e2e/`) when the project has one, else this repo's own `e2e/` directory. A dedicated E2E repo is exclusive: once one exists, a spec never lands anywhere inside the product repo, because a spec split across two homes is a spec the E2E suite does not run.
- **`subprocess.run(["t3", ...])`** (mark `@pytest.mark.integration`) when only the real CLI entry point reproduces the bug.

**Mock only unstoppable externals:** network calls (GitLab / Slack / Sentry), the clock (`time_machine`), third-party subprocesses. Don't mock teatree code, Django models, filesystem under `tmp_path`, or `git` — run the real thing. If setup is painful, that usually points at a design problem, not a need for mocks.

**Unit tests** are reserved for pure logic: parsers, formatters, branch-name / slug builders, regex validators, anything with no I/O. A unit test for glue code that's already covered by an integration test is duplicate coverage — delete it.

**A request for a test that stops a recurring class is its own deliverable.** When someone asks for a test or harness so a class of failure stops coming back, build a test that fails for every instance of the class. Do not fold one narrow assertion into an open pull request. If the open pull request is about something else, the test ships separately (`/t3:ship` § "Isolate Unrelated Fixes").

**Verify in the checkout where the bug lives.** A regression that only reproduces in a primary checkout (not a worktree, which isolates its data directory and database) is verified in one; a green run in a worktree proves nothing about it.

Read the target repository’s testing rules. TeaTree keeps its rule and review gate in [Test-Writing Doctrine](../../docs/blueprint/agent-guide-testing.md#test-writing-doctrine). `t3:review` enforces it per-PR (§ "New-Test Shape Check"). When rebalancing existing tests, the coverage gate must not drop.

## Workflows

### Backend Tests

**Run tests ONLY via `t3` — never raw `docker compose` (Absolute Rule).** The `t3` wrapper sets the correct env, project environment, DB name, and collection scope; a raw `docker compose up` + bare `pytest` reproduces neither and silently drifts from CI. Do this, in order — never the right-hand alternative: <!-- local-verification: cited-not-prescribed -->

1. Bring services up with the overlay command — **never** `docker compose up` / `docker-compose up`:

   ```bash
   t3 <overlay> worktree start
   ```

2. Run the suite with the overlay command — **never** a bare `pytest` / `uv run pytest` against the raw containers: <!-- local-verification: cited-not-prescribed -->

   ```bash
   t3 <overlay> run tests --reuse-db
   ```

3. In CI, the single canonical entry point is the same command:

   ```bash
   t3 <overlay> run tests
   ```

**Prerequisites:** Docker services (Postgres, Redis) must be running. Start them with `t3 <overlay> worktree start` (see `/t3:workspace`) — never raw `docker compose`. Read the project's test reference (e.g. `references/running-tests-and-lint.md`) for the full setup steps.

- `t3 <overlay> run tests` runs the project test suite and records success against the checkout HEAD. An absent test command yields “Not tested” and exits with status 1. A manual `lifecycle visit-phase <id> testing` requires a successful run at the current head of each checkout.
- Flags: `--reuse-db`, `--failed-first`, optional `--parallel`.
- Always run with `--reuse-db` for speed unless schema changed.
- Use `--failed-first` to quickly re-verify fixes.
- To run only the tests for a specific file or directory, append the path after `--`: `t3 <overlay> run tests -- path/to/test_file.py` (extra args after `--` are forwarded to pytest). This scopes verification to the changed module instead of firing the whole suite locally.
- **In a factory run pod the tests must be named.** There `t3 <overlay> run tests -- <files, directories or node ids>` restores the test databases from the migrated reference snapshot and runs only what it is named; a run naming no test is refused, because the whole suite is CI's job, and `-n` takes a number.
- **`t3 <overlay> run tests` and a raw `uv run pytest` can report different total counts** (the CLI wrapper may apply a narrower collection scope than a bare pytest invocation). A passed-count delta between the two runners is a collection difference, **not** a regression — confirm by checking the delta exists on the untouched base commit too, and don't burn a cycle hunting "missing" tests when your diff touches no test files. When a brief cites an expected count, match it with the **same runner** that produced it. <!-- local-verification: cited-not-prescribed -->

### Branch Currency Before Gates — a clean tree is not a mergeable tree

`t3 tool verify-gates` validates whatever worktree you run it in, against ITSELF — it prints the checkout, SHA and branch it measured, so quote that SHA with the exit code and bind the run with `--expect-sha <head>` when a specific head is the target. It says nothing about whether the branch still merges into its target, so a ticket can pass every local gate and still be unmergeable. A coding phase that finished cleanly proves none of it: one commit, a clean `git status`, and a `git log origin/main..HEAD` showing only the ticket's own commit are all consistent with a branch that is dozens of commits behind, because the local `origin/main` ref is only as fresh as the last fetch.

Commit a resolved merge before running `t3 tool verify-gates --expect-sha <head>` so the SHA-bound check measures the committed gate code.

So the testing phase's FIRST action is the currency read, before any gate or test run:

```bash
git fetch origin <default-branch>
glab mr view <iid> --repo <owner>/<repo> --output json   # has_conflicts, detailed_merge_status
```

`mcp__teatree__pr_for_ticket` / `mcp__teatree__gitlab_pr_get` answer the same question when the MCP server is connected.

A headless testing dispatch is handed the verdict already: the `PHASE: testing — branch-currency preflight` block is read at prompt-build time and names the behind-by count plus any conflicting paths `git merge-tree` predicts. **When that block says `UNVERIFIED`, run the two commands yourself** — UNVERIFIED means the fetch or the count could not be read at dispatch, never that the branch is current.

A run starts with the target merged in unless that merge conflicted. While behind (or `has_conflicts`), merge first:

1. `git merge --no-edit origin/<default-branch>` — **merge, never rebase**.
2. Resolve each conflicting path by re-deriving intent from the ticket + commit message — never a blind `--ours` / `--theirs`.
3. Grep the tree for every consumer of whatever the conflict touched. A modify/delete conflict leaves stale references the conflict itself never names — a hardcoded module-path set in a fitness test, a BLUEPRINT paragraph, a skill bullet, a test importing the deleted module.
4. Re-run the targeted tests **and** `t3 tool verify-gates` on the MERGED tree, then commit the merge and push.

A merge that touches an un-modellable path (a CI workflow file) escalates `dev/test-affected.sh` to FULL. In a one-shot headless turn, do not block on that — the gate requirement is `t3 tool verify-gates`, which is prek-based and fast; pair it with the test files the diff and the conflict actually touch.

Worked example:  — the branch looked ready, was 11 commits behind, and carried a modify/delete conflict whose resolution needed four downstream edits, none of them visible from `git log origin/main..HEAD` alone.

### Local Test Selection — the testing phase's default lane

`t3 tool affected-tests` selects affected pytest tests for the testing phase. It over-selects and falls back to the full suite when it cannot scope a change. CI runs every test, and its required `test (3.13)` check combines the shards' coverage.

```bash
t3 tool affected-tests                 # human report: SCOPED (tach plugin + force-keep) or FULL + reason
t3 tool affected-tests --pytest-args   # emit the pytest invocation (the --tach flags + force-keep plugin)
t3 tool affected-tests --json          # machine-readable selection
t3 tool affected-tests --explain all   # trace why each test is force-kept over the plugin
t3 tool affected-tests --explain tests/teatree_core/test_admin.py   # trace one test

bash dev/test-affected.sh              # SCOPED only; FULL: run changed files or pinned node ids
```

How it selects: the **tach pytest plugin** is the impact engine — `--tach --tach-base origin/main` walks the reverse-import graph natively and deselects the tests a diff cannot reach, in one session. `t3 tool affected-tests` decides FULL-vs-scoped from the escalation policy and, on a scoped run, layers our **force-keep** plugin (`-p teatree.quality.force_keep_plugin`) over the deselection: the always-run floor (`tests/quality`, `tests/integration`, `tests/conformance`), the reference-reader tests for a changed non-imported path (a doc, or a `dev/` lane runner), the mirror-convention test path, and the changed test files themselves are kept regardless of what the graph says. A change to the lane's OWN selection machinery (`SELECTION_DEFINING_PATHS`: the `quality` classifier modules, `cli/affected_tests_tools.py`, `dev/test-affected.sh`) forces FULL — a selection cannot validate its own change; inspect `t3 tool affected-tests` before the lane and run changed test files when it reports FULL and let CI run the whole tree. Local runs are serial; pass `-n 2` at most, and leave automatic worker counts to CI or a machine dedicated to the run. The changed src modules run under `--doctest-modules` to match the CI shard flags. Zero test runs twice.

Degrades to a whole-tree FULL run with the plugin OFF (deterministically — over-run, never under-run) on any of: a changed `conftest.py` / `factories.py`; test settings (`tests/django_settings*`, `tests/config/**`); a migration (adds `--create-db`); a non-`.py` data file under `src/`/`tests/`; any file outside the modelled roots (`scripts/`, `hooks/`, `e2e/`, docs/skills `.md`); any deletion/rename; or a dirty merge-base. When the report says FULL, run the changed test files or pinned node ids locally and rely on CI for the full selection.

**Not a gate — and not a licence to skip local verification.** Inspect `t3 tool affected-tests` before running pytest. On SCOPED, run `bash dev/test-affected.sh`; on FULL, run changed test files or pinned node ids locally and rely on CI for the whole tree. What the local run must never be is a WHOLE-SUITE run: a subset cannot prove the 93% whole-tree floor, and proving that floor is CI's job, not yours.

### Running the whole suite in CI

Push to run CI on the committed tree. The core shards run the whole suite, and the required `test (3.13)` check reports the result.

```bash
git push
```

When that push opens the ticket's PR through the no-orphan hook, `mcp__teatree__pr_for_ticket` lists it afterwards. An empty list means the checkout has no `Worktree` row: register it with `t3 <overlay> workspace ticket <issue-url> --adopt` (`skills/ship/SKILL.md` § 4a1).

Never Y: reaching for a local whole-tree run to get that result — `bash dev/test-cov.sh`, or a bare `uv run pytest` over everything, which is the same thing spelled shorter. <!-- local-verification: cited-not-prescribed -->

`dev/test-cov.sh` is a debugger for a job CI has ALREADY reported red, on a machine where you can attach to it. It is never the route to a first whole-suite result, and never a pre-push step.

**A hand-picked directory list is not a substitute.** An oversized package directory is refused by the shared pytest guard before collection. `pytest tests/teatree_core tests/teatree_loop …` skips the always-run floor above, so a `tests/conformance` break — a new `ScanSignal` kind with no dispatch/statusline route — survives it. That reached CI twice. Use `bash dev/test-affected.sh`, which force-keeps the floor; CI runs `tests/conformance` on every pipeline, so a conformance break cannot merge either way.

### Recording an Executed Reproduction

A regression test is only evidence once it has been SEEN to fail on the pre-fix code
(`/t3:code` § TDD Discipline). For a FIX ticket, run the failing test before editing and keep that
failing run (command and output) for the ticket, then rerun the same command on the fixed tree and
keep the passing run. The pair is what shows the test failed BEFORE the fix and passes after.

A reproduction that genuinely cannot be executed is reported as such with the reason, never
passed off as a run.

### Order-Dependence (Shuffle) Lane

```bash
bash dev/test-shuffle.sh              # seed 7 by default
bash dev/test-shuffle.sh 7 1 13 100   # CI's full matrix, serially
```

The local twin of CI's `test-shuffle` job: the curated order-safe directory set run serially (`-n0`) under shuffled collection, so a test that leaks process-global state and the victim it breaks land in a failing relative order.

**Never hand-roll it.** `pytest-randomly` is deliberately out of the default `dev` group, so `uv run pytest -p randomly … | tail -5` on a plain env raises `ImportError: Error importing plugin "randomly"` **and still exits 0** — a shell pipeline reports its LAST stage's status, so a lane that collected nothing reads green to anything gating on the exit code. The runner installs `--group shuffle`, preflights `import pytest_randomly` and fails loud, passes `-o required_plugins=pytest-randomly`, and never pipes pytest. `tests/test_ci_shuffle_lane_scope.py` pins each of those guards plus directory parity with the CI job.

### Frontend Lint

- Run the project's frontend lint command (extension point: `wt_lint_frontend`).
- Fix lint errors before pushing.

### E2E Testing

See [`../e2e/SKILL.md`](../e2e/SKILL.md) (`/t3:e2e`) for the full E2E workflow: writing tests, running them, visual snapshots, evidence posting, and the pre-push visual QA gate.

#### Whether the change needs an e2e run

When testing finishes, the ticket is routed to an e2e run or to code review by what the changed paths are. Paths the overlay can judge (specs, migrations, CI, templates, styles, routes) settle it. A change that only touches frontend application logic (a component, a service, an effect, a guard) is left open, and the ship gate, the CLEAR gate and the scheduling then treat it as visible in the application.

`t3 <overlay> ticket assess-e2e <ticket-id>` closes it before testing completes: one model turn reads the diffs of those files and records `visible` and `confident` on the ticket, bound to the checkout heads and the files it judged. Only a confident "not visible" lifts the e2e requirement. Any other answer, a failed turn, a head that moves afterwards, or a gate asked at a head the record does not name keeps it, so the command is run again at the final head. The gates only read the record and never run a model themselves. An overlay that names runtime frontend code (`changes_runtime_frontend`) takes it out of this: such a change always needs its e2e run, so no model is asked about it (`/t3:e2e` § "Four rules every spec meets").

### Quality Check

- `t3 ci coverage` — print current coverage vs the configured floor; exits non-zero if any floor is missed. **Use this to confirm coverage still meets the gate after adding new code.**
- `t3 ci quality-check` — quality analysis.
- Run before finalizing to catch quality issues early.

### CI Interaction

- `t3 ci fetch-failed-tests` — extract failed test node IDs from CI.
- `t3 ci fetch-errors` — extract error logs from CI.
- Run failed tests locally to reproduce before fixing.

### CI Pipeline Monitoring

- Watch it OFF the foreground, by one of the three sanctioned shapes — a `Monitor` armed on `glab ci status`, a `Task` sub-agent dispatched to watch and report, or that watch as one `Bash` call with `run_in_background: true`, where your tool list has them; a dispatched one-shot run without them waits inline. Canonical statement: `/t3:ship` § 6 "Monitor Pipeline"; the rule is [`../rules/SKILL.md`](../rules/SKILL.md) § "Background Long Operations (Non-Negotiable)".
- Costs no tokens while waiting, and leaves the session free to read new input.

**Not-green == red (Non-Negotiable).** A pipeline is only OK when every required job is `success`. Treat any non-`success` job as a failure to fix, re-trigger, and confirm green: `failed`/`error`, `canceled`, `skipped`, `manual` (not run), `blocked`, a failing `allow_failure: true` job, or any gray/unknown state. `allow_failure: true` keeps the *pipeline* green but the *job* still failed — investigate it, do not skip it. Never declare CI passing, and never end a monitoring loop, while any job is non-green; a still-running/pending job is not yet terminal — wait, then re-apply. Canonical statement: `/t3:ship` § 6 "Not-green == red"; the loop's PR scanner (`teatree.loop.scanners.own_mr_pipeline.needs_attention`) reads a fully-`skipped` pipeline as settled and a `manual` one as waiting for a manual action, and dispatches no fix agent for either.

#### Responding to Failed Jobs

A job shows `failed` (or any non-`success` state). Do NOT echo "green"/"passing" — act on it. The canonical next command is:

```bash
t3 ci fetch-failed-tests
```

That extracts the failing node IDs so you can reproduce locally; pair it with `t3 ci fetch-errors` for the logs. An `UNKNOWN` line (exit 1) means the pipeline or its test report could not be read — never that nothing failed. Then reproduce (`t3 <overlay> run tests --failed-first -- <node_id>`), fix the root cause, push, and re-monitor until every job is `success`. Never run a command that asserts the pipeline is green (e.g. `echo "CI passing"`) while any job is non-green.

### Docker Coverage — reproducing a red CI job, never a way to run the suite

The `test (3.13)` check enforces the 93% floor over the combined core shards. Use the coverage lane to reproduce a coverage failure or measure a coverage-sensitive change before CI runs.

```bash
bash dev/test-cov.sh      # the coverage lane CI's floor is measured on
bash dev/test-matrix.sh   # the same suite in Docker across Python 3.13 + 3.14
```

Never hand-roll the `docker run`: the runner pins the image, project environment, cache mounts and version set, so a hand-written invocation drifts from CI in exactly the way the Docker lane exists to catch. If the total is below the CI threshold, add tests before pushing.

### Green Means Root Cause

"Make the pipeline green" means fix the root cause — not skip, xfail, or `pragma: no cover` the test. Urgency means being faster at diagnosing, not cutting corners. A test that fails on the default branch is pre-existing and reported as such, not silenced.

### Fix-Push-Monitor Loop

When CI fails:

1. Fetch failures (`t3 ci fetch-failed-tests`)
2. **Check if the failure is pre-existing** (file never touched by branch): merge in the default branch's fix, never remake it; if it has none → `/t3:ship` § "Isolate Unrelated Fixes"
3. Run failed tests locally to reproduce
4. Fix the issue
5. Push a regular commit (no squash/rebase)
6. Monitor pipeline again
7. Loop until green

## Generate Test Plan for PR

Analyze PR changes and produce a manual test plan. Use when the user says "test plan", "QA", or wants to document what to verify before merging.

### 1. Gather Context

- Read the PR/MR state and description via the `mcp__teatree__gitlab_pr_get` MCP tool (structured JSON; fall back to `glab mr view` when the MCP server isn't connected)
- Read the diff (`git diff main...HEAD` or via the CLI)
- Read any linked ticket/specs for intended behavior

### 2. Structure the Test Plan

```markdown
## Test Plan

### Prerequisites
- [ ] Local environment running (backend + frontend)
- [ ] Logged in as {user_type} (admin/editor/customer)
- [ ] Test data: {what data is needed}

### Test Cases

#### TC1: {Scenario name}
**Steps:**
1. Navigate to {page/URL}
2. {Action}

**Expected:** {What should happen}

### Edge Cases
- [ ] {Edge case}

### Regression Checks
- [ ] {Existing functionality that should still work}
```

**Tailor to change type:**

| Change type | Test focus |
|---|---|
| New UI field/component | Visibility, data binding, responsive layout, translations |
| Tooltip/label change | Text content, hover behavior, all affected languages |
| Form validation | Valid input, invalid input, boundary values, error messages |
| API/serializer change | Frontend displays new data, existing data still works |
| Validation rule | Rule triggers correctly, edge cases, existing rules unaffected |
| Customer-specific config | Correct customer sees it, other customers don't |

### 3. Post Test Plan to PR

Post the test plan as a comment on the PR. If a test plan comment already exists, skip posting (don't duplicate).

See your [issue tracker platform reference](../platforms/references/) § "PR Notes" for the posting recipe.

## Evidence, Visual QA, and E2E Debugging

See [`../e2e/SKILL.md`](../e2e/SKILL.md) (`/t3:e2e`) for the full E2E workflow including evidence posting, visual QA gate, browser console debugging, screenshot sanity checks, and store contamination checks.

## Verification Before Claims

**Iron law:** No completion claims without fresh verification evidence.

| Claim | Required evidence |
|---|---|
| "Tests pass" | Test runner output showing green |
| "Lint is clean" | Linter output with zero errors |
| "No regressions" | Diff review + relevant test output |
| "Services are running" | HTTP checks returning expected status codes (2xx/3xx) |
| "Evidence posted" | HTTP 200 from API + note/comment ID in output |
| "PR updated" | Confirmed via API response, not just "script ran" |
