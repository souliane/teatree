# The review loop

The default overlay adds follow-up scanners to the loop for the owner's own merge requests
(`src/teatree/seam_default/followup_jobs.py`). This page says when they merge and what they need configured.

Where they work comes from the instance's `repos` setting, one row read through `seam_default/repos.py`; nothing is
declared as shipped. The loop merges in repositories with the `write_as_bot` action and in the repositories
marked `owner_merge` (`merge_gates/own_mr_scope.py`); those are the **product** repositories below. A repository marked
`merge_train` is left out of that scope, but the bot's merge requests there are still listed, so each is refused in
words.

## Merging an owner merge request

The loop merges an owner merge request in a product repository once a colleague approved it after its latest push, no
thread is open, the required checks are green and the merge guardrails allow it
(`src/teatree/merge_gates/own_mr_merge.py`). It merges through `ticket clear`, naming the approving colleague as the
reviewer.

A merge request the factory bot wrote in a product repository is merged under the same conditions; the forge writer
sends the merge as the configured operator account after its own check of the live head. A factory merge request gets
its cold review while its checks still run. Until the conditions hold, the scan reports `factory_followup.waiting` and
names the missing one. A merge request a person wrote is left alone.

With merge trains, a merge request of the factory's own repository joins the train instead of merging
(`factory_followup.train_joined`; the CLEAR stays live and the board settles the ticket once the train lands it), and
the scan leaves it alone while it rides (`factory_followup.on_train`). The join refuses a title or description that
changed after the merge-message scan. Right after its own join the factory reads the merge request's own train car,
up to three times within twenty seconds, and records it, one record per merge request. A join that finds a car already
riding records nothing: that car is a person's. When the car could not be read before the join, or no read after it
names the car, the record keeps the car as unknown, a warning is logged, the join does not say it lands, and the
`own_train_car_unknown` health row is raised; while that merge request stays armed at the joined head the scan reports
`factory_followup.train_car_unknown` instead of `on_train` and stops its own merge path there, taking no car off, and a
title or description changed under that car is told to the owner as for any car the factory does not know. The row
clears when a later join names its car or when the merge request is merged or closed. It takes a car off the train only
while the live car is that recorded one: when its title or description changes while it
rides (`factory_followup.train_left`, judged again), or when the e2e gate holds it. A merge or train entry a person
armed, a re-arm at the same head included, is never cancelled; when the e2e gate holds it, the factory refuses its own
thread resolve on that merge request and the owner is told. On GitHub a pull request whose base branch has a merge
queue joins it the same way, and the PR sweep checks the factory's own entry first on every pass: when its title or
description changed after the join, the entry leaves the queue before any other check reads the pull request, an
entry the factory did not create stays while the owner is told once, and while the factory's own entry is unknown the
sweep holds the pull request in the queue with the same unknown-car sentence and health row. A train pipeline that fails at its head, or a conflict with the
target (even on an approved head), starts one fix round that merges the target branch in
(`factory_followup.train_dropped`). A product repository with a merge train keeps
`factory_followup.merge_train_unsupported`: only the factory's own merge requests join a train, and on a personal
instance the owner's own as well, since it merges under the owner's login. Never change a project's merge-train or
merged-results setting to force a merge.

### The one rule for a product merge request

A product merge request merges once GitLab's own approval rules are met and one of these holds:

- Someone GitLab's approvals list at the live head approved it who is not the owner, the merge account, an account
  the factory's token signs in as, the author or a bot account (`counted_approvers_at`). GitLab decides who may
  approve and no registry list is read; while the owner cannot be named, nobody counts.
- The owner's recorded order names exactly this merge request. An order never stands in on a Renovate merge request.
- On a Renovate merge request, the factory's clean review of the live head (`renovate_refusal`, below) instead: no
  approver counts there.

The further conditions of a personal instance's rule are in `docs/blueprint/deployment.md`.

`approvals/colleague_approval.py` is the one home of the rule for the keystone (`approval_rule`, `order_stands_in`).
The worker signs the approvers it counts at the head into the receipt (`counted_approvers`); the writer counts only
those its own read of the live head also shows, less the factory's logins and the account it merges as, and a receipt
that counts nobody merges nothing.

`ticket clear` asks the same rule: it accepts a human reviewer who is the approver the rule counts at the reviewed head
(`counted_approver_at`, through the instance's `approved_at_head` hook), or whose GitLab login (matched ignoring case and
surrounding whitespace) is the handle of an active admin in the operator registry; otherwise the loop reports
`factory_followup.clear_refused`, naming the colleague.

### Merging on the owner's order

The owner can order a product merge request, or the merge requests of a ticket, approved and merged without a
colleague. The order is a recorded grant naming the `product_approval` gate for one merge request; `owner_order`
(`core/owner_order.py`) is its one reader. Without an order the rule above applies, and the owner's GitLab approval alone does
not count. Two things record an order:

