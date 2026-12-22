import logging
from typing import TYPE_CHECKING, NotRequired, TypedDict

from teatree.core.models import ticket_sibling_fields
from teatree.core.models.carrier_freeze import TicketCarrierExtra
from teatree.core.models.checkout_custody import WorktreeCheckoutExtra
from teatree.core.models.dream_gap_types import DreamFunnelEntry, DreamGapDisposition, DreamGapEntry, DreamGapRelease
from teatree.core.models.extra_key_warning import warn_stripped_extra_keys
from teatree.core.models.fix_round_types import TicketFixRoundExtra
from teatree.core.models.review_types import TicketReviewExtra
from teatree.core.models.smoke_types import TicketSmokeExtra
from teatree.core.models.sweep_types import TicketSweepExtra
from teatree.core.models.wait_types import TicketSetAsideExtra, TicketWait
from teatree.core.models.wanted_verdict_types import WantedVerdictRecord
from teatree.core.models.worktree_location_types import WorktreeLocationExtra
from teatree.types import VisualQASummary

if TYPE_CHECKING:
    from teatree.core.models.fix_record_types import FixRecord, FixRecordOverride
    from teatree.core.models.types_e2e import E2ERecipeSerialized
    from teatree.core.provision.provision_report import ProvisionReportDict
    from teatree.docs_refresh_batch import DocsRefreshBatch

logger = logging.getLogger(__name__)

type Ports = dict[str, int]
TicketSiblingFields = ticket_sibling_fields.TicketSiblingFields

# An arbitrary JSON object stored under a ``extra`` key (heterogeneous, open
# shape — e.g. ``pr_url_by_branch``), so a fixed TypedDict does not fit.
type JSONObject = dict[str, object]


class ArchitectureReviewMeasurement(TypedDict):
    head: str
    counts: dict[str, int]
    boundaries: NotRequired[dict[str, str]]
    captured_at: NotRequired[str]


class SlackAnswerContext(TypedDict, total=False):
    """The reactive Slack-answer cycle's stamp on a conversation lane's ticket.

    ``implies_work`` decides whether the answering phase owes a ``work_item``, and
    ``work_issue_url`` records the findable row the request became — the two keys that
    separate a handled request from a dropped one.
    """

    channel: str
    slack_ts: str
    coalesced_ts: list[str]
    question: str
    fingerprint: str
    intent: str
    implies_work: bool
    work_summary: str
    work_issue_url: str
    asker_level: str
    asker_id: str


class PRApprovalsSerialized(TypedDict, total=False):
    """The approval tally denormalized onto a ``PREntrySerialized``.

    ``count`` is how many approvals the PR currently carries; ``required`` is
    the threshold the forge enforces (defaults to 1 when absent). Read by the
    dashboard ``_check_pr`` selector to raise a ``needs_approval`` action item
    while ``count < required``.
    """

    count: int
    required: int


class PRDiscussionSerialized(TypedDict, total=False):
    """One denormalized review-thread entry on a ``PREntrySerialized``.

    ``status`` is the thread's resolution state (``waiting_reviewer`` /
    ``needs_reply`` / ``addressed``); ``detail`` is the short human-readable
    summary the dashboard surfaces.
    """

    status: str
    detail: str


class PREntrySerialized(TypedDict, total=False):
    url: str
    title: str
    branch: str
    draft: bool
    repo: str
    iid: int
    pipeline_status: str
    pipeline_url: str
    review_requested: bool
    reviewer_names: list[str]
    head_sha: str
    last_reviewed_sha: str
    # Denormalized action-required inputs read by the dashboard ``_check_pr``
    # selector: the forge lifecycle state, the review Slack permalink,
    # the approval tally, the review-thread entries, and the pending-draft
    # review-comment signals.
    state: str
    review_permalink: str
    approvals: PRApprovalsSerialized
    discussions: list[PRDiscussionSerialized]
    draft_comments_pending: bool
    draft_comments_count: int


class PlanningHandoff(TypedDict, total=False):
    planning_task: int
    phase: str
    reason: str


class ShippingHold(TypedDict):
    reason: str
    skipped: str
    held_at: str
    checked_at: str
    unshipped: NotRequired[str]


class CoordinatorUnavailableRecord(TypedDict, total=False):
    """The one notice for one owner message, keyed by its task on the conversation ticket."""

    task: int
    attempts: int
    posted: bool
    at: str
    answer: str


