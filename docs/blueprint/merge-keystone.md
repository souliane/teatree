# How merge authorization binds to a change

A review is about a particular change. A merge acts on the forge's current
head. The factory connects those two moments with a durable clearance record and
rechecks its preconditions at execution time.

## From review to external action

```mermaid
flowchart LR
    Review[Independent review at a head] --> Clear[Issue durable clearance]
    Clear --> Recheck[Read current head and checks]
    Recheck --> Authority[Verify identity and required authority]
    Authority --> Bound[Merge with expected head]
    Bound --> Audit[Record and confirm outcome]
```

`src/teatree/core/models/merge_clear.py::MergeClear` stores the clearance;
`src/teatree/core/models/merge_audit.py::MergeAudit` records the execution.
The request names the reviewed revision and reviewer identity. A later push
cannot silently inherit clearance for a different change.

`src/teatree/core/merge/execution.py::assert_merge_preconditions` reads the live
conditions before the action. The execution path checks draft state, required
checks, review evidence and the authorization associated with the clearance.
`src/teatree/core/merge/execution.py::execute_bound_merge` passes the expected
head to the forge operation and records its result. The conditions an instance adds
before that (CI evidence, the end-to-end run a change owes, reviews) are in
`teatree.merge_gates`.

## Authority is separate from evidence

A correct revision is not sufficient authority to merge it. The merge path also
checks who issued the clearance and whether the change touches protected
substrate. That classification includes the merge mechanism, the safety and
merge gates, the merge critic, the approvals, the forge writer and its
identities, the operator registry, what a run's pod, session, tools and git may
do, configuration, migrations and architecture/governance surfaces. Workflow,
action, deploy and hook-script paths count only for the repository that owns
them. The exact lists are the prefix constants beside
`src/teatree/core/models/merge_clear.py::diff_paths_are_substrate`.

A recorded owner authorization or configured standing delegation satisfies the
corresponding substrate requirement. These are explicit inputs to the checked
path, not an assumption inferred from a reviewer's wording.

## Reconciliation after interruption

An external merge can succeed while the local acknowledgement fails. The
execution code checks whether the expected change is already merged before
repeating the irreversible action, and runs the remaining reconciliation for
that observed result. It does not treat every transport error as proof that
nothing happened.

Recording a successful merge does not necessarily settle its ticket. A verified
remainder keeps the ticket unsettled and preserves the landed merge facts;
paused dispatch can retain that remainder without creating a planning task.
`src/teatree/core/merge/partial_merge.py::blocks_settlement` owns that decision.
See the [partial-merge contract](lifecycle-fsm.md#detail-57c9b4becac6).

A merge a person made on the forge records itself. `ForgeMerge` (`src/teatree/core/merge/forge_merge_record.py`) is the one
writer of a ticket's `forge_merge_evidence`: the request (with its forge host), the commit it landed at and, when the forge reports
them, who merged it (`PrMergeState.merger_at`) and when; the other merges of the same poll are kept with it under `also_merged`.
"The same merge request" is decided in one place, `PrRef.same_pr` (`src/teatree/utils/pr_ref.py`): number, project, forge kind
and host (read by `git_remote.normalized_host`: lower case, no `www.`, no port), a blank one on either side proving nothing.
A forge row is read as its request from its own address
(`forge_merged_lookup.request_ref`), so the sweep and the push's merged-away check (`started_tickets/merged_branch.py`) compare
the same thing. When a started ticket's checkout tip is the head of a merge request the forge
reports merged, the started-ticket sweep (`src/teatree/started_tickets/drain.py::settle_merged`) records every such merge of the
poll and settles the ticket through `settle_merged_or_closed`, the merge webhook's own path: no push is owed and no card is raised.
A request the ticket records is marked merged on its own host, and a merge that leaves an item of the issue open holds the ticket as
that path does. A request a person opened, which the ticket records no row for, is the request its work rides in (`carry`, rule H's
settlement), and the issue hold is read from that request (`MergeReads.read(riding=...)`): an item it leaves open holds the
ticket as a recorded request's would. A person's merge is not an unaudited merge: the alert covers only a merge the factory itself
sent (its forge-write ledger, `ForgeWrite.objects.merge_sent`, which holds a merge sent in process and one the forge writer sent
for it, an unanswered one included, or a merge of a request it delivers that the forge credits to one of its own logins
other than the owner's), however the request was opened, and the settlement itself raises no owner card. A voided merge, or a request another
ticket owns, records nothing, and the outcome says why. A landed push whose request merged
since is marked handled only after that settlement returns, so an interrupted settlement is taken up again by the next sweep.
A landed push can reopen a ticket still in the review it finished in. The sweep checks for a later ticket state
transition before selecting the push and again under the ticket lock after reading the forge. A same-state observation
leaves the push eligible. A later review request keeps its progress even if the merge request head is unavailable.

A merge made by hand is entered, not repeated. `t3 <overlay> ticket record-hand-merge <ticket> <mr-url> --merged-sha <sha> --by <handle>`
(`src/teatree/core/management/commands/_hand_merge_record_commands.py`) reads the forge, refuses unless the request is merged at that
sha and belongs to the ticket, asks the overlay's `hand_merge_record` hook for the write record, then marks the request's row merged,
stores a `hand_session` audit in the ticket's `forge_merge_evidence` (merged into evidence that names this same request, so a `merged_by` it already names survives; evidence naming another request is replaced whole; the forge's merger
login is added only when `--merged-sha` is the merge or squash commit the forge reports, `PrMergeState.merger_at`, the rule the retro writer uses; a GitLab head-sha stand-in adds none) and settles the ticket through the merge webhook's own path. It never merges. `t3 teatree admin_approve <mr-url> --sha <full sha> --admin <handle>` (`src/teatree/approvals/admin_approval.py`) is the hand
session's approve: it refuses before any write unless the sha is the live head, then runs the scanner's `OperatorIdentity.approve`
inside `claim_publish_audit`, so the forge call carries the sha and one `OnBehalfAudit` row is left.

This design costs additional reads and durable receipts. It keeps the important
questions distinct: what was reviewed, what is currently on the forge, who may
authorize the action and what the action actually changed.

## Reference detail

## Own merge requests waiting to land

The follow-up scan names the gate holding each open own merge request, including requests without a ticket. It attaches the head SHA from live detail or the listing and records owner start holds. A failed pipeline hold lists the failed tests the forge reported and the latest pipeline state on the project's default branch. For a stacked change, the default branch can differ from the merge target. Each hold reads the jobs and test report for the exact pipeline the merge gate judged and refreshes the default branch pipeline. A partial report includes the available test names and the read error. An unreadable default branch or pipeline is shown as unknown.

The first observation of an approved green head held at a gate starts its wait, including time on a merge train. Unreadable observations and listing-only heads preserve that onset. The train can cancel changed merge text when approval evidence is unreadable. At 48 hours the wait enters operational health and `t3 doctor check` reports the request, its age and the latest reason, even when no CLEAR was issued. A successful merge, a confirmed external closure or a return to draft clears the finding.

A grouped review request distinguishes disabled project CI or an absent CI configuration with Auto DevOps off (`ci_not_configured`) from a head awaiting its first pipeline (`ci_not_created`). The missing-pipeline check requires an explicit null at the observed head. A missing configuration file counts only after the source project confirms its CI settings and the commit. Unverified evidence yields `ci_unknown`. All three states hold the group for review.