- The owner's Slack message the listener records (a direct message to the factory's app, a mention of it, or a reply in a
  thread it follows) that opens with an order to approve or merge and says what (`core/modelkit/merge_order.py`): a
  merge request or ticket link, `!<number>` in a thread, or "merge it" in a thread. "Merge it" and a number cover only
  merge requests open when the owner writes: the one a card is about, else those of the thread's ticket. A ticket link
  covers the merge requests then open for that ticket. A number must match exactly one open merge request of the
  thread's ticket; otherwise nothing is recorded and the factory asks the owner once, by direct message, which one.
- The owner's yes to a card whose recommended option reads `Lets me approve and merge <link>`
  (`--allows-gate product_approval`).

A bare yes or ok, a yes to any other card, a refusal, a question, a condition ("once CI is green"), an order about
anything else, and an order written in an attended Claude Code session record none. A new commit on a covered merge
request leaves it covered.

Under an order nothing asks for a colleague. For a factory-written merge request the forge writer first posts the
owner's approval at the head, which needs a passing cold review of that head (the loop arms one when there is none),
green checks and no open thread. The clearance names the colleague who approved, else that cold reviewer. GitLab's
own approval rules still hold the merge. A merge request a person wrote is not merged by the writer, and the loop merges none in a
project that uses a merge train.

## Merging a Renovate merge request

A merge request is Renovate's when its author is a login listed in `renovate_author_logins` (or a bot the forge
declares) and its branch is under `renovate/`. The list is empty until an admin lists a login, and the scanner finds
them only in the repos it merges in. One takes the path of a factory-written product merge request
(`own_mr_merge.py`) and merges on one rule (`renovate_refusal` in `approvals/colleague_approval.py`), which the
merge-approval gate on every merge path asks too:

1. Red required checks, an unresolved note or a standing HOLD of the cold review at the head start one fix round per
   head on the Renovate branch (`merge_gates/renovate_fix.py`), a task on its `<merge request>#renovate-fix` ticket listing
   every finding: a planning task first when the ticket has no plan, coding tasks after. After `round_bound()` coding
   rounds none starts: the scan reports `factory_followup.renovate_fix_bound` and records one admin card, Keep fixing or
   Smaller steps (the latter fixes only the first finding next). An admin's answer to either restarts the count;
   anything else starts none. Pending checks only wait.
2. With no clean cold review at the head, a review is armed through the lane of every own merge request
   (`factory_followup.review_armed`). The colleague lane refuses a Renovate merge request, so there is no second
   reviewer.
3. After a clean review at the head, the factory approves as the owner through the writer, unless that approval is
   already there, through the same path and writer gates (`OperatorIdentity.approve_product`, `OrderedApproveGates`)
   as an ordered approval, with the standing design as its consent, so it uses no owner grant. The writer refuses the
   approval without the review of the live head.
4. The gates of any product merge request follow (threads, checks, merge guard), then `ticket clear` naming the cold
   reviewer and the writer's merge, which also refuses without the signed review.

The reviewer ticket and `<merge request>#renovate-fix` start with no card, as `StartSource.RENOVATE_LISTING`, each
when its work is first owed; an admin's never on either keeps its work off. The fix ticket owns the merge request in
the pull request ledger, so a clean Renovate merge request has no author ticket and the gates that read a ticket's
plan, rubric and critic evidence (`merge_quality_gate`, `ticket_gates`) demand none until a fix round is pushed.

An approval alone, from anyone, never merges one, and neither does the owner's order. A push (Renovate's rebase or a
fix round) makes every record at the old head stale, so steps 1 to 4 start again. Renovate has no approval rule of its
own: the merge waits only while the project's own approval rules still need an approval at the head.

## Reviewing a merge request the factory authored

A review of an author ticket named by its own open merge request judges only a head its worktree and the forge share
(`src/teatree/merge_gates/merge_request_review_head.py`). It decides at dispatch, inside the held checkout:

- **In sync, or no worktree on disk:** the forge head is reviewed; CI pending counts as reviewable.
- **Clean and behind the forge:** the worktree is fast-forwarded to the forge head, then reviewed.
- **Unpushed commits, tracked uncommitted changes, or diverged:** the review is held and the owner is asked once per
  distinct state, naming the worktree, the commits and the files. Land the work (merge, never rebase, and push) or
  discard it; the held review then starts by itself.
- **CI red:** the review is held; the owner is asked only when the one automatic fix attempt for that head is spent
  and no debugging task is running.
- **Forge or worktree unreadable:** the review is held without a question and retried.

A held task stays pending and is retried every 30 minutes. Untracked scratch files never hold a review.
