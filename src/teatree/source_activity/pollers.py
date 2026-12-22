from collections.abc import Iterable, Mapping
from enum import StrEnum


class Trigger(StrEnum):
    """How a scanner learns what to act on.

    CONTENT and STATE decide on a forge change and are the ratchet for a new scanner: it replays, or says why it is a
    TIMER (a clock and state no delivery reports start it) or NOT_FORGE. REPLAY only feeds ``ingest``.
    """

    CONTENT = "content"
    STATE = "state"
    REPLAY = "replay"
    TIMER = "timer"
    NOT_FORGE = "not_forge"


FORGE_POLLERS: Mapping[str, Trigger] = {
    "teatree.loop.scanners.gitlab_replay.GitLabReplayScanner": Trigger.REPLAY,
    "teatree.loop.scanners.gitlab_replay.GitLabJobReplayScanner": Trigger.REPLAY,
    "teatree.loop.scanners.gitlab_replay.GitLabIssueReplayScanner": Trigger.REPLAY,
    "teatree.loop.scanners.github_replay.GitHubReplayScanner": Trigger.REPLAY,
    "teatree.loop.scanners.github_replay.GitHubIssueReplayScanner": Trigger.REPLAY,
    "teatree.loop.scanners.incoming_events.IncomingEventsScanner": Trigger.CONTENT,
    "teatree.loop.scanners.gitlab_events.GitLabEventsScanner": Trigger.CONTENT,
    "teatree.loop.scanners.my_prs.MyPrsScanner": Trigger.TIMER,
    "teatree.colleague_review.review_rerequest.ReviewReRequestScanner": Trigger.TIMER,
    "teatree.loop.scanners.self_pr_review.ClaudeSelfPrReviewScanner": Trigger.TIMER,
    "teatree.loop.scanners.mr_triage_scan.MrTriageScanner": Trigger.TIMER,
    "teatree.loop.scanners.gitlab_approvals.GitLabApprovalsScanner": Trigger.TIMER,
    "teatree.loop.scanners.pr_sweep.PrSweepScanner": Trigger.TIMER,
    "teatree.merge_gates.own_mr_merge.OwnMrMergeScanner": Trigger.TIMER,
    "teatree.loop.scanners.reviewer_prs.ReviewerPrsScanner": Trigger.TIMER,
    "teatree.loop.scanners.asked_review_heads.AskedReviewHeadScanner": Trigger.TIMER,
    "teatree.approvals.owner_reviewer.OwnerReviewerScanner": Trigger.TIMER,
    "teatree.loop.scanners.pr_approvals.PrApprovalScanner": Trigger.TIMER,
    "teatree.loop.scanners.review_request_merge_react.ReviewRequestMergeReactScanner": Trigger.TIMER,
    "teatree.loop.scanners.unaudited_merge.UnauditedMergeScanner": Trigger.TIMER,
    "teatree.loop.scanners.board_reconcile.BoardReconcileScanner": Trigger.TIMER,
    "teatree.loop.scanners.task_sweep.TaskSweepScanner": Trigger.TIMER,
    "teatree.scorecard.scanner.ScorecardScanner": Trigger.TIMER,
    "teatree.smoke.smoke_followup.SmokeFollowUpScanner": Trigger.TIMER,
    "teatree.smoke.smoke_trigger.ScheduledShortTierScanner": Trigger.TIMER,
    "teatree.loop.scanners.ticket_dispositions.TicketDispositionScanner": Trigger.TIMER,
    "teatree.loop.scanners.issue_intake.IssueIntakeScanner": Trigger.TIMER,
    "teatree.loop.scanners.triage_assessor.TriageAssessorScanner": Trigger.TIMER,
    "teatree.loop.scanners.issue_disposition.IssueDispositionScanner": Trigger.TIMER,
    "teatree.started_tickets.intake_notice.IntakeNoticeScanner": Trigger.TIMER,
    "teatree.ticket_intake.factory_presence.FactoryPresenceScanner": Trigger.TIMER,
    "teatree.started_tickets.landing_round_trigger.LandingRoundTrigger": Trigger.TIMER,
    "teatree.loop.scanners.review_nag.ReviewNagScanner": Trigger.TIMER,
    "teatree.loop.scanners.review_request_resume.ReviewRequestResumeScanner": Trigger.TIMER,
    "teatree.owner_asks.coordinator_watch.CoordinatorWatchScanner": Trigger.TIMER,
}