class PrDescriptionEditRecord(TypedDict):
    """One edit of the ticket's own merge request description, read back and scanned clean."""

    pr: str
    heads: list[str]
    digest: str
    at: str
    task: str


class E2eNeedAssessmentRecord(TypedDict):
    """A recorded answer on whether the change shows in the application, bound to the tree and files it judged."""

    heads: list[str]
    files: list[str]
    visible: bool
    confident: bool
    reason: str
    model: str


type ReadingOverrule = dict[str, object]


class TicketExtra(
    TicketCarrierExtra,
    TicketFixRoundExtra,
    TicketSweepExtra,
    TicketSmokeExtra,
    TicketSetAsideExtra,
    TicketReviewExtra,
    total=False,
):
    recorded_wait: TicketWait
    docs_refresh_batch: "DocsRefreshBatch"
    requested_by: str
    #: The issues a run of this ticket filed through the factory's filing tool, which that run may close.
    run_filed_issues: list[str]
    scorecard: dict[str, object]
    scorecard_waits: list[dict[str, str]]
    mr_scorecards: dict[str, dict[str, object]]
    standing_yes_read_at: str
    standing_yes_assignment_read_at: str
    standing_yes_assignment_seen: bool
    #: The last recorded e2e run of the ticket: its checkout ``head`` and the ``trace`` it left.
    e2e_last_run: dict[str, str]
    e2e_posted_captures: dict[str, list[str]]
    #: The test login a run of the ticket was refused with, by fingerprint: the ticket waits while it stays stored.
    e2e_refused_login: dict[str, str]
    #: The customer a reply to the ticket's customer card picked for e2e runs, with that card (``customer``, ``card``).
    e2e_customer_choice: dict[str, str]
    #: Git facts the replay sweep read for this ticket, each with when it was read (``modelkit.git_observations``).
    git_observations: dict[str, list[str]]
    #: The admin's overrules of how the coordinator read a message, each naming the turn it overrules.
    reading_overrules: list[ReadingOverrule]
    #: The assessor's answer for a change no path glob could judge; ``teatree.core.evidence.e2e_need`` reads it.
    e2e_need_assessment: E2eNeedAssessmentRecord
    #: Per head, why an e2e could not run for a cause outside the factory (``cause``, ``spec``, ``detail``, ``noted``).
    e2e_blocked_outside: dict[str, dict[str, str]]
    #: The digest of the issue description as last read or written by the factory; an event carrying it is no edit.
    issue_description_sha: str
    #: The digest of a description somebody without write access left on an admitted issue, until an admin accepts it.
    issue_description_held_sha: str
    #: The digests of the last few descriptions the factory wrote, so a delivery of any of them is no edit.
    issue_description_written_shas: list[str]
    #: One row per edit of the ticket's own merge request description: the pull request, heads, digest, time and task.
    pr_description_edits: list[PrDescriptionEditRecord]
    #: Per head and failed rubric row, the cause in force when the FAIL was seen, so a changed cause is regraded once.
    rubric_fail_causes: dict[str, dict[str, dict[str, str]]]
    #: Who decided the start (``by``, ``source``, ``at``; never adds ``issue_closed``), read by ``ticket_start_record``.
    start_approval: dict[str, str]
    never_start: dict[str, str]
    delivered_issue_close: str
    #: Admin-answered attempt-cap lifts, each for one phase; read only by ``repair_loop.max_phase_iterations``.
    admin_attempt_cap_lifts: list[JSONObject]
    tests_passed: bool | None
    #: The checkout head the last passing testing ran at (``ticket_retest.TESTED_HEAD_KEY``); kept on a move back.
    tested_head: str
    #: The pre-start model step's verdict on whether the ticket is still wanted (``ticket_wanted_record``).
    wanted_verdict: WantedVerdictRecord
    #: The default-branch commit per repository the last need check saw (``intake.need_check_head``).
    need_check_default_heads: dict[str, str]
    #: The text hashes of the rubric rows a read of the issue added (``intake.rubric_from_issue``).
    rubric_issue_rows: list[str]
    #: The check before asking in flight: the key and facts it was given and its run (``ticket_assessment``).
    assessment_request: JSONObject
    #: The key of the check last written on the context by work that went on with no card (``ticket_assessment``).
    assessment_noted: str
    #: Operational recovery per cause (retries, park flag); the one-re-run bound reads it, so a transition keeps it.
    factory_operational_recovery: dict[str, JSONObject]
    #: The stranded-push job whose outcome the sweep already acted on.
    factory_stranded_push_applied: dict[str, str]
    #: Each banned-line rewrite of a factory branch (``branch``, ``replaces``, ``with``, ``at``), written once per
    # offer.
    factory_banned_line_rewrites: list[JSONObject]
    #: Why the ticket's merge request waits for an admin's answer (``reason``, ``by``); ``pr_open_hold`` reads it.
    pr_open_hold: JSONObject
    #: The ship checks' answer per commit (``ticket_status.ShipChecksAnswer``); every opener of a request reads it.
    ship_checks: JSONObject
    #: Per pushed branch, the CI definition files its commits change; the merge request description names them.
    ci_definition_changes: dict[str, list[str]]
    #: Per branch, the merge request text the run wrote and the text last sent; the opening text reads it.
    mr_text_by_branch: dict[str, JSONObject]
    #: Per branch, the head whose checks stopped without a verdict and how often.
    push_gate_aborts: dict[str, JSONObject]
    #: Per branch, the one head an admin said to push without its checks.
    push_gates_waived: dict[str, str]
    #: Per review head, how often a parked critic retry was re-armed.
    critic_parked_rearms: dict[str, int]
    delta_carryovers: list[JSONObject]
    delta_carry_refusal: dict[str, str]
    #: The head whose removed tests the own-MR merge already checked, and those tests.
    resurrected_tests_checked: JSONObject
    merge_train_scanned_text: JSONObject
    #: Why the checkouts held commits no remote had when the last closing phase ended; its testing waits for the push.
    unpublished_checkout: str
    testing_findings: list[str]
    e2e_deferred_specs: list[str]
    brief_start_heads: dict[str, str]
    architecture_review_measurements: dict[str, ArchitectureReviewMeasurement]
    landing_dispatch_heads: dict[str, dict[str, str]]
    coordinator_unavailable_notices: dict[str, CoordinatorUnavailableRecord]
    nit_follow_up: bool
    nit_lane_receipts: dict[str, JSONObject]
    nit_publication: dict[str, JSONObject]
    findings_publication: dict[str, JSONObject]
    # Self-improvement repair tickets need this marker to classify their own
    # task failures separately from the incidents they are investigating.
    source: str
    pr_urls: list[str]
    # Per-branch PR URL index so a reused-ticket multi-workstream
    # ship can tell whether the *current* invoking branch's PR exists,
    # without short-circuiting on the truthiness of the shared ``pr_urls``.
    pr_url_by_branch: dict[str, str]
    unverified_pr_by_branch: dict[str, str]
    # ARBITER: the ``PullRequest`` rows are the system of record for PR
    # facts (their FSM ``state`` is the authority). This ``prs`` map is a
    # DENORMALIZED SYNC CACHE — a JSON snapshot that spares its readers a query of
    # the forge. When the two disagree, the ``PullRequest`` row wins; a stale entry
    # here is a cache-refresh gap, never a source of truth. Read-path
    # unification onto the rows is deferred.
    prs: dict[str, PREntrySerialized]
    # Board reconciliation records the forge's actual merge commit for a PR
    # attached to this ticket before it claims the ticket is merged.
    forge_merge_evidence: JSONObject
    pr_title_override: str
    ship_invoking_branch: str
    ship_invoking_path: str
    reopened_from: str
    # Merged PRs a reopen covered, which rule A skips. Undeclared, the next ladder transition strips it.
    reopened_over_pr_urls: list[str]
    # Board reconcile rule E's revival cap. Undeclared it is stripped by every
    # ladder transition, so the cap reads 0 forever and never fires.
    reopen_revivals: int
    # Board reconcile rule F's record of WHY the forge closed a retired pre-ship
    # ticket's issue. Undeclared it is stripped by ``ignore()``'s own rewrite, leaving
    # a NOT_PLANNED retirement indistinguishable from a COMPLETED one.
    issue_close_reason: str
    # ISO time of the last DEFINITE forge verdict about this ticket; an unknown read never moves it.
    forge_read_at: str
    visual_qa: VisualQASummary
    branch: str
    # Adopt: repo -> existing on-disk worktree_path for an outside branch
    # registered via ``workspace ticket --adopt``; the provisioner records the
    # path verbatim instead of ``git worktree add``.
    adopt: dict[str, str]
    # Owner-set: dispatch this ticket on claude_sdk only (read by ``select_harness``).
    claude_only: bool
    description: str
    provision: dict[str, str]
    shipping_skipped: str
    shipping_hold: ShippingHold
    tracker_status: str
    # Notion status-sync: the tracked page URL (input) and the last status read
    # from it via the direct Notion API (``core.sync.fetch_notion_statuses``).
    notion_url: str
    notion_status: str
    issue_title: str
    mr_title_generated: str
    labels: list[str]
    stuck_halt: dict[str, str | int]
    last_validated_at: dict[str, str]
    review_retry_head_by_task: dict[str, str]
    review_retry_after_move: dict[str, str]
    # The head a verdict-review attempt pinned itself to (task pk -> SHA), bound before the
    # run starts so a prose-only reply still resolves to the attempted head.
    review_run_head_by_task: dict[str, str]
    # What the FORGE last reported. Overwritten with the live value on every scan, so a
    # LOCAL disposition stored here survives one pass and is then read back as an
    # observation — the discharge has its own key below for exactly that reason.
    last_review_state: str
    # The SHA the factory's own review was discharged at, written by the discharge
    # transitions. Durable: nothing that caches forge state may overwrite it.
    discharged_sha: str
    # Rule G's rotation clock — least-recently-checked settled ticket first, so the
    # per-run inspection cap walks the whole backlog.
    settled_checked_at: str
    retro_scheduled: bool
    tracker_404: bool
    more_prs_coming: bool
    # True while ``more_prs_coming`` was raised by the rubric derivation, not set by hand.
    more_prs_coming_derived: bool
    e2e_recipe: "E2ERecipeSerialized"
    # Durable refusal when the ship-time branch-currency check rejects the push.
    # Stacked-delivery override keyed by canonical owner/repo slug. The string
    # shape is retained only for tickets written before repo scoping.
    target_branch: dict[str, str] | str
    ship_branch_currency_blocker: "BranchCurrencyBlocker"
    last_approval_sha: str
    #: When a pipeline event last arrived, per own merge request URL: the evidence its poll stands down on.
    pipeline_delivered_at: dict[str, str]
    # DoD gate escape hatch: an explicit operator override recording WHY
    # a UI-visible ticket may ship without a local-stack E2E artifact (an
    # exempt or genuinely non-UI ticket the heuristic mis-flags). When present
    # with a non-empty ``reason`` the gate passes and logs it.
    dod_e2e_override: "DodE2EOverride"
    # Set by `pr create` when it opens a display-impacting MR before its published green E2E run exists; the
    # review request and its Slack post wait for that run.
    e2e_evidence_pending: bool
    # Durable audit marker: a sync writer advanced the ticket to a
    # TERMINAL state (MERGED/DELIVERED) reflecting a real external merge/deploy
    # while the DoD local-E2E gate was unmet. The terminal state is kept (it
    # mirrors reality) but the violation is recorded here rather than silently
    # bypassed, so the gap is auditable.
    dod_e2e_violation: "DodE2EViolation"
    # Deep-retrieval evidence backing a ``reviewing`` attestation; read by
    # ``review_context_gate`` (see ``ReviewContext`` below).
    review_context: "ReviewContext"
    # SHA-bound anti-vacuity proof; read by ``anti_vacuity_gate`` (see
    # ``AntiVacuityAttestation`` below).
    anti_vacuity_attestation: "AntiVacuityAttestation"
    anti_vacuity_attestations: "dict[str, AntiVacuityAttestation]"
    rubric_grades_by_head: "dict[str, dict[str, dict[str, str]]]"
    review_carried_heads: dict[str, str]
    rubric_grades_recorded: bool
    rubric_dropped: list[dict[str, str]]
    rubric_waivers: list[dict[str, str | int]]
    rubric_withheld: list[dict[str, str | int]]
    # Owner waivers of one LLM merge-critic item, keyed by item slug; read by ``unmet_items``.
    merge_item_waivers: dict[str, dict[str, str]]
    # Per-ticket FixRecord read by ``fix_dod_gate`` at ``mark_delivered`` for
    # ``kind=fix``; written from the agent result envelope by
    # ``agents.fix_record_recorder``. ``fix_record_override`` is the audited escape
    # hatch. Undeclared they are stripped by every ``_extra()`` write-back — the
    # coding-phase write would not survive ``Ticket.test()`` (see ``FixRecord``).
    fix_record: "FixRecord"
    fix_record_override: "FixRecordOverride"
    # Audited escape hatch for the cross-repo integration-review gate: a
    # ``reason`` for a ≥2-repo ticket exempt from the combined-changeset review;
    # read by ``integration_review_gate`` at ``mark_delivered``.
    integration_review_override: "IntegrationReviewOverride"
    # Delivery-ownership lease: stamped when a hand-dispatched delivery
    # agent (``workspace ticket``) takes the unit, so the loop's scheduling
    # chokepoints skip the auto-planner / duplicate review-arm / global dispatch
    # a directly-implementing external owner never consumes (see
    # ``ExternalDeliveryLease``).
    external_delivery: "ExternalDeliveryLease"
    # Lightweight audited plan-gate carve-out: a per-ticket marker that this is a
    # trivial mechanical edit whose planning phase is skipped. Stamped via
    # ``trivial_plan_skip.mark_trivial_plan_skip`` with a MANDATORY reason; read
    # by ``check_plan_artifact`` (lets WORK_STARTED→PLAN_RECORDED advance with no
    # PlanArtifact) and ``execute_provision`` (skips the auto-planner). See
    # ``TrivialPlanSkip``.
    trivial_plan_skip: "TrivialPlanSkip"
    # The standing umbrella issue whose checkbox is checked when a gap fix merges.
    dream_umbrella_url: str
    # Idempotency stamp for the merged-gap reconcile: the ISO timestamp at which
    # this ticket's merged fix was folded back into the umbrella checkbox and its
    # memory retired. Its PRESENCE is the signal — the reconcile scan skips an
    # already-stamped ticket, so a merged gap is not re-read from the forge on
    # every pass. See ``teatree.loops.dream.umbrella_ledger``.
    dream_gap_reconciled_at: str
    # Dream promotion batching: a ticket scheduled to fix a pass's
    # collected gaps. ``dream_gap_batch`` is
    # the full manifest (``[{"gap_key": ..., "cluster_key": ...}, ...]``);
    # ``dream_gap_claimed_delivered`` is the coder/reviewer-recorded subset of gap
    # keys actually delivered, verified independently at review before the
    # reconcile checks a box or retires a memory. See ``teatree.loops.dream.batch_promote``.
    dream_gap_batch: "list[DreamGapEntry]"
    dream_gap_claimed_delivered: list[str]
    # The umbrella host's queue of a pass's collected gaps awaiting the backlog sweep's
    # fold into an existing host, and a host's per-gap address/reject record.
    # See ``teatree.core.models.dream_gap_ledger``.
    dream_gap_pending: "list[DreamGapEntry]"
    # The phase + reason ``schedule_implementing`` routed across the planning rung;
    # ``schedule_planned_work`` mints it when ``plan()`` fires.
    planning_handoff: "PlanningHandoff"
    dream_gap_dispositions: "dict[str, DreamGapDisposition]"
    dream_gap_released: DreamGapRelease
    dream_funnel: list[DreamFunnelEntry]
    # Durable pydantic_ai conversation store, keyed by the ``Task.pk`` whose run produced
    # it and selected through ``Task.session_continuation``; see ``teatree.agents.pydantic_ai_resume``.
    pydantic_ai_threads: dict[str, list[object]]
    #: Session ids whose conversation the harness lost, never resumed again; ``teatree.agents.session_lineage``.
    lost_conversations: list[str]
    # #1 dispatch-zone executor contract: metadata the revived correction-zone
    # persistence handlers stamp so the dispatched agent has its context.
    # Claude self-PR review: the resolved ``claude:*`` variant on a reviewer ticket.
    self_pr_review_variant: str
    # RED CARD corrective action: the ``RedCardSignal`` row + surfaces so the
    # agent can file the enforcement issue and record it via ``link_issue``.
    red_card_signal_id: int
    red_card_signal_kind: str
    red_card_signal_text: str
    red_card_offending_text: str
    # Failed-E2E fix: the spec + test title the fix targets.
    e2e_spec: str
    e2e_test_title: str
    # Skill-drift fix: the drifted repo/file + the finding fingerprint.
    drift_repo: str
    drift_file: str
    drift_fingerprint: str
    # Answerer: the inbound event id + the question detail.
    answer_event_id: int
    answer_detail: str
    # Per-phase attempt budget for scanner-enqueued phases whose deliverable is a
    # field on THIS row (``short_describe`` -> ``short_description``). Such a
    # scanner dedups on the artifact, not on a terminal task, so a phase that
    # never manages to write its field would otherwise re-enqueue every tick
    # forever. ``Ticket.consume_phase_attempt`` bumps the phase's counter on each
    # enqueue and refuses past the ceiling, making the give-up terminal.
    phase_attempts: dict[str, int]
    # Stamped at ticket creation by the reactive slack-answer cycle and read by the
    # answering phase. A key not declared here is stripped at the first transition.
    slack_answer: SlackAnswerContext
    coordinator_actions: dict[str, JSONObject]
    slack_priority_receipts: dict[str, str]
    # Project-board provenance, re-stamped through ``merge_extra`` on every board sync.
    board_position: int
    board_status: str
    due_date: str | None
    due_date_revision: int
    due_date_unread: bool
    issue_detail_revision: int
    updated_at: str
    # The directive back-link from a synthetic ticket to the row it
    # implements. ``Directive.for_ticket`` resolves this marker BEFORE the reverse FK,
    # so stripping it silently demoted the primary resolver to its fallback.
    directive_id: int


