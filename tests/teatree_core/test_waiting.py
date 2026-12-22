"""Tests for the durable waiting-on-you gatherer."""

from dataclasses import replace
from datetime import timedelta

import pytest
from django.utils import timezone

from teatree.core.checking import owner_wait_items
from teatree.core.modelkit.owner_decision import HELD_PR_MARKER_PREFIX, AdminDecision
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.merge_audit import MergeAudit
from teatree.core.models.merge_clear import ClearRequest, MergeClear
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_assignment import ReviewAssignment, ReviewIntent
from teatree.core.models.ticket import Ticket
from teatree.core.models.waiting_item import WaitingItem
from teatree.core.waiting import WaitingKind, format_age, gather_owner_waiting, gather_waiting
from tests._owner_channel import OWNER_DECISION, owner_card


def _kinds(overlay: str = "") -> list[str]:
    return [entry.kind for entry in gather_waiting(overlay)]


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestGatherWaiting:
    def test_owner_list_excludes_factory_waits_and_legacy_cards(self) -> None:
        owner = DeferredQuestion.record("May I change the design?", card=owner_card())
        DeferredQuestion.objects.create(question="Legacy?", audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        DeferredQuestion.record("Internal repair?", card=None)
        WaitingItem.objects.add("Review the queue")

        assert [entry.row_id for entry in gather_owner_waiting()] == [owner.pk]

    def test_owner_list_excludes_an_internal_row_even_when_it_carries_an_owner_card(self) -> None:
        card = owner_card()
        DeferredQuestion.objects.create(
            question="Internal repair with a card?",
            audience=DeferredQuestion.Audience.INTERNAL,
            evidence=card.to_evidence(),
            options_json=card.options_json(),
        )
        owner = DeferredQuestion.record("May I change the design?", card=card)

        assert [entry.row_id for entry in gather_owner_waiting()] == [owner.pk]

    def test_owner_list_includes_a_product_scope_card_and_marks_a_held_pr_owner_only(self) -> None:
        scope = DeferredQuestion.objects.create(
            question="Which product scope?",
            dedupe_marker="planning:1:scope",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence=owner_card(AdminDecision.PRODUCT_SCOPE).to_evidence(),
            options_json=owner_card(AdminDecision.PRODUCT_SCOPE).options_json(),
        )
        held = DeferredQuestion.record(
            "May I release this held pull request?",
            card=owner_card(),
            dedupe_marker=f"{HELD_PR_MARKER_PREFIX}one",
        )

        assert [(entry.row_id, entry.owner_only) for entry in gather_owner_waiting()] == [
            (scope.pk, False),
            (held.pk, True),
        ]

    def test_empty_when_nothing_pending(self) -> None:
        assert gather_waiting("") == []

    def test_pending_question_is_gathered(self) -> None:
        DeferredQuestion.record("what region should I deploy to?", **OWNER_DECISION)
        entries = gather_waiting("")
        assert [e.kind for e in entries] == [WaitingKind.QUESTION]
        assert "region" in entries[0].ref

    def test_only_the_owner_question_is_waiting_on_you(self) -> None:
        DeferredQuestion.record("what region should I deploy to?", **OWNER_DECISION)
        DeferredQuestion.record("repair-halt on coding: investigate?")

        entries = gather_waiting("")

        assert [e.kind for e in entries] == [WaitingKind.QUESTION]
        assert "region" in entries[0].ref

    def test_question_carries_its_card_subject_and_row_id(self) -> None:
        card = replace(owner_card(AdminDecision.ARCHITECTURE), subject="https://github.com/o/r/pull/31")
        row = DeferredQuestion.record("May I merge this pull request?", card=card, dedupe_marker="planning:1:merge")

        [entry] = gather_waiting("")

        assert entry.url == card.subject
        assert entry.row_id == row.pk
        assert entry.owner_only is False

    def test_a_subject_that_is_not_a_link_is_not_offered_as_one(self) -> None:
        DeferredQuestion.record("Do you approve this change?", card=replace(owner_card(), subject="directive:7"))

        [entry] = gather_waiting("")
        [owner_entry] = gather_owner_waiting()

        assert entry.url == owner_entry.url == ""

    def test_unreadable_owner_card_remains_owner_only(self) -> None:
        row = DeferredQuestion.objects.create(
            question="Can I continue?", audience=DeferredQuestion.Audience.ADMIN_QUESTION
        )

        [entry] = gather_waiting("")

        assert entry.row_id == row.pk
        assert entry.owner_only is True

    def test_manual_item_is_gathered(self) -> None:
        WaitingItem.objects.add("chase the finance sign-off")
        entries = gather_waiting("")
        assert [e.kind for e in entries] == [WaitingKind.MANUAL]
        assert entries[0].ref == "chase the finance sign-off"

    def test_pending_review_request_is_gathered(self) -> None:
        ReviewAssignment.record(
            ReviewIntent(
                mr_url="https://github.com/o/r/pull/7",
                user_id="u1",
                channel="C1",
                slack_ts="1.1",
                trigger="reaction",
                overlay="teatree",
            )
        )
        entries = gather_waiting("teatree")
        assert [e.kind for e in entries] == [WaitingKind.REVIEW_REQUEST]
        assert entries[0].url == "https://github.com/o/r/pull/7"

        assert owner_wait_items(overlay_slug="teatree") == []

    def test_review_request_older_than_two_weeks_expires_from_waiting_inventory(self) -> None:
        assignment = ReviewAssignment.record(
            ReviewIntent(
                mr_url="https://github.com/o/r/pull/7",
                user_id="u1",
                channel="C1",
                slack_ts="1.1",
                trigger="reaction",
                overlay="teatree",
            )
        )
        ReviewAssignment.objects.filter(pk=assignment.pk).update(observed_at=timezone.now() - timedelta(days=15))

        assert WaitingKind.REVIEW_REQUEST not in _kinds("teatree")

    def test_approved_pr_without_clear_is_merge_authorization(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/41")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://github.com/o/r/pull/9", repo="o/r", iid="9"
        )
        pr.request_review()
        pr.approve()
        pr.save()
        entries = gather_waiting("teatree")
        assert [e.kind for e in entries] == [WaitingKind.MERGE_AUTHORIZATION]
        assert entries[0].url == "https://github.com/o/r/pull/9"
        assert owner_wait_items(overlay_slug="teatree") == []


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestResolvingClearsEntryByConstruction:
    def test_answering_a_question_removes_its_entry(self) -> None:
        question = DeferredQuestion.record("deploy now?", **OWNER_DECISION)
        assert WaitingKind.QUESTION in _kinds()  # present before
        DeferredQuestion.consume(question.pk, answer="yes")
        assert WaitingKind.QUESTION not in _kinds()  # absent after

    def test_covering_clear_removes_the_merge_authorization_entry(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/42")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://github.com/o/r/pull/10", repo="o/r", iid="10"
        )
        pr.request_review()
        pr.approve()
        pr.save()
        assert WaitingKind.MERGE_AUTHORIZATION in _kinds("teatree")  # present before

        MergeClear.issue(
            ClearRequest(
                pr_id=10,
                slug="o/r",
                reviewed_sha="a" * 40,
                reviewer_identity="cold-reviewer",
                ticket=ticket,
            )
        )
        assert WaitingKind.MERGE_AUTHORIZATION not in _kinds("teatree")  # absent after

    def test_substrate_clear_without_human_authorizer_keeps_merge_wait_visible(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/430")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://github.com/o/r/pull/430", repo="o/r", iid="430"
        )
        pr.request_review()
        pr.approve()
        pr.save()
        MergeClear.objects.create(
            ticket=ticket,
            pr_id=430,
            slug="o/r",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
        )

        assert WaitingKind.MERGE_AUTHORIZATION in _kinds("teatree")

    def test_resolving_a_manual_item_removes_its_entry(self) -> None:
        item = WaitingItem.objects.add("call the courier")
        assert WaitingKind.MANUAL in _kinds()
        WaitingItem.objects.resolve(item.pk)
        assert WaitingKind.MANUAL not in _kinds()


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestOverlayScoping:
    def test_specific_overlay_excludes_other_overlays_pr(self) -> None:
        ticket = Ticket.objects.create(overlay="other", issue_url="https://x/43")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="other", url="https://github.com/o/r/pull/11", repo="o/r", iid="11"
        )
        pr.request_review()
        pr.approve()
        pr.save()
        assert _kinds("teatree") == []
        assert _kinds("other") == [WaitingKind.MERGE_AUTHORIZATION]

    def test_empty_overlay_includes_every_overlay(self) -> None:
        ticket = Ticket.objects.create(overlay="other", issue_url="https://x/44")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="other", url="https://github.com/o/r/pull/12", repo="o/r", iid="12"
        )
        pr.request_review()
        pr.approve()
        pr.save()
        assert _kinds("") == [WaitingKind.MERGE_AUTHORIZATION]


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestCoveringClearHonorsTicketlessRepoScopedAndSupersede:
    """The covering-CLEAR match honours ticket-less CLEARs, repo scoping, and supersede."""

    def _approved_pr(self, *, repo: str = "o/r", iid: str = "5") -> tuple[Ticket, PullRequest]:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/50")
        pr = PullRequest.objects.create(
            ticket=ticket,
            overlay="teatree",
            url=f"https://github.com/{repo}/pull/{iid}",
            repo=repo,
            iid=iid,
        )
        pr.request_review()
        pr.approve()
        pr.save()
        return ticket, pr

    def test_ticketless_repo_matching_clear_covers(self) -> None:
        """A ticket-less ``t3 ticket clear`` for the PR's repo suppresses the nag (RED pre-fix)."""
        _ticket, _pr = self._approved_pr()
        MergeClear.issue(
            ClearRequest(pr_id=5, slug="o/r", reviewed_sha="a" * 40, reviewer_identity="cold-reviewer", ticket=None)
        )
        assert WaitingKind.MERGE_AUTHORIZATION not in _kinds("teatree")

    def test_clear_for_a_different_repo_does_not_cover(self) -> None:
        """A ticket-linked CLEAR with the same pr_id but a FOREIGN repo must NOT cover (RED pre-fix)."""
        ticket, _pr = self._approved_pr()
        MergeClear.issue(
            ClearRequest(
                pr_id=5, slug="other/repo", reviewed_sha="a" * 40, reviewer_identity="cold-reviewer", ticket=ticket
            )
        )
        assert WaitingKind.MERGE_AUTHORIZATION in _kinds("teatree")

    def test_superseded_by_merge_clear_does_not_cover(self) -> None:
        """An orphaned CLEAR whose (slug, pr_id) already merged is superseded — surfaced, not covered (RED pre-fix)."""
        ticket, _pr = self._approved_pr()
        # The live-but-orphaned CLEAR: ticket-linked, repo-matching, actionable —
        # it clears every pre-supersede check, so ONLY the shared supersede
        # predicate keeps it from falsely covering the PR.
        MergeClear.issue(
            ClearRequest(pr_id=5, slug="o/r", reviewed_sha="a" * 40, reviewer_identity="cold-reviewer", ticket=ticket)
        )
        merged = MergeClear.issue(
            ClearRequest(pr_id=5, slug="o/r", reviewed_sha="b" * 40, reviewer_identity="cold-reviewer", ticket=ticket)
        )
        merged.consumed_at = merged.issued_at
        merged.save(update_fields=["consumed_at"])
        MergeAudit.objects.create(clear=merged, merged_sha="b" * 40, required_checks_status="green")
        assert WaitingKind.MERGE_AUTHORIZATION in _kinds("teatree")

    def test_non_superseded_ticket_linked_clear_still_covers(self) -> None:
        """Positive control: a live ticket-linked repo-matching CLEAR still suppresses the nag."""
        ticket, _pr = self._approved_pr()
        MergeClear.issue(
            ClearRequest(pr_id=5, slug="o/r", reviewed_sha="a" * 40, reviewer_identity="cold-reviewer", ticket=ticket)
        )
        assert WaitingKind.MERGE_AUTHORIZATION not in _kinds("teatree")


class TestFormatAge:
    def test_days(self) -> None:
        assert format_age(timedelta(days=2, hours=3)) == "2d"

    def test_hours(self) -> None:
        assert format_age(timedelta(hours=5)) == "5h"

    def test_minutes(self) -> None:
        assert format_age(timedelta(minutes=7)) == "7m"

    def test_just_now(self) -> None:
        assert format_age(timedelta(seconds=10)) == "now"
