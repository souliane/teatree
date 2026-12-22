# Development and testing

## Development commands

For the diff-scoped lane (`bash dev/test-affected.sh`), coverage, lint and push checks, follow [Running things](https://github.com/souliane/teatree/blob/main/CLAUDE.md#running-things).

```bash
uv sync                          # install the project
uv run pytest tests/<file>.py    # one test file
uv run prek run --all-files      # the full local gate, the one hook set (.pre-commit-config.yaml)
t3 tool verify-gates --expect-sha <head>  # the CI-parity gate set, refusing any tree that is not that head
uv run manage.py <cmd>           # Django management, teatree.settings
```

`bash dev/test-fast.sh` (whole host suite) and `bash dev/test-matrix.sh` (Docker, Python 3.13 and 3.14; for changes to `dev/Dockerfile.test`,
`uv.lock` or system dependencies) are declared opt-in exceptions. CI deals the core suite over the `pytest-core` shards
(`scripts/ci/assign_shards.py`, balanced by `dev/test_durations.json`). The one ruff configuration is the root `pyproject.toml`.

### Quality gates and conventions

- **>=93% test coverage**, enforced by pytest-cov (`fail_under = 93`). `[tool.coverage.run] source` is `src/teatree` only, so `hooks/scripts/*.py` is outside the gate: measure changed hook lines with a one-off rcfile.
- **Ruff** with ALL rules enabled and each ignore justified in `pyproject.toml`; **ty** with `error-on-warning = true`; **tach** for dependency boundaries; **prek** runs them on commit.
- Python 3.13+. Use `X | Y` unions, not `Optional`; `from __future__ import annotations` is banned; no docstrings on classes and methods by policy (D1xx disabled).
- Management commands use `django-typer`, not `BaseCommand`.
- Git author is whatever `git config user.name` / `user.email` is set to. Never add `Co-Authored-By` trailers to commits.

## A project's own test harness is not the way in

A project checkout's tests run through `t3 teatree run tests`, never through the project's own compose test harness: checkouts sharing a directory name can share its databases, and a stack started that way can be one no
reaper reclaims. If `t3 teatree run tests` fails, fix `t3` (`/t3:workspace` § "Fix the CLI, Never Work Around It").

Why, how stacks are stopped and reclaimed, and how to audit and clean them: [docs/local-stacks.md](../local-stacks.md).

## Test-Writing Doctrine

New tests lean **integration / E2E / functional** and mirror the `src/` module path; unit tests are reserved for pure logic. Preferred patterns, in order:

1. The **Django test client** for views and URL endpoints.
2. **`call_command("name", ...)`** for management commands.
3. **`subprocess.run(["t3", ...])`** (marked `@pytest.mark.integration`) when the bug only surfaces through the real entry point.
4. **Real filesystem and real `git` under `tmp_path`** for anything that provisions worktrees, writes env files or runs `git worktree add`; no mocking `Path`, `subprocess` or git output. Run those subprocesses with a `GIT_*`-stripped env: under the inline pre-commit `pytest` hook the outer `git commit` exports `GIT_DIR`/`GIT_INDEX_FILE`/`GIT_WORK_TREE`, which hijack the tmp-repo calls so the test mutates the real repo. <!-- local-verification: cited-not-prescribed — names the hook's own pytest invocation, prescribes nothing -->
5. **The real Django ORM** against the test DB: factories or `Model.objects.create(...)`, never mocked querysets.

A unit test is justified for branch-heavy pure logic (parsers, formatters, branch-name builders, validators), error paths needing malformed input, and functions whose only effect is the return value. **Mock only unstoppable externals:**
network calls to GitLab, Slack or Sentry, the clock (`time_machine`), third-party subprocesses; never teatree code, Django models, paths inside `tmp_path`, or `git`. Something annoying to set up is a design signal.

**Review gate:** new tests that are mostly `Mock()`, `patch()` or assertions on `mock.call_args` are rejected unless the MR description explains why a higher-level test could not cover the behaviour. Rebalancing never lowers coverage.

## Code quality

Follow the [code quality standard](https://github.com/souliane/teatree/blob/main/CLAUDE.md#code-quality-standard), including its rule for comments.

- **One rule, one place.** Every business rule lives in one module or table; if a fix needs the same edit in a second file, merge the two first (`skills/review/SKILL.md` § "The One-Place Test — Count the Files"). Factorization and nits are
  written once in `skills/rules/RULES.md` Rule 6.
- **One quality decision.** A new quality check is a sub-check of the quality decision, returning a finding; never a new gate, hook, refusal or CI job. Identity, secrets, force-push, deleting unpushed work and production systems stay fixed
  code outside the decision, never judged by a model.
- **Concise.** Everything authored (comments, commit and PR bodies, reviews, Slack) is bullets and straight to the point; brevity never drops detail that changes the meaning.

## Change review

### Retiring/renaming a symbol: grep the FULL consumer set (Non-Negotiable)

Before claiming "no stale references", grep beyond the defining handler or model: (1) CLI help, docstrings and Typer `help=` strings; (2) committed generated artifacts (`src/teatree/config/defaults.toml`,
`src/teatree/hooks/curl_options.json`; regenerate, never hand-edit); (3) snapshot and registry-serialization code that may read a now-unwritten field; (4) test fixtures still writing the retired shape. A completeness claim without this grep
is false.

### Reused-ticket attestation: the gate-pass is NOT the guarantee (Non-Negotiable)

`t3 teatree workspace ticket <url>` is idempotent on `issue_url`, and `Ticket.aggregate_phase_records()` unions `visited_phases` across the ticket's sessions. `Ticket.reopen()` retires them; `lifecycle clear-ledger --confirm` is the
operator equivalent when a reuse path bypasses it. The guarantee stays: **(a) an independent cold review of THIS workstream's exact diff by a freshly spawned reviewer sub-agent, (b) coordinator verification, (c) an explicit per-workstream
coordinator CLEAR** recorded as the receipt. Never chain attest, pr-create and merge on a pre-review gate-pass; stop for review at pr-create.

## Things That Catch People

- **Every `t3` invocation is a Django boot** costing seconds. Find a command with the MCP `command_search` read rather than polling `t3 --help`, and weigh the boot before putting `t3` in a loop.
- `DJANGO_SETTINGS_MODULE` is stripped when running `managepy()`; tests run from another repo's directory can leak it in, so pass `--ds=tests.django_settings` or unset it. Never hardcode ports (`teatree.utils.ports` locks them).
- **Submodule shadowing:** re-exporting a same-named submodule's function in `cli/__init__.py` replaces the submodule attribute; use `import teatree.cli.agent as _agent` and reference `_agent.agent`.
- `stop`, `down` and `teardown` keep different things: [docs/local-stacks.md](../local-stacks.md).