class ReviewContext(TypedDict, total=False):
    """Durable evidence a review retrieved and analyzed the referenced context.

    Reviewing carries the same responsibility as implementing: a verdict from
    the diff alone is not a review. Recorded by
    ``Ticket.record_review_context`` once the reviewer has fetched the
    work item from its source (``work_item``: the Notion/GitLab/tracker URL),
    followed every link in the MR description + ticket, downloaded each
    referenced document (``documents``: spec, design doc, reference
    table, requirement doc), and analyzed them against the
    diff (``analysis``: how the implementation was checked against the
    specified requirements + business rules). The reviewing-phase gate
    (``teatree.core.gates.review_context_gate``) consumes it: entering ``reviewing`` is refused
    until this is recorded.
    """

    work_item: str
    documents: list[str]
    analysis: str
    at: str


class AdequacySection(TypedDict, total=False):
    """One section of a :class:`PlanAdequacy` manifest — substantive OR explicitly-negated.

    ``content`` is the substantive claim (free text for ``design``/``test_strategy``,
    a list of items for ``integration_seams``/``edge_cases``). ``none_reason`` is the
    explicit reasoned negative — the ``no_new_tests`` shape from
    ``anti_vacuity_gate``: a section that genuinely has nothing to declare must SAY
    so with a reason, so silence (both empty) can never pass as "none to declare".
    """

    content: str | list[str]
    none_reason: str