#: Why a forge scanner is a TIMER and not a replay: what its clock reads, which no single forge change reports.
TIMER_REASONS: Mapping[str, str] = {
    "teatree.loop.scanners.my_prs.MyPrsScanner": (
        "lists every open merge request of ours each cadence and writes the inventory; its CI, note and next-action "
        "decisions read ledgers (red-MR attempts, review verdicts, finding dispositions) that move without a delivery"
    ),
    "teatree.colleague_review.review_rerequest.ReviewReRequestScanner": (
        "walks the open review-request ledger and re-asks once fixes landed and threads are answered; the row and the "
        "clock make it due, not a forge change"
    ),
    "teatree.loop.scanners.self_pr_review.ClaudeSelfPrReviewScanner": (
        "lists open GitHub pull requests of ours and dispatches once their required checks settled; no reaction reads "
        "a GitHub check delivery (they are only stored), and the per-head dedupe is the persist claim"
    ),
    "teatree.loop.scanners.mr_triage_scan.MrTriageScanner": (
        "triages the whole listing in two passes, because a work group is a property of the whole listing and a "
        "single merge request cannot be judged without its siblings"
    ),
    "teatree.loop.scanners.gitlab_approvals.GitLabApprovalsScanner": (
        "re-reads the approvals and open threads of every open merge request of ours and signals once per head "
        "(last_approval_sha); the merge guard reads overlay policy no approval delivery carries, and the delivery "
        "only wakes this loop"
    ),
    "teatree.loop.scanners.pr_sweep.PrSweepScanner": (
        "sweeps every open pull request against the merge pre-conditions (CI, CLEAR, review state, branch behind) "
        "under a scan deadline and publishes the inventory; no single change completes that conjunction"
    ),
    "teatree.merge_gates.own_mr_merge.OwnMrMergeScanner": (
        "judges every merge request the factory or the owner may merge against the merge gates (cold review, critic, "
        "approvals, threads, CI) each cadence; the gates move in the factory's own records, not by delivery"
    ),
    "teatree.loop.scanners.reviewer_prs.ReviewerPrsScanner": (
        "stores each owed merge request of a repository reviewed unasked as a polled row, again every cadence until a "
        "review is minted, because a refused mint (daily cap, held posture, unreadable state) must be retried and a "
        "row keyed on the change would settle it; a merge request that names us, a dismissed approval and the orphan "
        "sweep read the review ledger, which no delivery reports; the per-request decision is "
        "ReviewerPrsScanner.decide, which the delivery reaction calls too"
    ),
    "teatree.loop.scanners.asked_review_heads.AskedReviewHeadScanner": (
        "re-reads the head of every colleague review the factory took on until its merge request is known merged or "
        "closed, whatever its origin. Personal instances watch reviews with a run inside the pickup window. "
        "A hand request may be absent from the forge reviewer list, so the reviewer tickets and the clock make "
        "the head due even if a delivery is missed"
    ),
    "teatree.approvals.owner_reviewer.OwnerReviewerScanner": (
        "approves recently reviewed colleague merge requests: a completed review task makes it due and it retries "
        "until the approval lands"
    ),
    "teatree.loop.scanners.pr_approvals.PrApprovalScanner": (
        "follows the approval of every review-requested row and adopts recorded review requests; the rows make it "
        "due, and an approval delivery runs the same settle"
    ),
    "teatree.loop.scanners.review_request_merge_react.ReviewRequestMergeReactScanner": (
        "walks the open review-request ledger and reacts on the Slack message once its merge request merged; the "
        "ledger and Slack, not a delivery, make it due"
    ),
    "teatree.loop.scanners.unaudited_merge.UnauditedMergeScanner": (
        "finds merges older than the grace period that no audit covers; the clock and the audit ledger decide, and "
        "an alert stays owed past the look-back window"
    ),
    "teatree.loop.scanners.board_reconcile.BoardReconcileScanner": (
        "the board janitor: drives the ticket state machine toward the forge on a clock, for the changes no delivery "
        "reached; the lifecycle reaction settles the change it is delivered"
    ),
    "teatree.loop.scanners.task_sweep.TaskSweepScanner": (
        "verifies open task rows against the state of their artifact once per recheck interval; the task row and the "
        "clock make it due"
    ),
    "teatree.scorecard.scanner.ScorecardScanner": (
        "computes each card once its merge request or ticket has merged, from the ledger of cards not yet computed"
    ),
    "teatree.smoke.smoke_followup.SmokeFollowUpScanner": (
        "follows an open smoke run until it is stuck or merged, from the run's own rows and the clock"
    ),
    "teatree.smoke.smoke_trigger.ScheduledShortTierScanner": (
        "runs the short smoke tier once a night on its own loop row; the clock, not a forge change, makes it due"
    ),
    "teatree.loop.scanners.ticket_dispositions.TicketDispositionScanner": (
        "walks the Ticket table under a scan deadline and compares each active ticket with its remote issue; the "
        "drift from the local record, not a change, is what it reads"
    ),
    "teatree.loop.scanners.issue_intake.IssueIntakeScanner": (
        "discovers the issues assigned to the factory in board order and claims them under a capacity budget; an "
        "issue delivery wakes it, and the claim is a queue drained against capacity"
    ),
    "teatree.loop.scanners.triage_assessor.TriageAssessorScanner": (
        "queues one assessment per cadence behind an in-flight lock, from the open recommendations"
    ),
    "teatree.loop.scanners.issue_disposition.IssueDispositionScanner": (
        "lists the needs-triage issues each cadence and classifies the dead ones against local tickets and the forge; "
        "a re-tick re-emits a candidate by design"
    ),
    "teatree.started_tickets.intake_notice.IntakeNoticeScanner": (
        "says an intake hold once from the intake ledger and the clock"
    ),
    "teatree.started_tickets.landing_round_trigger.LandingRoundTrigger": (
        "bundles the own repository's requests once their merge-safe review is 30 minutes old: a clock over the "
        "review verdicts"
    ),
    "teatree.ticket_intake.factory_presence.FactoryPresenceScanner": (
        "syncs the factory label of every project's issues toward the wanted set; it reads each issue whatever "
        "changed, as the writer of last resort"
    ),
    "teatree.loop.scanners.review_nag.ReviewNagScanner": (
        "re-asks about an open review request once its widening interval passed without activity; the interval is a "
        "clock over the review-request ledger"
    ),
    "teatree.loop.scanners.review_request_resume.ReviewRequestResumeScanner": (
        "replies in a paused request's own thread once its merge request is green; the ledger row and its resumed_at "
        "claim make it due"
    ),
    "teatree.owner_asks.coordinator_watch.CoordinatorWatchScanner": (
        "reads the factory with no message from anyone and files what needs attention as duty obligations, on its "
        "own schedule"
    ),
}

