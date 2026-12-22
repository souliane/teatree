"""The review and merge-guardrail facet.

Owns its logic outright rather than routing it: the auto-merge guardrails are a
policy — which channel, which target branch, whose unanswered comment, which
ticket state — and the ordering between them is the decision. ``overlay.py``
composes this facet; it does not arbitrate merges.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import TYPE_CHECKING, override

import httpx

from teatree.core.evidence.e2e_need import E2eAssessment
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.overlays.review import RepoFixMode
from teatree.core.review.mr_outcome import OutcomeRecord, outcome_record
from teatree.core.review.review_route import ReviewChannel, ReviewRoute
from teatree.deployment_mode import is_company
from teatree.merge_gates.merge_guard_data import MergeDataProvider
from teatree.merge_gates.merge_rules import MergeRuleReads, judge_merge
from teatree.merge_gates.ship_ci_reads import FACTORY_CI_READS_PER_TICK
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.e2e_path_facet import E2ePathHooks
from teatree.seam_default.repos import RepoOwner, declared_repos, repo_owner_for_slug, repo_review_for_slug

if TYPE_CHECKING:
    from types import ModuleType

    from django.db.models import QuerySet

    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.cli.review.authorize import LiveAuthorization
    from teatree.colleague_review.broadcast_links import BroadcastLinks
    from teatree.colleague_review.first_review_request import FirstReviewAsks
    from teatree.core.backend_factory import OverlayBackends
    from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
    from teatree.core.models import (
        ImplementedIssueMarker,
        IncomingEvent,
        MergeClear,
        ReviewRequestPost,
        Task,
        TaskAttempt,
        Ticket,
    )
    from teatree.core.overlay import OverlayBase
    from teatree.core.self_forge_identities import MergeRequestAuthor
    from teatree.loop.scanners.slack_broadcasts import MrStateClassifier
    from teatree.merge_critic.critic_lineage import MergeLineage
    from teatree.on_behalf_gate import OnBehalfContext
    from teatree.scan_signal import Scanner
    from teatree.ticket_intake.intake_start_gate import SkippedStart
    from teatree.types import RawAPIDict
    from teatree.utils.pr_ref import PrRef


class SecondOpinion:
    @staticmethod
    def assert_before_merge(*, clear: "MergeClear", slug: str, head: str) -> None:
        from teatree.merge_critic.second_opinion import assert_second_opinion

        assert_second_opinion(clear=clear, slug=slug, head=head)

    @staticmethod
    def refusal(target: str, action: str) -> str:
        from teatree.merge_critic.second_opinion import SecondOpinionHeldError, assert_not_blocked

        try:
            assert_not_blocked(target=target, action=action)
        except SecondOpinionHeldError as held:
            return str(held)
        return ""

    @staticmethod
    def assert_post_allowed(*, target: str, action: str) -> None:
        from teatree.merge_critic.second_opinion import assert_post_not_blocked

        assert_post_not_blocked(target=target, action=action)


class _MergeApproval:
    @staticmethod
    def assert_approved(ref: "PrRef", head: str) -> None:
        from teatree.approvals.admin_merge_approval import assert_approved

        assert_approved(ref, head)


class _MrCi:
    @staticmethod
    def with_head_pipeline(listed: "RawAPIDict") -> "RawAPIDict":
        from teatree.forge_client.gitlab_mr_state import with_head_pipeline

        return with_head_pipeline(listed)

    @staticmethod
    def reads_per_tick() -> int:
        return FACTORY_CI_READS_PER_TICK


class _LiveComments:
    @staticmethod
    def authorize(api: "GitLabAPI", repo: str, mr: int) -> tuple["LiveAuthorization", bool]:
        from teatree.colleague_review.live_review_comments import authorize_live_comment

        return authorize_live_comment(api, repo, mr)


class _MergeLineage:
    @staticmethod
    def read(ticket: "Ticket", head: str) -> "MergeLineage":
        from teatree.merge_critic.critic_lineage import MergeLineage

        return MergeLineage.read(ticket, head)


def _intake() -> "ModuleType":
    from teatree.started_tickets import intake

    return intake


class _ReviewIntakeHooks(E2ePathHooks):
    @staticmethod
    def posts_first_review_requests() -> bool:
        from teatree.colleague_review import first_review_request

        return first_review_request.posts_first_review_requests(FACTORY_OVERLAY)

    @staticmethod
    def first_review_requests() -> "FirstReviewAsks":
        from teatree.colleague_review import first_review_request

        return first_review_request.FirstReviewAsks(FACTORY_OVERLAY)

    @staticmethod
    def owned_urls(urls: Iterable[str]) -> list[str]:
        from teatree.colleague_review import broadcast_ownership

        return broadcast_ownership.owned_urls(urls)

    @staticmethod
    def intake_refusal(issue: "RawAPIDict") -> str:
        from teatree.ticket_intake import factory_presence

        return factory_presence.intake_refusal(issue, FACTORY_OVERLAY)

    @staticmethod
    def is_admin_login(login: str) -> bool:
        from teatree.ops.models.operator import Operator, OperatorRoleError

        try:
            return bool(login.strip()) and bool(Operator.objects.named_admin(login))
        except OperatorRoleError:
            return False

    @staticmethod
    def intake_assignee_scope() -> tuple[tuple[str, ...], tuple[str, ...] | None]:
        from teatree.ticket_intake import factory_presence

        return factory_presence.factory_assignee_scope()

    @staticmethod
    def intake_holds(overlay_name: str, max_concurrent: int) -> str:
        return _intake().started_work_holds_intake(overlay_name, max_concurrent)

    @staticmethod
    def intake_free_seats(overlay_name: str, max_concurrent: int) -> int:
        return _intake().free_seats(overlay_name, max_concurrent)

    @staticmethod
    def intake_unclaimed_holders(overlay_name: str, max_concurrent: int) -> "list[Ticket]":
        return _intake().unclaimed_holders(overlay_name, max_concurrent)

    @staticmethod
    def unparked_holders(holders: "QuerySet[ImplementedIssueMarker]") -> "QuerySet[ImplementedIssueMarker]":
        return _intake().parked_tickets().unparked(holders)

    @staticmethod
    def broadcast_links(urls: Sequence[str], classify: "MrStateClassifier") -> "BroadcastLinks":
        from teatree.colleague_review import broadcast_links

        return broadcast_links.read_links(urls, classify)

    @staticmethod
    def skipped_start_proposals() -> "list[SkippedStart]":
        from teatree.ticket_intake import intake_start_gate

        return intake_start_gate.skipped_start_proposals()

    @staticmethod
    def start_or_requeue_skipped(url: str, *, verb: str) -> tuple[bool, str]:
        from teatree.ticket_intake import intake_start_gate

        refused = (False, "not a skipped start proposal whose skip marker the owner's answer wrote; nothing changed")
        if verb == "requeue":
            return (True, "queued") if intake_start_gate.requeue_skipped_start(url) else refused
        try:
            task = intake_start_gate.start_ordered_issue(url)
        except (intake_start_gate.StartRefusedError, intake_start_gate.StartNotCreatedError) as failed:
            return False, f"no ticket was started ({failed})"
        return True, f"ticket #{task.ticket_id}, planning task #{task.pk}"

    @staticmethod
    def start_on_standing_yes(
        ticket: "Ticket",
        issue: "RawAPIDict | None" = None,
        *,
        throttled: bool = False,
        checked: bool = False,
        dry_run: bool = False,
    ) -> bool:
        from teatree.ticket_intake import standing_start

        return standing_start.start_on_standing_yes(
            ticket, issue, throttled=throttled, checked=checked, dry_run=dry_run
        )

    @staticmethod
    def start_linked_issue(url: str, *, by: str) -> "Task | str":
        """Start the issue an admin's own Slack message links, in that admin's name; else why it cannot."""
        from teatree.core.models.ticket_start_record import StartSource
        from teatree.ticket_intake import intake_start_gate

        try:
            return intake_start_gate.start_issue(url, approved_by=by, source=StartSource.ADMIN_MESSAGE)
        except (intake_start_gate.StartRefusedError, intake_start_gate.StartNotCreatedError) as refused:
            return str(refused)

    @staticmethod
    def not_ours_to_fix(url: str, author: str, *, authorship: "MergeRequestAuthor | None" = None) -> bool:
        from teatree.approvals import owner_approval

        return owner_approval.a_persons_factory_mr(url, author, authorship=authorship)

    @staticmethod
    def owns_forge_item(payload: "RawAPIDict") -> bool:
        from teatree.ticket_intake import factory_instance

        return factory_instance.owns(payload)

    @staticmethod
    def instance_labels(labels: list[str]) -> list[str]:
        from teatree.ticket_intake import factory_instance

        return factory_instance.with_box_label(labels)


class _ReviewGateHooks(_ReviewIntakeHooks):
    live_comments = _LiveComments()
    merge_approval = _MergeApproval()
    merge_lineage = _MergeLineage()
    mr_ci = _MrCi()
    second_opinion = SecondOpinion()

    @staticmethod
    def merge_scope(slug: str) -> AbstractContextManager[None]:
        from teatree.approvals.owner_merge_scope import owner_merge_scope

        return owner_merge_scope(slug)

    @staticmethod
    def owner_voice_forbidden_on(action: str, context: "OnBehalfContext | None") -> bool:
        from teatree.approvals.self_maintained import owner_voice_forbidden_on as forbidden

        return forbidden(action, context)

    @staticmethod
    def reacting_for_ticket(ticket: "Ticket") -> AbstractContextManager[None]:
        from teatree.approvals.self_maintained import reacting_for_ticket as scope

        return scope(ticket)

    @staticmethod
    def admits_incoming_event(event: "IncomingEvent") -> bool:
        from teatree.source_activity.events import admits_incoming_event

        return admits_incoming_event(event)

    @staticmethod
    def clear_held_by_critic(clear: "MergeClear", *, cutoff: datetime) -> bool:
        from teatree.merge_critic.critic_rounds import held_by_the_merge_critic

        return held_by_the_merge_critic(clear, cutoff=cutoff)

    @staticmethod
    def coding_self_check() -> list[str]:
        from teatree.merge_critic.critic_contract import coding_self_check

        return coding_self_check()

    @staticmethod
    def hand_merge_record(ref: "PrRef", merged_sha: str, recorded_by: str) -> bool:
        from teatree.forge_writer.hand_merge_recording import record_hand_merge

        return record_hand_merge(ref, merged_sha, recorded_by)

    @staticmethod
    def approve_after_review(ticket: "Ticket", pr_url: str, head: str) -> OutcomeRecord:
        from teatree.approvals.owner_reviewer import approve_on_record

        outcome = approve_on_record(ticket, pr_url, head)
        return outcome_record(outcome.state, outcome.reason)

    @staticmethod
    def hold_or_arm_review(task: "Task", *, phase: str) -> "TaskAttempt | None":
        from teatree.merge_gates.merge_request_review_head import hold_or_arm_review

        return hold_or_arm_review(task, phase=phase)

    @staticmethod
    def open_thread_activity(discussions: "list[RawAPIDict]", url: str) -> tuple[int, int] | None:
        from teatree.source_activity.findings import open_thread_activity

        return open_thread_activity(discussions, url)

    @staticmethod
    def red_mr_fix_note(kind: str, url: str) -> str:
        from teatree.core.models import RedMrFixAttempt
        from teatree.source_activity.findings import open_threads_brief

        return open_threads_brief(url) if kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS else ""

    @staticmethod
    def prior_rounds_block(ticket: "Ticket", head: str) -> str:
        from teatree.merge_critic.critic_contract import prior_rounds_block

        return prior_rounds_block(ticket, head)

    @staticmethod
    def review_group_mention(messaging: "MessagingBackend", channel_id: str) -> str:
        from teatree.colleague_review.review_nag_mention import review_group_mention

        return review_group_mention(FACTORY_OVERLAY, messaging, channel_id)

    @staticmethod
    def review_nag_text(
        post: "ReviewRequestPost", messaging: "MessagingBackend", identities: "Collection[str]"
    ) -> tuple[str, str]:
        from teatree.colleague_review.review_ping import MentionlessPingError, review_nag_text

        try:
            return review_nag_text(overlay=FACTORY_OVERLAY, post=post, messaging=messaging, identities=identities), ""
        except MentionlessPingError as unmentioned:
            return "", str(unmentioned)

    @staticmethod
    def self_review_author(host: "CodeHostBackend") -> str:
        from teatree.approvals.self_review_author import self_review_author

        return self_review_author(host)

    @staticmethod
    def target_merge_reason(worktree: str, target: str) -> str:
        from teatree.seam_default.playwright_pin import target_merge_reason

        return target_merge_reason(worktree, target)

    @staticmethod
    def ticket_repo_exempt_from_mandatory_e2e(overlay: "OverlayBase", ticket: "Ticket") -> bool:
        from teatree.merge_gates.mandatory_e2e_ticket_repos import repo_is_exempt_from_mandatory_e2e

        return repo_is_exempt_from_mandatory_e2e(overlay, ticket)

    @staticmethod
    def verification_self_check() -> list[str]:
        from teatree.merge_critic.critic_contract import verification_self_check

        return verification_self_check()

    @staticmethod
    def waived_critic_items(ticket: "Ticket") -> frozenset[str]:
        from teatree.ops.models import CriticItemWaiver

        return CriticItemWaiver.waived_slugs(ticket)

    @staticmethod
    def warn_before_push(*, repo: str, remote: str, branch: str) -> None:
        from teatree.mutant_table.push_advisory import warn_before_push

        warn_before_push(repo=repo, remote=remote, branch=branch)


class _DefaultReviewHooks(_ReviewGateHooks):
    """Review / merge / customer-display concern."""

    _merge_data_provider: MergeDataProvider | None = None
    _merge_rule_reads: MergeRuleReads | None = None

    @override
    def merge_candidate_repo_slugs(self) -> list[str]:
        return list(declared_repos().project_paths)

    def review_handover_link(self, reply: "RawAPIDict", urls: "Sequence[str]") -> str:
        from teatree.colleague_review.review_handover import handed_over_link

        return handed_over_link(reply, urls, self.config.review_handover)

    @override
    def repo_project_paths(self) -> dict[str, str]:
        return declared_repos().project_path_by_name

    @override
    def repo_owner_for_slug(self, slug: str) -> RepoOwner:
        # Some repositories have a slower review schedule, so they wait longer before a re-ping.
        return repo_owner_for_slug(slug)

    @override
    def review_exclusion(self, merge_request: "RawAPIDict") -> str:
        from teatree.approvals.devops_owned import review_exclusion as devops_review_exclusion

        return devops_review_exclusion(merge_request)

    @override
    def operator_identity_aliases(self) -> list[str]:
        from teatree.ops.models import Operator
        from teatree.ops.models.operator import OperatorRoleError

        if is_company():
            holder = Operator.objects.merge_account_handle()
            return [holder] if holder else []
        # A personal instance needs no merge pool to name its person: the one admin is them, ahead of any other.
        try:
            owner = Operator.objects.named_admin().gitlab_handle
        except OperatorRoleError:
            return []
        return [owner, *(handle for handle in Operator.objects.admin_handles() if handle != owner)]

    @override
    def independent_reviewer_handles(self) -> list[str]:
        from teatree.ops.models import Operator

        return list(Operator.objects.admin_handles())

    @override
    def repo_fix_mode(self, repo: str) -> RepoFixMode:
        from teatree.approvals.self_maintained import is_self_maintained

        return RepoFixMode.FIX if is_self_maintained(repo) else RepoFixMode.REPORT

    @override
    def review_route(self, slug: str) -> ReviewRoute:
        return repo_review_for_slug(slug)

    @override
    def review_request_channels(self) -> tuple[ReviewChannel, ...]:
        return declared_repos().review_request_channels

    @override
    def mandatory_e2e_repo_slugs(self) -> tuple[str, ...]:
        # Only the repositories the instance lists for the mandatory-E2E gate; the others are outside it.
        # Core reads this list; a ticket with no repo slug or worktree keeps the classifier.
        return declared_repos().mandatory_e2e_project_paths

    @override
    def e2e_bypass_allowed(self) -> bool:
        return True

    @override
    def e2e_bypass_allowed_for(self, ticket: "Ticket") -> bool:
        """A bypass counts only on a ticket whose dod override already carries a recorded reason."""
        from teatree.core.gates.dod_gate import override_reason

        return bool(override_reason(ticket))

    @override
    def get_followup_scanners(self, backend: "OverlayBackends") -> "list[Scanner]":
        from teatree.seam_default.followup_jobs import factory_followup_scanners

        return factory_followup_scanners(backend)

    @override
    def assess_e2e_need(
        self, changes: Mapping[str, str], *, repositories: Collection[str] = ()
    ) -> E2eAssessment | None:
        from teatree.merge_gates.e2e_need_assessor import assess

        return assess(changes, repositories=repositories)

    def can_auto_merge(self, *, target_ref: str, thread_ref: str) -> MergeGuard:
        """The repository's merge rules for a merge approved in a review thread; the first that holds the merge wins."""
        return self._judged_merge(target_ref, thread_ref, in_thread=True)

    def loop_merge_guard(self, mr_url: str) -> MergeGuard:
        """The repository's merge rules for a merge the loop runs on its own: no thread, so no channel to judge."""
        return self._judged_merge(mr_url, mr_url, in_thread=False)

    def _judged_merge(self, target_ref: str, thread_ref: str, *, in_thread: bool) -> MergeGuard:
        from teatree.merge_gates.merge_guard_live import LiveMergeDataProvider
        from teatree.merge_gates.merge_rule_reads import ForgeMergeRuleReads

        provider = self._merge_data_provider or LiveMergeDataProvider()
        try:
            ctx = provider.get_context(target_ref, thread_ref)
        except (RuntimeError, httpx.HTTPError, ValueError) as exc:
            return MergeGuard(
                allowed=False,
                escalate=True,
                reason=f"could not resolve merge context ({type(exc).__name__}): {exc}",
            )
        return judge_merge(
            ctx,
            partner_channels=self.config.get_partner_channels(),
            reads=self._merge_rule_reads or ForgeMergeRuleReads(),
            in_thread=in_thread,
        )
