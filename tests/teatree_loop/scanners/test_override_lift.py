"""The override-lift scanner PROPOSES, and lifts only on the owner's own answer.

An override is a person's decision, so the factory's whole job is to notice that the
condition justifying it has cleared and ASK. That is only possible because an override
carries the REASON it was set — without one the only available policy is a timer, which
is exactly the auto-revert A6 was retracted for.

So the load-bearing assertions are what it does NOT do: it writes no override, it raises
nothing for a reason it cannot judge until that reason has aged, and it never asks the
owner to confirm the system's own bookkeeping. Integration-first against the real DB and
the real `DeferredQuestion` table.
"""

import datetime as dt
import io
from unittest.mock import patch

import django.test
import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.core.answering.appliers import apply_answered
from teatree.core.models import DeferredQuestion, Loop, Prompt, PullRequest, Ticket
from teatree.core.models.approval_dial import auto_answer_by_policy
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.override_lift import (
    PROSE_REMINDER_AGE,
    OverrideLiftScanner,
    override_lift_proposals,
    raise_override_lift_questions,
)
from tests._card_options import check_offered_choices
from tests._harness_env import human_cli_session
from tests._owner_ask_kit import PostedCardThread
from tests._owner_channel import assert_a_plain_card, tap_on_slack

_NOW = dt.datetime(2026, 8, 28, 12, 0, tzinfo=dt.UTC)
_PR_URL = "https://example.test/org/repo/-/merge_requests/7"
_ISSUE_URL = "https://example.test/org/repo/-/issues/9"


def _loop(name: str, *, runs: bool, reason: str, age: dt.timedelta = dt.timedelta(0)) -> Loop:
    prompt, _ = Prompt.objects.get_or_create(name="override-lift", defaults={"body": "x"})
    Loop.objects.create(name=name, delay_seconds=60, prompt=prompt)
    Loop.objects.set_manual_override(name, runs=runs, reason=reason)
    Loop.objects.filter(name=name).update(override_set_at=_NOW - age)
    return Loop.objects.get(name=name)


