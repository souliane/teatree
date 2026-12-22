# A Hook-Opened PR and Its Ticket's Ledger

Mechanics for [`../SKILL.md`](../SKILL.md) § 4a1.

## How one missing row loses the PR

The no-orphan pre-push hook runs `t3 <overlay> pr ensure-pr` with no ticket handle, and `teatree.loop.scanners.pending_pr.PendingPrDrainScanner` re-runs the same path for a deferred first push. Both resolve the owning ticket through `teatree.core.management.commands._ensure_pr._ticket_for_branch` alone, which asks `teatree.core.worktree.branch_owner.ticket_owning_pr_branch` for the one live author ticket whose `Worktree` row sits on the branch in the pushed repo. A checkout made by a bare `git worktree add` has no row, so the PR opens and nothing records it:

- No `PullRequest` row is written, so `mcp__teatree__pr_for_ticket` is empty.
- `teatree.core.models.ticket_introspection.TicketIntrospectionModel.has_shippable_diff` finds no worktree row holding work (commits ahead, or uncommitted changes to tracked files). The review step records a shipping hold; the settlement sweep keeps a rowless ticket held while it checks the workspace and forge.
- `teatree.core.merge.ticket_resolution.resolve_gated_ticket` finds no ledger row and no `MergeClear`, so the reviewer's brief carries no rubric and the rubric done-gate never binds the merge.
- The hook writes its placeholder body before any ticket is known, so it carries no `Tracks <issue>` line. Unless the commit message itself has a closing keyword, `src/teatree/loop/manual_pr_reconcile.py` cannot attach the PR through the body; it attaches it through the head branch (see Heal).

A pull request opened that way merges with its rubric out of the merge gate's reach.

## The Hook Runs the Installed `t3`

The `PullRequest` ledger row, the `PendingPullRequest` obligation and the ticket's `extra` must land in the control DB the merge gates read, which `FACTORY_CONTROL_DB_URL` names in the worker only. A checkout's own editable install is given no such URL, so a hook that runs the checkout's code finds no control database: `ensure-pr` skips and records nothing, no ledger row binds the ticket, the reviewer's brief carries no rubric and the critic and anti-vacuity gates never bind.

`scripts/hooks/ensure-pr-installed-t3.sh` runs `t3 <overlay> pr ensure-pr --repo <toplevel>` with every `PATH` entry under the checkout removed, so the `t3` it finds is the installed one (the host launcher dispatches it into the worker). It acts only when `PRE_COMMIT_REMOTE_BRANCH` is `refs/heads/*`. The prek manual stage and `t3 tool verify-gates` leave that variable unset, and tag and claim pushes name other refs, so none of them writes an obligation.