class PlanAdequacy(TypedDict, total=False):
    """A five-section plan-adequacy manifest recorded on a ``PlanArtifact``.

    The structural substitute for judging whether a plan is a real plan or a thin
    scope+acceptance spec. Each of the five sections must be substantive OR carry an
    explicit reasoned negative (:class:`AdequacySection`) — a scope-only spec has no
    seams/edge-cases/test-strategy claims to make, so it structurally fails
    ``plan_adequacy.is_adequate``. ``integration_seams.content`` is the list of
    registries/contracts/sibling-paths the change touches; the plan-currency gate
    reads it to decide when a moved target HEAD renders the plan stale.
    ``acceptance_criteria.content`` is the ticket's acceptance-criteria list, which
    ``PlanArtifact.record`` turns into the ticket's ``core.Rubric`` rows — the plan is
    the one home for it, and a reasoned negative there writes no rows and waives nothing
    (a reasoned negative does not grant the human-authorized plan bypass).
    """

    design: AdequacySection
    integration_seams: AdequacySection
    edge_cases: AdequacySection
    test_strategy: AdequacySection
    acceptance_criteria: AdequacySection
    # Debt-delta waivers: the audited escape the ``debt_delta_gate``
    # honours. Each entry (:class:`ApprovedDebt`) names a suppression pattern the
    # plan explicitly approves plus the reason it is acceptable — so a net-new
    # ``noqa`` / ``type-ignore`` / lowered floor ships only against a recorded,
    # reasoned approval, never silently. Absent/empty on a plan that introduces no
    # debt (the common case); it does NOT participate in the five-section
    # :func:`plan_adequacy.is_adequate` check.
    approved_debt: list["ApprovedDebt"]


