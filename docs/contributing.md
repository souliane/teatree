# Changing teatree

teatree is archived: this repository takes no issues and no pull requests. This page is for a fork of your own, from a
clone to a tested change. The rules the code was written by are in
[`AGENTS.md`](https://github.com/souliane/teatree/blob/main/AGENTS.md), for people and agents alike; the code quality bar
is in [`CLAUDE.md`](https://github.com/souliane/teatree/blob/main/CLAUDE.md#code-quality-standard).

## Where things are

| Folder | What it holds |
|---|---|
| `src/teatree/core` | the models, the ticket lifecycle, the gates and the management commands |
| `src/teatree/loop`, `src/teatree/loops` | the worker's timers: what they observe and which work they create |
| `src/teatree/agents` | starting an agent, its brief, its tools and the check of what it returns |
| `src/teatree/backends` | GitHub, GitLab, Slack and the other services behind typed interfaces |
| `src/teatree/dash` | the dashboard |
| `skills`, `agents`, `hooks` | what an agent reads, the roles, and the hooks that check a tool call |
| `deploy` | the container image and the Kubernetes manifests |
| `tests`, `e2e`, `evals` | tests of the code, browser tests, and tests of what an agent does |

The [package map](generated/package-map.md) lists every package.

## Local setup

Fork the repository on GitHub, then:

```bash
git clone https://github.com/<you>/teatree && cd teatree
uv sync
```

## Day-to-day commands

```bash
bash dev/test-affected.sh     # the diff-scoped lane, the local default (`--full` for the whole suite)
bash dev/test-cov.sh          # coverage lane: --cov --doctest-modules, 93% floor
uv run ruff check             # lint
uv run ruff format            # format
uv run prek run --all-files   # all pre-commit hooks
```

The first command picks the tests your diff affects. It falls back to the whole suite when it can't tell, for example
after a change to a migration, a `conftest.py` or the test settings. CI runs everything for a code change.

Every suite runs on PostgreSQL: `FACTORY_TEST_DB_URL` names the server, and each pytest worker creates its own test
database beside the one it names. The compose `tests` profile sets it to its own `postgres` service; on a host, point
it at any PostgreSQL server from 14 up (`tests/pg_engine` lowers Django's floor for tests only).

The workflows in `.github/workflows` run in a fork once you enable Actions there, on GitHub-hosted machines. A private
copy can name a runner of its own in the repository variable `CI_RUNNER`
(`gh variable set CI_RUNNER --body <label>`); a public repository ignores it. The runner needs what a hosted machine has:
Docker, which starts the test database and builds the test image, `sudo` with apt, `git`, `jq` and Node, and about
4 CPUs and 8 GB per job.

## The admin on a laptop

`dev/docker-compose.yml` is for local development only. Its `admin` profile serves the admin and the dashboard on
http://localhost:8000/ from the test image, with its control database on the compose `postgres` service, kept in a
named volume:

```bash
docker compose -f dev/docker-compose.yml --profile admin up admin
```

It prints the sign-in link. It has no worker: the worker and its loops run only on Kubernetes, and an instance is
deployed as [deploy.md](deploy.md) describes.

## Documentation

The pages under `docs/` describe the code as it is; the [source map](docs-map.toml) connects each page with the code it
covers. Run
`uv run python scripts/hooks/check_docs.py` before committing: it checks links, anchors,
cited paths, symbols, settings keys and `t3` commands against the tree.

The pages under `docs/generated/` and `docs/dependency-graph.md` are written by the
generator hooks in `.pre-commit-config.yaml` from the code they describe; edit the code, never
the page. A commit that changes a source regenerates and stages its page, and the drift checks
refuse a stale one. `uv run prek run --all-files` regenerates them all, for example after a merge.

## Using teatree's gates in another repository

`.pre-commit-hooks.yaml` offers the portable gates (module health, no silent skip, broad except,
test shape, test-path mirror, the worktree-first commit guard and the stray PR body check) to any
repository: pin a commit of `https://github.com/souliane/teatree`, or of your fork, as a hook source and name the ids.
Each runs `t3 hook run <name>`; `t3 hook list` prints the names. The commit you pin gets no updates.

## Building the site locally

```bash
uv sync --group docs
uv run mkdocs serve           # live preview on http://127.0.0.1:8000
uv run mkdocs build --strict  # strict static build
```

The workflow `docs.yml` builds the site on every pull request and publishes it from `main`, in a fork once its Pages are
set to GitHub Actions.

## What a change looked like

These habits kept the tree consistent, and the checks still expect the first two:

1. One change is one pull request, with its tests and its documentation.
2. The commit subject is a [Conventional Commit](https://www.conventionalcommits.org), for example
   `fix(worker): release a claim when its run is cancelled`.
3. Somebody who didn't write the change reviews it.
