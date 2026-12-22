"""The merge request card: what the push-to-merge time was made of, and the chain artifacts a person made."""

from dataclasses import replace

import pytest
from django.test import TestCase

from teatree.core.models import MergeAudit, MergeClear, RedMrFixAttempt, Rubric, Ticket
from teatree.scorecard.badges import mr_badges
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.mr_card import MrCard, MrFacts, build_mr_card
from tests._scorecard_kit import at, ticket

_URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/700"
_SLUG = "example-group/tooling/example-factory"


def _facts(**changes: object) -> MrFacts:
    base = MrFacts(
        url=_URL,
        title="Show the delivery date in the cart",
        merged_at=at(30),
        version_times=(at(20), at(26)),
        review_requested_at=at(21),
        first_reviewer_action_at=at(25),
    )
    return replace(base, **changes)


@pytest.mark.django_db
class TestThePushToMergeTimeIsSplitByClass(TestCase):
    def test_the_review_wait_is_external_and_the_rest_of_the_wait_is_unclassified(self) -> None:
        card = build_mr_card(ticket=ticket(700, state=Ticket.State.MERGED), facts=_facts())

        assert card.push_to_merge_hours == pytest.approx(10.0)
        assert card.hours[CauseClass.EXTERNAL_REVIEW] == pytest.approx(4.0)
        assert card.hours[CauseClass.UNCLASSIFIED] == pytest.approx(6.0)
        assert card.scored_hours == pytest.approx(0.0)
        assert card.review_wait == (at(21), at(25))

    def test_one_head_moves_after_the_first_reviewer_action(self) -> None:
        card = build_mr_card(ticket=ticket(701, state=Ticket.State.MERGED), facts=_facts())

        assert card.head_moves_after_review == 1

    def test_ci_red_heads_and_rework_rounds_come_from_the_fix_round_ledger(self) -> None:
        row = ticket(702, state=Ticket.State.MERGED)
        RedMrFixAttempt.objects.create(pr_url=_URL, head_sha="a" * 40, kind=RedMrFixAttempt.Kind.CI_RED)
        RedMrFixAttempt.objects.create(pr_url=_URL, head_sha="b" * 40, kind=RedMrFixAttempt.Kind.CI_RED)
        RedMrFixAttempt.objects.create(pr_url=_URL, head_sha="b" * 40, kind=RedMrFixAttempt.Kind.REVIEW_FINDINGS)

        card = build_mr_card(ticket=row, facts=_facts())

        assert (card.ci_red_heads, card.rework_rounds) == (2, 3)

    def test_a_merge_outside_the_keystone_has_no_cleared_to_merged_time(self) -> None:
        card = build_mr_card(ticket=ticket(703, state=Ticket.State.MERGED), facts=_facts())

        assert card.cleared_to_merged_hours is None
        assert "cleared to merged n/a (merged outside the keystone)" in card.one_line()


@pytest.mark.django_db
class TestTheKeystoneChain(TestCase):
    def test_cleared_to_merged_hours_and_a_hand_session_clearance_are_read_from_the_chain(self) -> None:
        row = ticket(704, state=Ticket.State.MERGED)
        clear = MergeClear.objects.create(
            ticket=row,
            pr_id=700,
            slug=_SLUG,
            reviewed_sha="a" * 40,
            reviewer_identity="second-cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
            actor_kind=MergeClear.ActorKind.HAND_SESSION,
        )
        MergeClear.objects.filter(pk=clear.pk).update(issued_at=at(27))
        audit = MergeAudit.objects.create(clear=clear, merged_sha="b" * 40, required_checks_status="success")
        MergeAudit.objects.filter(pk=audit.pk).update(merged_at=at(29))

        card = build_mr_card(ticket=row, facts=_facts())

        assert card.cleared_to_merged_hours == pytest.approx(2.0)
        assert card.keystone_human_touches == 1


@pytest.mark.django_db
class TestTheChainArtifactsMadeByHand(TestCase):
    def test_a_merge_request_with_no_recorded_artifacts_shows_none_by_hand(self) -> None:
        card = build_mr_card(ticket=ticket(705, state=Ticket.State.MERGED), facts=_facts())

        assert card.chain_by_hand == ()

    def test_a_rubric_and_a_waiver_recorded_with_no_task_running_show_two(self) -> None:
        row = ticket(706, state=Ticket.State.MERGED)
        rubric = Rubric.objects.create(ticket=row)
        Rubric.objects.filter(pk=rubric.pk).update(created_at=at(22))
        row.merge_extra(
            set_keys={"rubric_waivers": [{"text_hash": "h", "waived_by": "owner", "waived_at": at(23).isoformat()}]}
        )

        card = build_mr_card(ticket=row, facts=_facts())

        assert card.chain_by_hand == ("rubric", "waiver")
        assert "2 chain artifacts by hand" in card.one_line()


def _plain_card(**changes: object) -> MrCard:
    hours = {cause.value: 0.0 for cause in CauseClass}
    base = MrCard(
        url=_URL,
        title="Show the delivery date in the cart",
        ticket_id=700,
        pushed_at=at(20),
        merged_at=at(22.5),
        hours=hours | {"factory": 1.7, "unclassified": 0.9},
        review_wait=None,
        version_times=(at(20),),
        ci_red_heads=0,
        rework_rounds=0,
        head_moves_after_review=0,
        cleared_to_merged_hours=None,
        keystone_human_touches=0,
        chain_by_hand=(),
    )
    return replace(base, **changes)


