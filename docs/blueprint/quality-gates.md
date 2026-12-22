# How evidence constrains delivery

A development agent can describe a successful result without having produced
one. The factory places checks at the boundaries where a proposal would change
work state, publish an artifact or authorize delivery. Each check has a narrower
job than proving the whole change correct.

## The checks follow the action

```mermaid
flowchart LR
    Proposal[Agent proposal] --> Tool[Tool and checkout boundary]
    Tool --> Change[Repository change]
    Change --> Local[Commit and local checks]
    Local --> CI[Required CI evidence]
    CI --> Review[Independent review]
    Review --> Merge[Bound merge authorization]
```

Tool restrictions limit which operations a phase can attempt. Checkout checks
protect another writer's work. Commit hooks check the staged artifact. CI checks
the published revision. Lifecycle gates require the evidence associated with
the transition being requested. Merge authorization combines the relevant
head-bound evidence immediately before the external action.

Within a run, `src/teatree/session_guard/session_guard.py::SessionGuard` reads each
tool call before it happens. It refuses a call on the admin's deny list
(`src/teatree/session_guard/deny_list.py`): a credential leaving the box, a force-push
to or deletion of a default branch, switching off secret scanning, a write to a
production system, and deleting work that may exist on no remote. It also plants a decoy
credential and stops a run that touches it.

The phase grants live in
`src/teatree/core/modelkit/phase_tools.py::tools_for_phase`.
The normal publication path runs through
`src/teatree/core/management/commands/pr.py::Command`.
The configured hook surface is `hooks/factory-hooks.json`; the
[hook and gate catalogue](../generated/hook-gates.md) is generated from it.

## Evidence has a scope

A passing parser test establishes parser behavior for the cases exercised. A
strict documentation build establishes that the site can be built. A referenced
symbol existing establishes that the reference resolves. None of those facts
alone proves that a narrative explanation matches runtime behavior.

For that reason, generated inventories and existence checks complement review
of the claims a page makes. Similarly, local checks and the required remote
checks have different roles: a result belongs to the checkout, revision and
command that produced it. A new head needs the evidence that its boundaries
require.

## Ratchets preserve known limits

The repository uses shrink-only ledgers and source budgets where a blanket ban
would hide existing debt or cause repeated unrelated churn. A ratchet permits
known existing content while rejecting growth. Moving a pinned statement into
a new file can therefore be a new violation even when its bytes are unchanged.
A documentation move preserves those pins or retargets the reader that owns
them; it does not raise an allowance to make the move pass.

Checks make refusals observable, but add execution time and repair work. The
useful boundary is a check that exercises the action it claims to protect and
reports the concrete failed condition. [Merge authorization](merge-keystone.md)
explains the final delivery boundary; [evaluation](evals.md) explains how the
checks themselves are exercised.

The harness boundary ratchet in `tests/conformance/test_harness_boundary.py` counts references outside backend and attended-only homes against a per-file shrink-only ledger.

## Reference detail

### <a id="detail-79c501cb42a4"></a>Merge-quality critic gate

**Merge-quality critic gate.** The SEMANTIC quality judgment on top of the deterministic debt gate: "clean + tested-enough WITHOUT bloat" becomes a real merge gate, so a merely-green auto-change that is not well-engineered does not merge. Two LLM-advisory rubric items at `transition="merge"` on the existing transition-keyed critic registry (`critic_rubric`) — `test_value` (anti-vacuity AND anti-bloat, anchored to the ratified `test_strategy`: the `MechanismSketch.acceptance_tests` for a directive ticket, the plan's `test_strategy` adequacy section for an ordinary one) and `cleanliness` (the CLAUDE.md bar) — are judged by the headless critic on the shared `critic_reviewing` phase, recording a `CriticVerdict(transition="merge")` at the shipped head. Judging is split from gating in time (the critic-gate doctrine — no LLM in the blocking path): `core/gates/merge_quality_gate.assert_merge_quality_verdict` runs a DETERMINISTIC row-check at `core/merge/execution.execute_bound_merge` (the single chokepoint both merge paths cross), refusing unless a verdict covers the exact shipped head and affirmatively PASSes every unwaived merge item (a FAIL, an uncited pass, or an OMITTED item blocks unless the owner waived that LLM item). Fail-closed like "CI must be green", and satisfiable — an authorizing recorded review arms the async critic before the merge attempt; the gate keeps a lazy backstop. A live critic is a waiting sweep outcome and does not extend the skip streak, while a stopped worker, spent claim or unmet item remains a refusal. Every ticket is gated unconditionally, including ordinary and directive work. No migration. The contract requires every redundant or vacuous test in ONE `test_value` citation, one per line (`REDUNDANT <node> — pinned by <node>`, `VACUOUS <node> — <why>`), lists every earlier merge verdict of the ticket (head, slug, status, citation) and requires a new finding on an already judged test to say what changed; a caller can supply tests changed since the last passing head for the critic to inspect. The coding directive carries the same questions and rule as a pre-push self-check, both rendered from `critic_rubric.merge_item_questions` and `EXHAUSTIVE_TEST_VALUE_RULE`. A crashed critic task is decided by its `CriticDispatch`, not by the per-ticket-phase budget (`loop/transient_requeue_critic`): while `attempts` is below `MAX_DISPATCH_ATTEMPTS` it is reopened by a compare-and-set increment, at the cap it escalates once, a saturated claim whose every attempt died on a harness fault (`is_harness_fault`, the work never got to run) is re-armed with a fresh budget by the next `CriticDispatch.enqueue` once its deadline has passed (an outage costs at most `MAX_DISPATCH_ATTEMPTS` crashes per claim TTL; one non-harness failure keeps it saturated; until then `CriticDispatch.exhausted` makes the gate refuse as spent, inside the pause too), and it is parked with no question when a verdict covers its head, its dispatch is resolved or it was re-armed onto a newer task. The owner can waive one LLM merge item for a ticket (`ticket merge-item-waive`, `core/gates/merge_item_waiver`): the waiver is recorded in `Ticket.extra['merge_item_waivers']` with its owner identity and reason, covers the ticket across heads, is refused for any slug outside `llm_items("merge")`; a recorded owner Slack button answer is required, and a direct terminal or caller-supplied alias alone grants nothing, and `unmet_items` counts a waived item as met and records no FAIL finding for it.

### <a id="detail-cdaa80f43847"></a>Independent hand critic recording

Read the findings for a commit with `t3 <overlay> ticket critic-findings <full-sha>`. It lists the stored precheck findings and the critic verdicts for that exact commit, with their tickets, transitions, citations and classified points. A clean verdict is shown. A commit with no recorded evidence exits with an error. Add `--json` for machine-readable output on stdout.

**Independent hand critic recording.** `ticket critic-record` and returned worker judgments use the same `CriticRecorder` validation and publication boundary. Without a worker dispatch, the command requires the canonical control DB, one owned open pull request and its readable current full head. It records the independent judgment without creating a task, session or dispatch, or advancing a phase. Both native merge items must occur exactly once; maker and unverified judgments are refused, while an uncited pass remains an instrumentation gap. The recorder retains previous-finding resolutions, review-evidence checks and native NIT publication receipts and recovery. A transaction serializes the same-head existence check in both hand-recording paths; a hand repeat reports the existing record without replacing it. Rubric restatement audit entries remain durable through a workstream reopen.