class ApprovedDebt(TypedDict, total=False):
    """One plan-manifest debt waiver — the audited ``debt_delta_gate`` escape.

    ``pattern`` is matched (case-insensitive substring) against a scanned debt
    introduction's offending line, its signal kind, or its file path; ``reason``
    is the non-empty justification the operator recorded at plan/ratify time. A
    waiver with a blank reason covers nothing — an audited escape must say why.
    """

    pattern: str
    reason: str


class AntiVacuityAttestation(TypedDict, total=False):
    """SHA-bound proof the diff is AC-mapped and its regression tests guard the fix.

    Recorded by ``Ticket.record_anti_vacuity_attestation`` once the maker has
    run the skilled self-review. The anti-vacuity gate
    (``teatree.core.gates.anti_vacuity_gate``) consumes it to refuse a request-review
    or merge transition when the proof is absent.

    ``head_sha`` is the full 40-char commit the attestation binds to; the gate
    drops the attestation when the live head moves off it (a new revision must
    be re-attested — mirrors ``MergeClear.reviewed_sha``). ``ac_coverage`` is how
    the diff was mapped against the ticket/spec acceptance criteria (the
    deep-retrieval footprint is the input). ``proven_tests`` are the
    new/modified regression tests for which a revert-fix -> RED proof was
    produced; an empty list means the attester claims the diff adds no new
    regression test, in which case ``no_new_tests`` must be ``True`` so a
    forgotten test can never pass as "none to prove". ``no_new_tests`` is the
    explicit claim that the diff introduces no new regression test (so
    ``proven_tests`` is legitimately empty).
    """

    head_sha: str
    ac_coverage: str
    proven_tests: list[str]
    no_new_tests: bool
    at: str


