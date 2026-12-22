"""Loop scanners expose signal collectors without importing unrelated implementations.

The tick dispatches their signals to mechanical actions or phase agents. Package
exports load on first access, so consumers of a single scanner or its signal types
only pay for their own dependencies.
"""

from typing import TYPE_CHECKING

from ._exports import PUBLIC_NAMES
from ._exports import __dir__ as __dir__
from ._exports import __getattr__ as __getattr__

if TYPE_CHECKING:
    from teatree.loop.scanners.active_tickets import ActiveTicketsScanner as ActiveTicketsScanner
    from teatree.loop.scanners.architectural_review import ArchitecturalReviewScanner as ArchitecturalReviewScanner
    from teatree.loop.scanners.artifact_eviction import ArtifactEvictionScanner as ArtifactEvictionScanner
    from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner as AskUserQuestionReplyScanner
    from teatree.loop.scanners.backlog_sweep import BacklogSweepScanner as BacklogSweepScanner
    from teatree.loop.scanners.base import Scanner as Scanner
    from teatree.loop.scanners.base import ScanSignal as ScanSignal
    from teatree.loop.scanners.board_reconcile import BoardReconcileScanner as BoardReconcileScanner
    from teatree.loop.scanners.db_backup import DbBackupScanner as DbBackupScanner
    from teatree.loop.scanners.dead_worktree_rows import DeadWorktreeRowScanner as DeadWorktreeRowScanner
    from teatree.loop.scanners.deferred_question_poster import (
        DeferredQuestionPosterScanner as DeferredQuestionPosterScanner,
    )
    from teatree.loop.scanners.gitlab_approvals import GitLabApprovalsScanner as GitLabApprovalsScanner
    from teatree.loop.scanners.gitlab_events import GitLabEventsScanner as GitLabEventsScanner
    from teatree.loop.scanners.incoming_events import IncomingEventsScanner as IncomingEventsScanner
    from teatree.loop.scanners.issue_disposition import IssueDispositionScanner as IssueDispositionScanner
    from teatree.loop.scanners.issue_intake import IssueIntakeScanner as IssueIntakeScanner
    from teatree.loop.scanners.mr_conflict import MrConflictJudge as MrConflictJudge
    from teatree.loop.scanners.mr_triage_scan import MrTriageScanner as MrTriageScanner
    from teatree.loop.scanners.my_prs import MyPrsScanner as MyPrsScanner
    from teatree.loop.scanners.notion_view import NotionViewScanner as NotionViewScanner
    from teatree.loop.scanners.outbound_audit import OutboundAuditScanner as OutboundAuditScanner
    from teatree.loop.scanners.pending_pr import PendingPrDrainScanner as PendingPrDrainScanner
    from teatree.loop.scanners.pending_tasks import PendingTasksScanner as PendingTasksScanner
    from teatree.loop.scanners.pr_approvals import PrApprovalScanner as PrApprovalScanner
    from teatree.loop.scanners.pr_sweep import PrSweepScanner as PrSweepScanner
    from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher as AutoReviewTaskDispatcher
    from teatree.loop.scanners.pr_sweep_adapters import CallCommandMergeKeystone as CallCommandMergeKeystone
    from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier as NullMergeNotifier
    from teatree.loop.scanners.pr_sweep_adapters import SlackMergeNotifier as SlackMergeNotifier
    from teatree.loop.scanners.pr_sweep_gitlab import ForgePrApiClient as ForgePrApiClient
    from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient as GlabPrApiClient
    from teatree.loop.scanners.provision_smoke import ProvisionSmokeScanner as ProvisionSmokeScanner
    from teatree.loop.scanners.pull_main_clone import PullMainCloneScanner as PullMainCloneScanner
    from teatree.loop.scanners.question_backlog_nag import QuestionBacklogNagScanner as QuestionBacklogNagScanner
    from teatree.loop.scanners.queued_task_freshness import QueuedTaskFreshnessScanner as QueuedTaskFreshnessScanner
    from teatree.loop.scanners.ratchet_staleness import RatchetStalenessScanner as RatchetStalenessScanner
    from teatree.loop.scanners.red_card import RedCardScanner as RedCardScanner
    from teatree.loop.scanners.resource_pressure import ResourcePressureScanner as ResourcePressureScanner
    from teatree.loop.scanners.review_done_ack import ReviewDoneAckScanner as ReviewDoneAckScanner
    from teatree.loop.scanners.review_nag import ReviewNagScanner as ReviewNagScanner
    from teatree.loop.scanners.review_request_merge_react import (
        ReviewRequestMergeReactScanner as ReviewRequestMergeReactScanner,
    )
    from teatree.loop.scanners.review_request_resume import ReviewRequestResumeScanner as ReviewRequestResumeScanner
    from teatree.loop.scanners.review_request_send import ReviewRequestSendScanner as ReviewRequestSendScanner
    from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge as ReviewedPrHeadJudge
    from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner as ReviewerPrsScanner
    from teatree.loop.scanners.scanning_news import ScanningNewsScanner as ScanningNewsScanner
    from teatree.loop.scanners.self_pr_review import ClaudeSelfPrReviewScanner as ClaudeSelfPrReviewScanner
    from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier as ForgeMrStateClassifier
    from teatree.loop.scanners.slack_broadcasts import BackendChannelHistoryFetcher as BackendChannelHistoryFetcher
    from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner as SlackBroadcastsScanner
    from teatree.loop.scanners.slack_mentions import SlackMentionsScanner as SlackMentionsScanner
    from teatree.loop.scanners.slack_review_intent import SlackReviewIntentScanner as SlackReviewIntentScanner
    from teatree.loop.scanners.snapshot_warmer import SnapshotWarmerScanner as SnapshotWarmerScanner
    from teatree.loop.scanners.stale_tickets import StaleTicketsScanner as StaleTicketsScanner
    from teatree.loop.scanners.stuck_checkout_recheck import StuckCheckoutRecheckScanner as StuckCheckoutRecheckScanner
    from teatree.loop.scanners.task_sweep import TaskSweepScanner as TaskSweepScanner
    from teatree.loop.scanners.ticket_completion import TicketCompletionScanner as TicketCompletionScanner
    from teatree.loop.scanners.ticket_dispositions import TicketDispositionScanner as TicketDispositionScanner
    from teatree.loop.scanners.triage_assessor import TriageAssessorScanner as TriageAssessorScanner
    from teatree.loop.scanners.undelivered_notify import UndeliveredNotifyScanner as UndeliveredNotifyScanner
    from teatree.loop.scanners.waiting_digest import WaitingDigestScanner as WaitingDigestScanner

__all__ = list(PUBLIC_NAMES)
