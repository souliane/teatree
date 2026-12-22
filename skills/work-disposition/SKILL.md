---
name: work-disposition
description: Use before removing, pruning, sweeping, salvaging, pushing or re-opening any branch, worktree, run pod checkout, scratch clone or stash, and whenever someone asks "is this work lost, landed, or still relevant, and can it be removed?". One read-only verb, `t3 <overlay> work status`, answers with a verdict, a safe_to_remove flag and the evidence behind it, including work that landed through a squash, a grouping (landing) merge request, a rebase or a cherry-pick. Covers the AI investigation for the ambiguous verdicts and how to act on each verdict without losing anything.
eval_exempt: read-only judgment guide over one verb whose verdicts are pinned by tests/teatree_core/work_disposition, tests/teatree_core/management/commands/test_work.py and tests/teatree_agents/test_work_disposition_investigation.py; the destructive steps it routes to belong to the workspace and sweeping-worktrees skills, whose evals grade them
compatibility: Linux or macOS, git, `t3` installed (teatree).
requires:
  - rules
companions:
  - sweeping-worktrees
  - workspace
metadata:
  version: 0.0.1
---

# Work Disposition — Lost, Landed, or Still Relevant?

## The rule

Never decide by hand whether work is on main. `git cherry`, `git branch --merged`,
`merge-base --is-ancestor` and "the MR is closed" each miss a case: a squash rewrites
every sha, a grouping merge request (a landing branch such as `land/factory-...`)
carries several members whose own MRs end up closed, and a member edited by two
members of one landing has no blob of its own on main. Ask the one surface:

```bash
t3 <overlay> work status --branch <b> [--branch <b2> ...] [--path <repo>] [--json]
t3 <overlay> work status --all --path <repo> [--json]      # every local branch
t3 <overlay> work status --path <checkout> [--json]        # whatever a checkout holds
t3 <overlay> work status ... --ask forge --ask db --ask ai # add the AI reading
t3 <overlay> work status ... --ask none                    # git only: never safe
```

Code calls the same thing: `teatree.core.work_disposition.surface.assess(repo, branch)`
(also `assess_branches`, `assess_checkout`). It reads only; it never fetches, so run
`git fetch` first when the answer must be current.

## Verdicts

| Verdict | Meaning | Safe to remove |
|---|---|---|
| `LANDED` | A deterministic proof says the content is on the target | only when `safe_to_remove` is true |
| `SUPERSEDED` | Every changed path reached the target once, and the target changed it since | no |
| `UNPUSHED-RELEVANT` | Uncommitted or untracked files, a stash, or commits on no remote with content not on the target | no |
| `UNPUSHED-STALE` | Same, but the tip is older than 21 days | no |
| `PUSHED-NO-MR` | The tip is on a remote branch, its content is not on the target, no open MR | no |
| `OPEN-MR` | The forge reports an open merge request for the branch | no |
| `LIVE` | An active task works on a worktree row of this branch | no |
| `UNKNOWN` | A probe failed or the signals conflict | no, never |

`safe_to_remove` is true for ONE case only: `LANDED` with one of these proofs, no
uncommitted work, no stash, no active task, no unfinished ticket, and both the forge
and the task store actually asked:

- `tip-is-an-ancestor-of-target`
- `every-patch-is-on-target` (each commit's patch is on the target, no unique merge commit)
- `merging-it-changes-nothing-on-target` (squash, grouping or rebased landing; needs a net change)
- `forge-merged-this-exact-tip`

`no-net-change-against-merge-base` (the commits cancel out) is reported as LANDED but never
safe: the intermediate commits exist nowhere else, the same rule the landed ladder holds.

## What to do with each verdict

- `LANDED` + `safe_to_remove`: the guarded removal verbs may remove it (`worktree teardown`,
  `workspace clean-all`, the reaper). They apply the same proof themselves; you never
  `rm -rf`, `git branch -D` or `git worktree remove` by hand.
- `LANDED` but not safe: read `reasons` (an unfinished ticket, a witness not asked). Fix
  the reason or leave it.
- `SUPERSEDED`: run `--ask ai`, then read `paths_not_on_target` and the reading's
  `not_in_main`. If anything there still matters, salvage it to a fresh branch and MR; if
  the target replaced it on purpose, say so in the ticket and leave the branch to the
  reaper once a deterministic proof appears. Never delete on the AI answer alone.
- `UNPUSHED-RELEVANT`: commit what is uncommitted (a stash included) on its branch, then
  push it and open its MR together (`t3 <overlay> workspace salvage` does both), or fold it
  into a landing branch that has one; never push it only to keep it.
- `UNPUSHED-STALE`: merge it the same way if it still applies. Otherwise it is discarded
  only on the owner's answer to one card, because it exists on no remote
  (`skills/coordinating/SKILL.md`); record the reason in the ticket and remove it through
  the guarded removal commands, never by hand (`skills/rules/RULES.md` Rule 1).
- `PUSHED-NO-MR`: open its MR now, or fold it into a landing branch that has one; a pushed
  branch without a merge request is not a resting state. Do not remove the remote branch
  before its content is merged or discarded on purpose.
- `OPEN-MR` / `LIVE`: leave it alone.
- `UNKNOWN`: fix the probe (missing ref, unrelated history, no fetch), then ask again.

## The AI investigation (ambiguous cases only)

`needs_investigation` is true for `UNKNOWN`, `SUPERSEDED`, partly landed branches,
branches a landing merge names without a proof, and old pushed work. `--ask ai`
sends each such branch to one clean-room turn through the shared one-shot seam, so it
runs on any configured harness. The turn gets the evidence, the branch commits, the
target commits on the same paths since the fork, and the bounded diff of what is not
identical on the target. It answers strict JSON: `verdict`, `confidence`, `evidence`,
`not_in_main`. Answers are cached per (branch tip, target tip).

When you investigate by hand instead (no harness, or a second opinion), do the same,
in this order, and stop at the first conclusive step:

1. `git diff <target>...<branch> -- <paths_not_on_target>`: what the branch adds that
   the target lacks.
2. For each such hunk, look for it on the target by content, not sha:
   `git log -S'<distinctive line>' <target> -- <path>` and `git grep -n '<line>' <target>`.
3. `git log --oneline <merge-base>..<target> -- <path>`: who changed those paths since,
   and whether the change replaced this work on purpose.
4. Merge request membership: the landing MR descriptions (`carries !NNN ...`) and the
   member MR's head sha, read through the forge tools of `/t3:platforms`.

The reading is advisory. It never turns a branch safe to remove; only a deterministic
proof does. "When in doubt, never say LANDED."

## Callers

Every sweep, teardown and reclaim step judges through this surface or through the
landed ladder it shares (`content_landed_source` in
`teatree.core.worktree.branch_landed`): `reap_done_worktrees`, `cleanup_worktree`
(run pod teardown, `worktree teardown`, `workspace clean-all`), the removal proof, the
orphan-checkout pass and the gone-branch prune. A new caller that must decide "may I
remove this?" calls `assess(...)` and reads `safe_to_remove`; it keeps its own guarded
removal code.