class RubricGrade(TypedDict, total=False):
    """One verifier's per-criterion grade — the ONE shape every rubric producer speaks.

    Declared here rather than beside any one producer because four surfaces read it
    and a second hand-typed shape is how they drift: the ``rubric-grade`` CLI parser,
    the reviewing agent's ``review_verdict.rubric_grades`` envelope and its JSON
    schema, and :meth:`~teatree.core.models.rubric.Rubric.apply_grades` which stamps
    them. Same reasoning as :class:`FixRecord` above.

    ``rationale`` is required for a PASS and refused-if-absent by
    :meth:`~teatree.core.models.rubric.RubricCriterion.record_grade`, not here — a
    TypedDict cannot express "required only when ``status`` is ``pass``".
    """

    ordinal: int
    status: str
    rationale: str
    text_hash: str
    repository: str
    dependencies: list[str]


class IntegrationReviewOverride(TypedDict, total=False):
    """Audited escape hatch for the cross-repo integration-review gate.

    ``Ticket.extra['integration_review_override']`` with a non-empty ``reason``
    makes the integration-review gate pass-and-log — for a ≥2-repo ticket whose
    combined changeset was genuinely reviewed out of band (a coordinated hotfix),
    the gate must not hard-trap a legitimate close.
    """

    reason: str