class TestNothingIsProposedWithoutEvidence(django.test.TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()

    def test_a_loop_with_no_override_is_never_proposed(self) -> None:
        prompt, _ = Prompt.objects.get_or_create(name="override-lift", defaults={"body": "x"})
        Loop.objects.create(name="plain", delay_seconds=60, prompt=prompt)

        assert override_lift_proposals(_NOW) == []

    def test_a_machine_checkable_reason_whose_condition_still_holds_is_not_proposed(self) -> None:
        _loop("held", runs=False, reason=f"pr:{_PR_URL}")

        assert override_lift_proposals(_NOW) == []

    def test_a_prose_reason_earns_nothing_until_it_has_aged(self) -> None:
        _loop("young", runs=False, reason="the connector is flapping", age=PROSE_REMINDER_AGE - dt.timedelta(hours=1))

        assert override_lift_proposals(_NOW) == []

    def test_the_systems_own_reason_is_never_raised_back_at_the_owner(self) -> None:
        # `auto:` reasons clear on their own signal; asking would be the factory asking
        # the owner to confirm its own bookkeeping.
        _loop("parked", runs=False, reason="auto:token-outage (usage window parked)", age=dt.timedelta(days=90))

        assert override_lift_proposals(_NOW) == []


class TestAClearedConditionIsProposed(django.test.TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()

    def test_a_settled_pr_makes_its_override_liftable(self) -> None:
        ticket = Ticket.objects.create(overlay="t", issue_url=_ISSUE_URL)
        PullRequest.objects.create(ticket=ticket, url=_PR_URL, repo="r", iid="7", state=PullRequest.State.MERGED)
        _loop("waiting", runs=False, reason=f"pr:{_PR_URL}")

        proposals = override_lift_proposals(_NOW)

        assert [p.loop_name for p in proposals] == ["waiting"]
        assert "now reads as resolved" in proposals[0].summary
        assert proposals[0].card.options[0].label == "Lift it"

    def test_a_cleared_override_on_an_internal_loop_name_reaches_the_owner_as_a_plain_card(self) -> None:
        ticket = Ticket.objects.create(overlay="t", issue_url=_ISSUE_URL)
        PullRequest.objects.create(ticket=ticket, url=_PR_URL, repo="r", iid="7", state=PullRequest.State.MERGED)
        _loop("acme_nightly", runs=False, reason=f"pr:{_PR_URL}")

        raise_override_lift_questions(_NOW)

        assert_a_plain_card(DeferredQuestion.objects.get(), "acme_nightly")

    def test_an_aged_prose_reason_earns_a_reminder_naming_how_long(self) -> None:
        _loop("standing", runs=True, reason="waiting on the vendor", age=dt.timedelta(days=30))

        proposals = override_lift_proposals(_NOW)

        assert [p.loop_name for p in proposals] == ["standing"]
        assert "30 days" in proposals[0].card.why
        assert "Nothing here can judge" in proposals[0].summary
        assert proposals[0].card.options[0].label == "Keep it"

    def test_the_question_names_which_way_the_override_forces_the_job_but_not_the_job(self) -> None:
        _loop("forced_on", runs=True, reason="incident", age=dt.timedelta(days=30))
        _loop("forced_off", runs=False, reason="incident", age=dt.timedelta(days=30))

        said = {p.loop_name: p.question for p in override_lift_proposals(_NOW)}

        assert "forces a background job on" in said["forced_on"]
        assert "forces a background job off" in said["forced_off"]
        assert not any("forced_o" in question for question in said.values())


class TestProposingIsNotLifting(django.test.TestCase):
    """A4/A5: nothing the factory decides clears an override. The scanner asks; the owner decides."""

    def setUp(self) -> None:
        Loop.objects.all().delete()

    def test_the_override_is_untouched_by_a_full_scan(self) -> None:
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))

        OverrideLiftScanner().scan()

        row = Loop.objects.get(name="standing")
        assert row.enabled is False, "the scanner must never lift an override"
        assert row.override_reason == "waiting on the vendor"

    def test_one_question_per_loop_however_many_passes_run(self) -> None:
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))

        raise_override_lift_questions(_NOW)
        raise_override_lift_questions(_NOW)

        assert DeferredQuestion.objects.filter(dedupe_marker__startswith="override-lift:standing").count() == 1

    def test_the_question_carries_its_evidence(self) -> None:
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))

        raise_override_lift_questions(_NOW)

        row = DeferredQuestion.objects.get()
        assert row.evidence["decision"] == "architecture"
        text = assert_a_plain_card(row, "standing", "override-lift")
        assert "> waiting on the vendor" in text

    def test_an_internal_loop_name_and_an_issue_number_never_reach_the_card(self) -> None:
        _loop("acme_nightly", runs=False, reason="waiting on #42 and acme_only", age=dt.timedelta(days=30))

        raise_override_lift_questions(_NOW)

        text = assert_a_plain_card(DeferredQuestion.objects.get(), "acme_nightly", "acme nightly", "override-lift")
        assert "forces a background job off" in text

    def test_new_override_set_at_asked_once(self) -> None:
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))
        raise_override_lift_questions(_NOW)
        DeferredQuestion.consume(DeferredQuestion.objects.get().pk, answer="leave it standing")
        Loop.objects.filter(name="standing").update(override_set_at=_NOW - dt.timedelta(days=20))

        raise_override_lift_questions(_NOW)
        raise_override_lift_questions(_NOW)

        assert DeferredQuestion.objects.count() == 2
        assert DeferredQuestion.pending().count() == 1

    def test_the_scan_emits_one_signal_per_proposal(self) -> None:
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))

        signals = OverrideLiftScanner().scan()

        assert [s.kind for s in signals] == ["override.lift_candidate"]
        assert signals[0].payload["loop"] == "standing"
        assert signals[0].payload["runs"] is False


