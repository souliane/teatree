# Measure on the merge result

The three-dot guidance above covers the **diff axis** — what the branch introduced. It says nothing about the **runtime axis** — which tree you import, run, and measure on. A reviewer can diff three-dot correctly and still take every runtime measurement against the branch checkout, which reports what `main` did to a file since the branch was cut. That is how a docs-only PR (zero `src/` files changed) was blocked by a confident, high-severity `src/` finding about code it does not touch, whose every prescription was already on `main` — applying them would have turned an `rc=0` merge into a conflict. A stale finding is not inert.

It extracts the merge result to a **plain directory** and git-inits it with the source clone's real `origin` URL. Do not hand-roll it; each of the obvious hand-rolled shortcuts has produced a confident, reproducible, wrong answer on this repo:

1. **Never a git worktree.** `resolve_data_dir` (`src/teatree/paths.py`) auto-isolates a worktree onto a per-worktree data dir, so the probe measures different state than the one under discussion.
2. **Never a bare `git archive` extract.** A tree with no `.git` breaks every test that shells out to git.
3. **Never a clone whose `origin` is a local path.** `resolved_repo_slug` (`src/teatree/core/merge/pr_slug_resolution.py`) returns `""` for an unresolvable origin, silently defeating every repo-scoped match downstream — a test then fails on the branch and passes on `main` for reasons that have nothing to do with the diff.

**Before filing a finding whose evidence is a difference between two trees, enumerate what differs between them besides the diff.** Origin URL, presence of `.git`, working directory, data dir, installed venv, and ambient credentials have each produced a false result here. "Fails on the branch, passes on main" is a claim about a *difference*; the diff is only one candidate for it.