class ExternalDeliveryLease(TypedDict, total=False):
    """TTL'd record that a unit is under active EXTERNAL delivery.

    Stamped by ``external_delivery.mark_external_delivery`` when a
    hand-dispatched delivery agent takes the ticket via ``workspace ticket`` —
    the external entry the loop's own FSM never uses. The loop consults
    ``external_delivery.under_external_delivery`` at its scheduling chokepoints
    (``execute_provision`` before ``schedule_planning``, and the ``pr_sweep``
    review-arm) and skips the follow-up work a directly-implementing external
    owner will never claim, so the loop stops re-deriving duplicate
    planner/reviewer tasks.

    ``expires_at`` is a UTC ISO timestamp; the lease is self-reaping so a
    crashed external owner cannot permanently wedge the loop's autonomous FSM
    (mirrors the TTL release of ``LoopLease``/``Task`` claims). ``at`` is the
    UTC ISO stamp of when delivery was claimed (audit trail).
    """

    at: str
    expires_at: str


class TrivialPlanSkip(TypedDict, total=False):
    """Audited marker that a trivial AUTHOR ticket's planning phase is skipped.

    Stamped by ``trivial_plan_skip.mark_trivial_plan_skip`` — the lightweight
    sibling of the heavyweight ``plan-bypass`` path — when the operator records
    that a ticket is a trivial mechanical edit (a typo, a one-line constant bump)
    not worth a full planning phase. ``reason`` is mandatory: an unreasoned skip
    is refused before any row is written, so the carve-out is always auditable.

    The marker is read at the two seams the external-delivery predicate also
    uses: ``check_plan_artifact`` accepts it as a satisfying signal (the ticket
    advances WORK_STARTED→PLAN_RECORDED with no ``PlanArtifact`` and no ``--human-authorize``),
    and ``execute_provision`` skips ``schedule_planning`` so the auto-planner is
    never scheduled. ``by`` and ``at`` are the audit trail (who recorded the skip
    and when, a UTC ISO timestamp).
    """

    reason: str
    by: str
    at: str