NOT_FORGE: frozenset[str] = frozenset(
    {
        "teatree.owner_asks.planning_questions.PlanningAnswerScanner",
        "teatree.merge_critic.critic_first_run.CriticFirstRunDigestScanner",
        "teatree.incidents.idle_with_pending.IdleWithPendingScanner",
        "teatree.owner_asks.scanner.OwnerAskLoopScanner",
        "teatree.loop.scanners.active_tickets.ActiveTicketsScanner",
        "teatree.loop.scanners.architectural_review.ArchitecturalReviewScanner",
        "teatree.loop.scanners.artifact_eviction.ArtifactEvictionScanner",
        "teatree.loop.scanners.askuserquestion_reply.AskUserQuestionReplyScanner",
        "teatree.loop.scanners.backlog_sweep.BacklogSweepScanner",
        "teatree.loop.scanners.db_backup.DbBackupScanner",
        "teatree.loop.scanners.dead_worktree_rows.DeadWorktreeRowScanner",
        "teatree.loop.scanners.deferred_question_poster.DeferredQuestionPosterScanner",
        "teatree.loop.scanners.dm_sweep.DmSweepScanner",
        "teatree.loop.scanners.evals.EvalsScanner",
        "teatree.loop.scanners.inert_gate_questions.InertGateQuestionScanner",
        "teatree.loop.scanners.notion_view.NotionViewScanner",
        "teatree.loop.scanners.outbound_audit.OutboundAuditScanner",
        "teatree.loop.scanners.override_lift.OverrideLiftScanner",
        "teatree.loop.scanners.owner_actions.OwnerActionScanner",
        "teatree.loop.scanners.parked_ticket_question.ParkedTicketQuestionScanner",
        "teatree.loop.scanners.pending_pr.PendingPrDrainScanner",
        "teatree.loop.scanners.pending_tasks.PendingTasksScanner",
        "teatree.loop.scanners.provision_smoke.ProvisionSmokeScanner",
        "teatree.loop.scanners.queued_task_freshness.QueuedTaskFreshnessScanner",
        "teatree.loop.scanners.question_backlog_nag.QuestionBacklogNagScanner",
        "teatree.loop.scanners.ratchet_staleness.RatchetStalenessScanner",
        "teatree.loop.scanners.red_card.RedCardScanner",
        "teatree.loop.scanners.resource_pressure.ResourcePressureScanner",
        "teatree.loop.scanners.review_channel_fresh_posts.FreshReviewPostsScanner",
        "teatree.loop.scanners.review_done_ack.ReviewDoneAckScanner",
        "teatree.loop.scanners.scanning_news.ScanningNewsScanner",
        "teatree.loop.scanners.slack_broadcasts.SlackBroadcastsScanner",
        "teatree.loop.scanners.slack_mentions.SlackMentionsScanner",
        "teatree.loop.scanners.slack_review_intent.SlackReviewIntentScanner",
        "teatree.loop.scanners.stale_tickets.StaleTicketsScanner",
        "teatree.loop.scanners.stuck_checkout_recheck.StuckCheckoutRecheckScanner",
        "teatree.loop.scanners.ticket_completion.TicketCompletionScanner",
        "teatree.loop.scanners.undelivered_notify.UndeliveredNotifyScanner",
        "teatree.loop.scanners.waiting_digest.WaitingDigestScanner",
        "teatree.loops.docs_refresh.loop.CadenceScanner",
        "teatree.user_secrets.claude_relogin.ClaudeLoginRenewalScanner",
    }
)


SCANNER_TRIGGERS: Mapping[str, Trigger] = {**FORGE_POLLERS, **dict.fromkeys(NOT_FORGE, Trigger.NOT_FORGE)}


def scanner_type_name(scanner: object) -> str:
    kind = type(scanner)
    return f"{kind.__module__}.{kind.__qualname__}"


def unclassified(types: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({name for name in types if name not in SCANNER_TRIGGERS}))
