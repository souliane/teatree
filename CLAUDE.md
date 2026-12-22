# teatree for Claude Code

@AGENTS.md

The line above loads the rules for every contributor. This file adds the code quality bar and how to run things.

## Code quality standard

- **Types.** Every function is annotated (`list[str]`, `str | None`). No `Any`, except at the edge of an untyped library.
- **Composition over mixins.** Split a large class into parts it uses. A module-level function is fine when a class adds
  nothing. The exception is a class that a framework or its callers need as one flat surface: `Ticket` is assembled from
  eight abstract Django models, one per concern, and the settings, the overlay and the larger management commands are
  built from bases the same way.
- **Comments: one line, or none.** Names and structure carry the meaning. A comment gives a reason the code can't show;
  a longer one is for a threat model, a protocol quirk or a measured constant. History goes in the commit message.
- **Django's own style.** Managers hold query logic, models hold instance behaviour, views coordinate.
- **Tests mirror `src/`** and describe behaviour. Prefer the Django test client, `call_command` and real `git` under
  `tmp_path`; unit tests are for pure logic; mock only the network, the clock and other people's programs. See the
  [Test-Writing Doctrine](docs/blueprint/agent-guide-testing.md#test-writing-doctrine).
- **A module over the size cap may only shrink.** Move a cohesive part to a sibling in the same change
  ([module health](docs/module-health.md)).
- **No suppressed lint rule, lowered threshold or workaround without the reviewer's agreement.** Write the options and
  the choice in the commit message.
- **Documentation follows the code in the same change**: docs, skills, the blueprint, diagrams and generated pages. They
  describe what is, never what used to be. A renamed setting or command is updated everywhere it is named.

## Architecture

teatree is the Django project (`teatree.settings`). One code base serves every instance; instances differ in their
database settings and in the skill repositories they install, and code never branches on a customer. The factory image
is built from this tree with `uv sync`. A person's machine needs only the plugin; a clone for development needs only
`uv sync` ([contributing](docs/contributing.md)).

## Running things

```bash
bash dev/test-affected.sh        # the tests the diff affects (`--full` for the whole suite)
bash dev/test-cov.sh             # coverage lane: --cov --doctest-modules, 93% floor (CI)
bash dev/test-shuffle.sh         # order-dependence lane, in random order
uv run ruff check                # lint
uv run ruff format               # format
uv run prek run                  # the commit hooks
t3 tool affected-tests           # which tests the diff selects, and why
t3 tool push-gate                # what the push gate would run for the diff
```

Every suite runs on PostgreSQL: `FACTORY_TEST_DB_URL` names the server ([contributing](docs/contributing.md)).

Before pushing a change to `src/`, run `bash dev/test-affected.sh`, `uv run prek run` and
`uv run python manage.py makemigrations --check --dry-run`. When the selector reports FULL, run the changed test files.
CI runs the whole tree: its required `test (3.13)` check combines the shards and enforces 93% branch coverage, so the
full suite never gates a push. Run the lanes through their scripts, because a pipe hides a failing exit code.