def _flat(rows: list[list[dict[str, str]]]) -> list[tuple[str, str, str]]:
    return [(badge["label"], badge["value"], badge["tone"]) for row in rows for badge in row]


class TestTheSentenceOtherConsumersReadIsUnchanged:
    def test_the_one_line_stays_word_for_word(self) -> None:
        assert _plain_card().one_line() == (
            "Scorecard MR example-factory!700: push to merge 2.5 h "
            "(factory 1.7, own infra 0.0, review wait 0.0, external 0.0, unclassified 0.9); "
            "0 CI-red heads; 0 fix rounds; 0 head moves after review; "
            "cleared to merged n/a (merged outside the keystone); 0 keystone human touches; "
            "0 chain artifacts by hand."
        )

    def test_the_stored_line_is_the_one_line_and_the_badges_ride_beside_it(self) -> None:
        card = _plain_card()
        stored = card.to_dict()

        assert stored["line"] == card.one_line()
        assert stored["badges"] == card.badges()


class TestTheBadgesCarryEachMeasureWithItsLabelValueAndTone:
    def test_a_clean_card_shows_zero_counts_as_good_and_zero_buckets_as_muted(self) -> None:
        rows = _plain_card().badges()

        assert [len(row) for row in rows] == [1, 5, 6]
        assert _flat(rows) == [
            ("push to merge", "2.5 h", "strong"),
            ("factory", "1.7 h", "neutral"),
            ("own infra", "0.0 h", "muted"),
            ("review wait", "0.0 h", "muted"),
            ("external", "0.0 h", "muted"),
            ("unclassified", "0.9 h", "neutral"),
            ("CI-red heads", "0", "good"),
            ("fix rounds", "0", "good"),
            ("head moves after review", "0", "good"),
            ("cleared to merged", "n/a", "muted"),
            ("keystone human touches", "0", "good"),
            ("chain artifacts by hand", "0", "good"),
        ]

    def test_cleared_to_merged_that_is_not_applicable_says_why_in_its_title(self) -> None:
        [cleared] = [badge for row in _plain_card().badges() for badge in row if badge["label"] == "cleared to merged"]

        assert cleared["title"] == "merged outside the keystone"

    def test_counts_above_zero_turn_warning_or_danger_and_keep_their_number(self) -> None:
        hours = {cause.value: 0.0 for cause in CauseClass} | {"factory": 17.2, "unclassified": 48.3}
        card = _plain_card(
            merged_at=at(20 + 65.5),
            hours=hours,
            ci_red_heads=2,
            rework_rounds=1,
            head_moves_after_review=3,
            cleared_to_merged_hours=0.44,
            keystone_human_touches=1,
            chain_by_hand=("rubric", "waiver"),
        )

        assert _flat(card.badges()) == [
            ("push to merge", "65.5 h", "strong"),
            ("factory", "17.2 h", "neutral"),
            ("own infra", "0.0 h", "muted"),
            ("review wait", "0.0 h", "muted"),
            ("external", "0.0 h", "muted"),
            ("unclassified", "48.3 h", "neutral"),
            ("CI-red heads", "2", "warn"),
            ("fix rounds", "1", "warn"),
            ("head moves after review", "3", "warn"),
            ("cleared to merged", "0.4 h", "neutral"),
            ("keystone human touches", "1", "danger"),
            ("chain artifacts by hand", "2", "danger"),
        ]

    def test_external_adds_the_owner_review_and_outage_waits_the_way_the_line_does(self) -> None:
        hours = {cause.value: 0.0 for cause in CauseClass} | {
            "external_owner": 1.0,
            "external_review": 3.2,
            "external_outage": 0.5,
        }
        card = _plain_card(hours=hours)

        by_label = {badge["label"]: badge for row in card.badges() for badge in row}
        assert (by_label["review wait"]["value"], by_label["external"]["value"]) == ("3.2 h", "4.7 h")
        assert "external 4.7," in card.one_line()

    def test_the_badges_round_once_so_they_never_disagree_with_the_line(self) -> None:
        hours = {cause.value: 0.0 for cause in CauseClass} | {"factory": 1.746, "external_review": 0.449}
        card = _plain_card(merged_at=at(20 + 2.449), hours=hours, cleared_to_merged_hours=0.449)

        by_label = {badge["label"]: badge["value"] for row in card.badges() for badge in row}
        assert (by_label["push to merge"], by_label["factory"], by_label["cleared to merged"]) == (
            "2.4 h",
            "1.7 h",
            "0.4 h",
        )
        assert "push to merge 2.4 h" in card.one_line()
        assert "factory 1.7," in card.one_line()
        assert "cleared to merged 0.4 h" in card.one_line()

    def test_a_card_stored_before_badges_existed_yields_the_same_badges_from_its_own_fields(self) -> None:
        card = _plain_card(ci_red_heads=2, cleared_to_merged_hours=1.5, chain_by_hand=("rubric",))
        stored = card.to_dict()
        del stored["badges"]

        assert mr_badges(stored) == card.badges()