- The wrapper exits 0 with a warning that prints `t3 <overlay> pr ensure-pr --repo <abs> --branch <branch>` when `t3` exits `69`, `75`, `126`, `127` or `137`: the host launcher returns `69` when this venue cannot run `t3` (checkout outside every translatable root, Docker unreachable, stack never built, secret store wedged) and `75` for a stack mid-update; a shell returns `126` for a `t3` that is not executable and `127` for no installed `t3`; `137` is a `t3` that was killed or ran out of memory. A broken deployed image therefore never blocks the push of its own fix: fix the image or stack, then run the printed command, which is the only thing that opens the PR. The hook is `verbose: true` because prek hides a passing hook's output otherwise. Any other exit code fails the push, and `SKIP=ensure-pr` skips the hook for that one push.
- A ship push (`mcp__teatree__pr_create`, `t3 <overlay> pr create`, the loop's ship) sets `FACTORY_SHIP_PUSH` (`teatree.core.forge_push.SHIP_PUSH_ENV`, passed as `push_branch(ship_opens_pr=True)`), and the wrapper then exits 0 without calling `t3`. The ship opens the PR itself right after the push, so the hook has nothing to open. A PR-open that fails after the push is the ship's own failure result, and the ship's retry opens it; no obligation row covers that branch.
- `ensure-pr` with no control database in reach, which only a checkout's own `uv run` meets, returns a `skipped` result naming the unreachable database and writes nothing. `ensure-pr` is in `soft_refusal_commands`, so a refusal still exits 0 and never blocks the push.

Not covered:

- `--repo` carries the checkout's host path and the host launcher translates only the working directory. On a host whose paths differ from the container's, `ensure-pr` returns an `error` and exits 0, so no PR opens. The box has path identity.
- Detached-HEAD pushes to a missing local branch: the classifier returns "branch ref is missing".
- `t3 fast-push` opens a PR only when none is open, with the composer's text, and records no ledger row.
- Tag-first multi-ref pushes: prek inspects only the first ref and skips the branch.
- A branch whose `.pre-commit-config.yaml` still carries the `uv run` entry keeps the no-control-database behaviour until it merges `main`.
- A push that is not a ship push still waits when another session holds a row lock the obligation write needs: the write retries a transient lock error up to five times, each attempt waiting at most the 10 s `lock_timeout`, then the push fails. `SKIP=ensure-pr` skips the hook for that push, and `t3 <overlay> pr ensure-pr --repo <abs> --branch <branch>` opens the PR afterwards.
- The `t3` call has no deadline, so a wedged call holds the push. The wrapper sets none because macOS has no `timeout`.

## Prevent

- Create the checkout with `t3 <overlay> workspace ticket <issue-url>`, which writes the `Worktree` row.
- For a checkout made any other way, run `t3 <overlay> workspace ticket <issue-url> --adopt` inside it before the first push. On a detached HEAD, pass `--adopt-branch <branch>` instead.
- Pass the ticket's exact `issue_url`, as `mcp__teatree__ticket_get` shows it, including any `#dream-batch=` fragment. `teatree.utils.url_slug.repo_namespaced_key` keeps the fragment in the ticket key, so the bare issue URL binds a different ticket.

## Side Effect: a One-Hour Delivery Lease

Every `workspace ticket` call claims its ticket for an external owner, `--adopt` included, even when the checkout already has its row. `teatree.core.management.commands._workspace.ticket_intake.build_ticket` calls `teatree.core.models.external_delivery.mark_external_delivery`, which sets `extra['external_delivery']` to expire `teatree.core.models.external_delivery.LEASE_SECONDS` (3600 s, one hour) later. While that lease is live:

- `teatree.core.models.task.Task.dispatchable_q` excludes every task on the ticket, so the loop dispatches none of its testing, reviewing or shipping tasks.
- `teatree.loop.scanners.pr_sweep_review_gate.arm_cold_review` arms no review for the ticket's PR.
- Each `mcp__teatree__ticket_transition` (`t3 <overlay> ticket transition`), and each recorded plan, renews it for another hour. No command releases it early; it lapses on its TTL.

So a loop-dispatched coder or tester reads `mcp__teatree__worktree_status <ticket>` before running `--adopt`. A worktree listed on the branch means the row exists and `--adopt` is not needed. An agent that does run `--adopt` says in its result that the ticket's next task waits up to an hour.

## Verify

A shipping retry checks the recorded request on the forge. An open request belongs to the branch until it closes or merges. New commits after that go through the ordinary review and opening checks. If the forge cannot read a previously confirmed request, the retry waits before pushing or opening another.

After the push that opens the PR, `mcp__teatree__pr_for_ticket <ticket>` lists its URL. An empty list means nothing was recorded, so heal it before the reviewing phase ends.

## Heal

The reconciler heals the ledger by itself once a live ticket has a `Worktree` on the PR's head branch: on a later tick `teatree.loop.manual_pr_reconcile` records the row through `ticket_owning_pr_branch`, whatever the PR body says. A catch-all `auto:` ticket, a closed ticket, a reviewer-role ticket, another repo's row or two live tickets on one branch never own a PR. The reconciler takes only an MR the owner wrote as a ticket of its own (`teatree.loop.own_mr_adoption`), and never while a live ticket works on its branch, so a PR the factory's bot opened waits for this heal and never gets a second ticket. Until a row exists, `pr_sweep` refuses to merge an own PR on a verdict alone and DMs the owner once (`no_owning_ticket`), naming `worktree adopt` and `ticket clear`.

When it has not, heal by hand:

1. Run the `--adopt` command inside the checkout. The next review then sees the worktree's commits and schedules shipping. The adopt also stamps the delivery lease above, so that review waits up to an hour.
2. Re-running `t3 <overlay> pr ensure-pr` does not heal it. On a branch with an open PR, `teatree.core.management.commands._ensure_pr.skip_for_classified` returns the "open PR exists" skip and records nothing.
3. If the push printed the hook's `ensure-pr skipped` warning, run the command it prints from a checkout under a mounted root. Nothing opens the PR until then.
4. If the list is still empty, or the ticket is already ignored or merged, ask the owner, naming the PR and the ticket, unless a recorded owner grant covers the ticket (`mcp__teatree__grant_list`), which is followed without a question. Never report the work delivered.

## A branch with no local checkout

`t3 <overlay> pr ensure-remote-pr --project <forge-url-or-gitlab-path> --branch <branch> --title "<title>"` opens the PR for a branch that exists on the forge only. Nothing local is read: the open-PR check and the branch check are asked of the forge, the description comes from stdin with `--description-file - < body.md` (it works through a remote `t3`; any other value is refused, so no file on the worker is read), `--draft` opens it as a draft, and the title and description go through the overlay's `validate_pr`. An open PR for the branch is returned, never duplicated, and the result's `waiting_for` names the approvals still owed and who may give them (never the author). The credential is the one the project declares for its author, as on the local route; where the factory bot cannot open a merge request, an overlay may route it through its own writer, and a create it withholds comes back as the `error`. A run pod is refused this verb and opens its PR with the gated `mcp__teatree__pr_create` tool.