class TestTheCardThreadIsToldWhatTheTapDid(django.test.TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))
        raise_override_lift_questions(_NOW)
        self.question = DeferredQuestion.objects.get()
        self.thread = PostedCardThread(self, self.question)

    def _tap(self, label: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            assert tap_on_slack(self.question, label)

    def test_a_lift_says_the_presets_decide_again(self) -> None:
        self._tap("Lift it")

        assert "The override on the standing is lifted" in self.thread.said()

    def test_a_lift_that_finds_a_newer_override_changes_nothing_and_says_so(self) -> None:
        Loop.objects.set_manual_override("standing", runs=True, reason="a new incident")

        self._tap("Lift it")

        assert Loop.objects.get(name="standing").enabled is True
        assert "A newer override on the standing stands, so nothing was changed" in self.thread.said()


class TestTheOwnersTapIsCarriedOut(django.test.TestCase):
    """What the card says a tap does is done when an admin taps it, and only for that override."""

    def setUp(self) -> None:
        Loop.objects.all().delete()
        _loop("standing", runs=False, reason="waiting on the vendor", age=dt.timedelta(days=30))
        raise_override_lift_questions(_NOW)
        self.question = DeferredQuestion.objects.get()

    def test_each_emitted_override_choice_changes_only_what_the_card_says(self) -> None:
        original = Loop.objects.get(name="standing")

        def check(label: str) -> None:
            assert tap_on_slack(self.question, label)
            row = Loop.objects.get(name="standing")
            self.question.refresh_from_db()
            assert self.question.applied_at is not None
            if label == "Lift it":
                assert (row.enabled, row.override_reason, row.override_set_at) == (None, "", None)
            elif label == "Keep it":
                assert (row.enabled, row.override_reason, row.override_set_at) == (
                    original.enabled,
                    original.override_reason,
                    original.override_set_at,
                )
            else:
                pytest.fail(f"No override outcome for {label}")

        check_offered_choices(self.question, check)

    def test_an_answer_given_off_the_owner_channels_lifts_nothing(self) -> None:
        DeferredQuestion.consume(self.question.pk, answer="Lift it")

        apply_answered()

        assert Loop.objects.get(name="standing").enabled is False

    def test_a_policy_answer_is_not_an_admins_and_lifts_nothing(self) -> None:
        auto_answer_by_policy(self.question, "Lift it")

        apply_answered()

        self.question.refresh_from_db()
        assert Loop.objects.get(name="standing").enabled is False
        assert self.question.applied_at is not None

    def test_a_lift_answered_for_an_earlier_override_never_lifts_the_one_set_since(self) -> None:
        Loop.objects.set_manual_override("standing", runs=True, reason="a new incident")

        assert tap_on_slack(self.question, "Lift it")

        row = Loop.objects.get(name="standing")
        assert (row.enabled, row.override_reason) == (True, "a new incident")


class TestARecordedRuleIsCarriedOut(django.test.TestCase):
    """The owner's rule for a cleared condition is carried out for that override, and only through its command."""

    def setUp(self) -> None:
        Loop.objects.all().delete()
        ticket = Ticket.objects.create(overlay="t", issue_url=_ISSUE_URL)
        PullRequest.objects.create(ticket=ticket, url=_PR_URL, repo="r", iid="7", state=PullRequest.State.MERGED)
        _loop("waiting", runs=False, reason=f"pr:{_PR_URL}")
        raise_override_lift_questions(_NOW)
        self.question = DeferredQuestion.objects.get()

    def test_lift_it_applied_by_a_human_driven_session_lifts_the_override(self) -> None:
        with human_cli_session():
            call_command("questions", "apply-recorded", self.question.pk, "Lift it", stdout=io.StringIO())

        apply_answered()

        row = Loop.objects.get(name="waiting")
        assert (row.enabled, row.override_reason, row.override_set_at) == (None, "", None)

    def test_an_agent_answer_the_command_did_not_record_lifts_nothing(self) -> None:
        self.question.apply_answer("Lift it", resolved_via=DeferredQuestion.ResolvedVia.AGENT)

        apply_answered()

        assert Loop.objects.get(name="waiting").enabled is False


class TestAFailedCheckKeepsTheOverride(django.test.TestCase):
    """An unjudgeable condition reads as STILL STANDING — never as cleared."""

    def setUp(self) -> None:
        Loop.objects.all().delete()

    def test_a_malformed_machine_reason_proposes_nothing(self) -> None:
        # `pr:` with no url: the checker runs, finds nothing, and the override stands
        # rather than being proposed for a lift on an unanswerable condition.
        _loop("broken", runs=False, reason="pr:", age=dt.timedelta(days=90))

        assert override_lift_proposals(_NOW) == []

    def test_an_unaged_machine_reason_is_judged_on_its_condition_not_its_age(self) -> None:
        ticket = Ticket.objects.create(overlay="t", issue_url=_ISSUE_URL)
        PullRequest.objects.create(ticket=ticket, url=_PR_URL, repo="r", iid="7", state=PullRequest.State.MERGED)
        _loop("fresh", runs=False, reason=f"pr:{_PR_URL}", age=dt.timedelta(minutes=1))

        assert [p.loop_name for p in override_lift_proposals(_NOW)] == ["fresh"]


class TestAFailedScanIsReportedNotSilent(django.test.TestCase):
    def test_a_failing_read_reaches_the_tick_error_surface(self) -> None:
        with patch(
            "teatree.loop.scanners.override_lift.override_lift_proposals",
            side_effect=RuntimeError("the control DB went away"),
        ):
            _, signals, error = _run_job(_ScannerJob(scanner=OverrideLiftScanner(), overlay=""))
        assert (signals, error) == ([], "RuntimeError: the control DB went away")


class TestAgeIsMeasuredFromWhenTheOverrideWasSet(django.test.TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()

    def test_an_override_with_no_set_at_is_never_aged_out(self) -> None:
        # A row that predates the column has no age to measure, and inventing one would
        # date the reminder from now — quietly restarting the clock on every upgrade.
        _loop("undated", runs=False, reason="waiting on the vendor")
        Loop.objects.filter(name="undated").update(override_set_at=None)

        assert override_lift_proposals(timezone.now()) == []