class BranchCurrencyBlocker(TypedDict, total=False):
    """Durable record of a `ship` defense-in-depth currency refusal.

    Recorded only on a real merge conflict (conflict-only gate): the
    branch trails ``target`` by ``behind`` commits AND the merge would
    conflict in ``conflicting_paths``. Being behind alone never produces
    this record.
    """

    branch: str
    target: str
    behind: int
    conflicting_paths: list[str]


class DodE2EOverride(TypedDict, total=False):
    """Operator escape hatch for the DoD local-E2E gate.

    Records the human-supplied justification for shipping a UI-visible
    ticket without a local-stack E2E artifact, plus who recorded it and
    when, so the bypass is auditable rather than silent.
    """

    reason: str
    by: str
    at: str
    #: Empty for an override of the whole ticket, else the one head it counts at.
    head: str


class DodE2EViolation(TypedDict, total=False):
    """Durable audit marker for a terminal-state DoD violation.

    Recorded when automated sync advances a UI-visible ticket to a TERMINAL
    state (MERGED/DELIVERED) reflecting a real external merge/deploy while no
    green local-stack E2E artifact (or override) existed. The terminal state
    is kept because it mirrors reality; this marker makes the unmet DoD
    auditable instead of a silent bypass.
    """

    state: str
    at: str
    detail: str


_TICKET_EXTRA_KEYS = frozenset(TicketExtra.__annotations__)

#: Announced (model, key) pairs. Process-wide: these validators sit on hot read paths, so a
#: per-call warning would drown the log — but a strip nobody hears about
#: loses data unseen.
_WARNED_STRIPPED_KEYS: set[tuple[str, str]] = set()


def reset_stripped_key_warnings() -> None:
    """Forget which keys were announced — for tests, so the once-ness never crosses one."""
    _WARNED_STRIPPED_KEYS.clear()


def validated_ticket_extra(raw: dict | None) -> TicketExtra:
    raw = raw or {}
    warn_stripped_extra_keys("Ticket", raw.keys() - _TICKET_EXTRA_KEYS, _WARNED_STRIPPED_KEYS, logger)
    return TicketExtra(**{k: v for k, v in raw.items() if k in _TICKET_EXTRA_KEYS})


class WorktreeSiblingFields(TypedDict, total=False):
    """Non-``extra`` ``Worktree`` fields a locked ``merge_extra`` co-writes.

    The intake resolver re-points a reused row's ``branch`` alongside its
    ``extra.worktree_path``; ``Worktree.merge_extra(also_set=…)`` keeps that
    write in the same locked UPDATE. Mirrors :class:`TicketSiblingFields`.
    """

    branch: str


class WorktreeExtra(WorktreeCheckoutExtra, WorktreeLocationExtra, total=False):
    test_command_head: str
    services: list[str]
    urls: dict[str, str]
    pids: dict[str, int]
    failed_services: list[str]
    db_refreshed_at: str
    db_import_failures: int
    setup_hook: str
    ports: Ports
    provision_report: "ProvisionReportDict"
    reaper_pinned: bool


# Known keys for WorktreeExtra — used by get_extra() to filter stale data
_WORKTREE_EXTRA_KEYS = frozenset(WorktreeExtra.__annotations__)


def validated_worktree_extra(raw: dict | None) -> WorktreeExtra:
    """Coerce a raw dict (from JSONField) into a typed WorktreeExtra.

    Returns only recognized keys, announcing the dropped ones once each.
    Handles ``None`` gracefully (returns empty dict).
    """
    if not raw:
        return WorktreeExtra()
    warn_stripped_extra_keys("Worktree", raw.keys() - _WORKTREE_EXTRA_KEYS, _WARNED_STRIPPED_KEYS, logger)
    return WorktreeExtra(**{k: v for k, v in raw.items() if k in _WORKTREE_EXTRA_KEYS})
