"""Resolve public scanner names only when the package consumer accesses them."""

import sys
from importlib import import_module

_PACKAGE = "teatree.loop.scanners"
_MODULE_FOR_EXPORT = {
    "ActiveTicketsScanner": "active_tickets",
    "ArchitecturalReviewScanner": "architectural_review",
    "ArtifactEvictionScanner": "artifact_eviction",
    "AskUserQuestionReplyScanner": "askuserquestion_reply",
    "AutoReviewTaskDispatcher": "pr_sweep_adapters",
    "BackendChannelHistoryFetcher": "slack_broadcasts",
    "BacklogSweepScanner": "backlog_sweep",
    "BoardReconcileScanner": "board_reconcile",
    "CallCommandMergeKeystone": "pr_sweep_adapters",
    "ClaudeSelfPrReviewScanner": "self_pr_review",
    "DbBackupScanner": "db_backup",
    "DeadWorktreeRowScanner": "dead_worktree_rows",
    "DeferredQuestionPosterScanner": "deferred_question_poster",
    "ForgeMrStateClassifier": "slack_broadcast_mr_classifier",
    "ForgePrApiClient": "pr_sweep_gitlab",
    "GitLabApprovalsScanner": "gitlab_approvals",
    "GitLabEventsScanner": "gitlab_events",
    "GlabPrApiClient": "pr_sweep_gitlab",
    "IncomingEventsScanner": "incoming_events",
    "IssueDispositionScanner": "issue_disposition",
    "IssueIntakeScanner": "issue_intake",
    "MrConflictJudge": "mr_conflict",
    "MrTriageScanner": "mr_triage_scan",
    "MyPrsScanner": "my_prs",
    "NotionViewScanner": "notion_view",
    "NullMergeNotifier": "pr_sweep_adapters",
    "OutboundAuditScanner": "outbound_audit",
    "PendingPrDrainScanner": "pending_pr",
    "PendingTasksScanner": "pending_tasks",
    "PrApprovalScanner": "pr_approvals",
    "PrSweepScanner": "pr_sweep",
    "ProvisionSmokeScanner": "provision_smoke",
    "PullMainCloneScanner": "pull_main_clone",
    "QuestionBacklogNagScanner": "question_backlog_nag",
    "QueuedTaskFreshnessScanner": "queued_task_freshness",
    "RatchetStalenessScanner": "ratchet_staleness",
    "RedCardScanner": "red_card",
    "ResourcePressureScanner": "resource_pressure",
    "ReviewDoneAckScanner": "review_done_ack",
    "ReviewNagScanner": "review_nag",
    "ReviewRequestMergeReactScanner": "review_request_merge_react",
    "ReviewRequestResumeScanner": "review_request_resume",
    "ReviewRequestSendScanner": "review_request_send",
    "ReviewedPrHeadJudge": "reviewed_pr_head",
    "ReviewerPrsScanner": "reviewer_prs",
    "ScanSignal": "base",
    "Scanner": "base",
    "ScanningNewsScanner": "scanning_news",
    "SlackBroadcastsScanner": "slack_broadcasts",
    "SlackMentionsScanner": "slack_mentions",
    "SlackMergeNotifier": "pr_sweep_adapters",
    "SlackReviewIntentScanner": "slack_review_intent",
    "SnapshotWarmerScanner": "snapshot_warmer",
    "StaleTicketsScanner": "stale_tickets",
    "StuckCheckoutRecheckScanner": "stuck_checkout_recheck",
    "TaskSweepScanner": "task_sweep",
    "TicketCompletionScanner": "ticket_completion",
    "TicketDispositionScanner": "ticket_dispositions",
    "TriageAssessorScanner": "triage_assessor",
    "UndeliveredNotifyScanner": "undelivered_notify",
    "WaitingDigestScanner": "waiting_digest",
}

PUBLIC_NAMES = list(_MODULE_FOR_EXPORT)


def __getattr__(name: str) -> object:
    if (module := _MODULE_FOR_EXPORT.get(name)) is None:
        message = f"module {_PACKAGE!r} has no attribute {name!r}"
        raise AttributeError(message)
    value = getattr(import_module(f"{_PACKAGE}.{module}"), name)
    setattr(sys.modules[_PACKAGE], name, value)
    return value


def __dir__() -> list[str]:
    return sorted(set(vars(sys.modules[_PACKAGE])).union(PUBLIC_NAMES))
