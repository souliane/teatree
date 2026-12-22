"""The coordinator watches the factory on its own schedule and files what needs attention in the work ledger."""

import datetime as dt
import json
import tempfile
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.admission_pressure import UNREAD_QUOTA, AdmissionPressure, PressureComponent
from teatree.core.answering.appliers import apply_answered
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import ConfigSetting, Loop, Mode, ReviewRequestPost, Session, Task, Ticket
from teatree.core.models.approval_dial import auto_answer_by_policy
from teatree.core.models.approval_policy import COORDINATOR_WATCH_RECORD
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch, synthetic_ticket
from teatree.ops.models.owner_ask_vocabulary import (
    OPEN_STATES,
    WATCH_DUTY_PREFIX,
    AskOrigin,
    AskState,
    EventKind,
    ordered_off,
)
from teatree.owner_asks.cards import MARKER_PREFIX
from teatree.owner_asks.coordinator_watch import CoordinatorWatchScanner
from teatree.owner_asks.owner_ask_settings import COORDINATOR_WATCH_ENABLED, LOOP_ENABLED
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests._owner_ask_kit import (
    PostedCardThread,
    asks,
    core_agrees_on_the_owner,
    owner_dm,
    owner_said_yes,
    register_owner,
    status_json,
    tick,
)
from tests._owner_channel import answer_on_slack

_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/9001"


def _enable(**extra: object) -> None:
    ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {COORDINATOR_WATCH_ENABLED: True, **extra}})
    owner_said_yes(COORDINATOR_WATCH_RECORD)


def _new_ticket(overlay: str = FACTORY_OVERLAY) -> Ticket:
    number = Ticket.objects.count() + 7
    return Ticket.objects.create(overlay=overlay, issue_url=f"https://gitlab.com/acme/widgets/-/issues/{number}")


def _failed(
    kind: str = FailureKind.RESULT_ERROR, *, overlay: str = FACTORY_OVERLAY, ticket: Ticket | None = None
) -> Task:
    ticket = ticket or _new_ticket(overlay)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=kind, failure_reason="the run broke")
    return task


def _twin(ticket: Ticket, status: str, phase: str = "coding") -> Task:
    session = Session.objects.create(ticket=ticket)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)


_QUIET = AdmissionPressure(components=())


def _pressure(**values: float) -> AdmissionPressure:
    return AdmissionPressure(
        components=tuple(PressureComponent(name, value, f"{name} reading") for name, value in values.items())
    )


def _watch(pressure: AdmissionPressure = _QUIET) -> list[str]:
    scanner = CoordinatorWatchScanner(overlay_name=FACTORY_OVERLAY, pressure=lambda: pressure)
    return [signal.kind for signal in scanner.scan()]


def _duties() -> list[OwnerAsk]:
    findings = OwnerAsk.objects.filter(origin=AskOrigin.DUTY).exclude(origin_key__startswith=WATCH_DUTY_PREFIX)
    return list(findings.order_by("pk"))


def _standing() -> list[OwnerAsk]:
    return list(OwnerAsk.objects.filter(origin_key__startswith=WATCH_DUTY_PREFIX).order_by("pk"))


def _read(failed: int = 0, stalled: int = 0, pressure: str = "none", loops: str = "none") -> str:
    return f"failed tasks={failed}; stalled reviews={stalled}; pressure={pressure}; held-off loops={loops}"


def _passes(standing: OwnerAsk) -> list[str]:
    records = standing.events.filter(kind=EventKind.EVIDENCE, ref="watch-pass").order_by("pk")
    return [record.observed for record in records]


def _stop_the_watch_for(standing: OwnerAsk, *, hours: int) -> None:
    OwnerAsk.objects.filter(pk=standing.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=hours))


def _stalled_review(overlay: str = FACTORY_OVERLAY) -> None:
    post = ReviewRequestPost.objects.create(mr_url=_MR, slack_channel_id="C1", slack_thread_ts="1.0", overlay=overlay)
    ReviewRequestPost.objects.filter(pk=post.pk).update(created_at=timezone.now() - dt.timedelta(days=3))


class TestTheWatchFilesWhatNeedsAttention(TestCase):
    def setUp(self) -> None:
        _enable()

    def test_a_failed_task_is_counted_on_each_pass_without_creating_an_owner_ask(self) -> None:
        _failed(FailureKind.RECORDING_REFUSED)
        _failed(FailureKind.RESULT_ERROR)

        assert _watch() == []
        assert _watch() == []

        assert _duties() == []
        [standing] = _standing()
        assert _passes(standing) == [_read(failed=2), _read(failed=2)]

    def test_a_failure_a_newer_task_of_the_same_phase_has_taken_over_is_not_news(self) -> None:
        for status, phase in (
            (Task.Status.CLAIMED, "coding"),
            (Task.Status.COMPLETED, "coding"),
            (Task.Status.COMPLETED, "code"),
        ):
            failed = _failed()
            _twin(failed.ticket, status, phase)
        _failed()

        _watch()

        [standing] = _standing()
        assert _passes(standing) == [_read(failed=1)]

    def test_a_failure_with_no_newer_task_that_took_over_is_still_news(self) -> None:
        queued_twin, failed_twin, other_phase = _failed(), _failed(), _failed()
        _twin(queued_twin.ticket, Task.Status.PENDING)
        _twin(failed_twin.ticket, Task.Status.FAILED)
        _twin(other_phase.ticket, Task.Status.COMPLETED, "testing")
        earlier_ticket = _new_ticket()
        _twin(earlier_ticket, Task.Status.COMPLETED)
        _failed(ticket=earlier_ticket)

        _watch()

        [standing] = _standing()
        assert _passes(standing) == [_read(failed=5)]

    def test_a_task_retired_as_superseded_or_cancelled_is_not_news(self) -> None:
        _failed(FailureKind.SUPERSEDED)
        _failed(FailureKind.CANCELLED)

        assert _watch() == []
        [standing] = _standing()
        assert _passes(standing) == [_read()]

    def test_a_failed_worker_of_the_ledger_loop_is_not_counted(self) -> None:
        loop_ticket, _ = synthetic_ticket("owner-ask=41", "owner ask 41: a duty")
        worker = Task.objects.create(
            ticket=loop_ticket, session=Session.objects.create(ticket=loop_ticket), phase="debugging"
        )
        Task.objects.filter(pk=worker.pk).update(
            status=Task.Status.FAILED, failure_kind=FailureKind.PLAN_MISSING, failure_reason="no plan recorded"
        )
        _failed()

        _watch()

        [standing] = _standing()
        assert _passes(standing) == [_read(failed=1)]

    def test_a_failure_on_a_standing_conversation_row_is_not_counted(self) -> None:
        def standing_row(requester: str) -> Ticket:
            anchor = standing_conversation_anchor(overlay=FACTORY_OVERLAY, phase="coordinating", requester=requester)
            return Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=anchor)

        _failed(ticket=standing_row("U-ALONE"))
        retried = standing_row("U-RETRIED")
        _failed(ticket=retried)
        _twin(retried, Task.Status.FAILED)
        _failed()

        _watch()

        [standing] = _standing()
        assert _passes(standing) == [_read(failed=1)]

    def test_a_review_request_nobody_answered_for_two_days_is_filed(self) -> None:
        _stalled_review()

        _watch()

        [duty] = _duties()
        assert duty.origin_key == f"watch:stalled-review:{_MR}"

    def test_another_overlays_failed_task_and_review_request_are_not_read(self) -> None:
        _failed(overlay="t3-other")
        _stalled_review("t3-other")

        assert _watch() == []
        [standing] = _standing()
        assert _passes(standing) == [_read()]


class TestAReviewFindingThatIsGoneIsSettled(TestCase):
    def setUp(self) -> None:
        _enable()

    def test_a_filed_review_request_is_settled_once_it_is_answered(self) -> None:
        post = ReviewRequestPost.objects.create(
            mr_url=_MR, slack_channel_id="C1", slack_thread_ts="1.0", overlay=FACTORY_OVERLAY
        )
        ReviewRequestPost.objects.filter(pk=post.pk).update(created_at=timezone.now() - dt.timedelta(days=3))
        _watch()
        [duty] = _duties()

        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
        _watch()

        duty.refresh_from_db()
        assert duty.state == AskState.ACKNOWLEDGED

    def test_a_refiled_review_request_closes_once_it_is_answered_again(self) -> None:
        post = ReviewRequestPost.objects.create(
            mr_url=_MR, slack_channel_id="C1", slack_thread_ts="1.0", overlay=FACTORY_OVERLAY
        )
        ReviewRequestPost.objects.filter(pk=post.pk).update(created_at=timezone.now() - dt.timedelta(days=3))
        _watch()
        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
        _watch()
        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=None)
        _watch()

        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
        _watch()

        assert [finding.state for finding in _duties()] == [AskState.ACKNOWLEDGED, AskState.ACKNOWLEDGED]

    def test_a_review_request_reopened_after_its_finding_closed_is_filed_again(self) -> None:
        post = ReviewRequestPost.objects.create(
            mr_url=_MR, slack_channel_id="C1", slack_thread_ts="1.0", overlay=FACTORY_OVERLAY
        )
        ReviewRequestPost.objects.filter(pk=post.pk).update(created_at=timezone.now() - dt.timedelta(days=3))
        _watch()
        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
        _watch()

        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=None)
        _watch()

        assert [finding.state in OPEN_STATES for finding in _duties()] == [False, True]


class TestTheWatchFilesQuotaAndLoadPressure(TestCase):
    def setUp(self) -> None:
        _enable()

    def test_a_quota_or_load_cause_at_the_shed_line_is_filed_once_a_day_and_memory_and_calm_causes_are_not(
        self,
    ) -> None:
        busy = _pressure(**{"weekly-quota": 1.0, "5h-quota": 0.5})

        assert _watch(pressure=busy) == ["factory_followup.coordinator_watch"]
        _watch(pressure=busy)

        keys = sorted(duty.origin_key.rsplit(":", 1)[0] for duty in _duties())
        assert keys == ["watch:weekly-quota"]
        assert all(duty.origin_key.endswith(f"{timezone.now():%Y-%m-%d}") for duty in _duties())
        assert any("weekly-quota reading" in duty.versions.get().text for duty in _duties())

    def test_pressure_below_the_shed_line_files_nothing(self) -> None:
        assert _watch(pressure=_pressure(**{"weekly-quota": 0.85, "5h-quota": 0.5})) == []
        assert _duties() == []

    def test_an_unreadable_pressure_reading_does_not_stop_the_rest_of_the_pass(self) -> None:
        _stalled_review()

        def unreadable() -> AdmissionPressure:
            msg = "quota cache unreadable"
            raise OSError(msg)

        with self.assertLogs("teatree.owner_asks.coordinator_watch", "ERROR"):
            CoordinatorWatchScanner(overlay_name=FACTORY_OVERLAY, pressure=unreadable).scan()

        assert [duty.origin_key for duty in _duties()] == [f"watch:stalled-review:{_MR}"]

    def test_the_default_reading_folds_the_cores_own_quota_while_the_token_brakes_apply(self) -> None:
        spent = replace(UNREAD_QUOTA, fresh=True, weekly_utilization=1.0)
        with (
            patch("teatree.seam_default.runtime_facet.TOKEN_BRAKES_APPLY", new=True),
            patch("teatree.owner_asks.coordinator_watch.read_quota_signal", return_value=spent),
        ):
            CoordinatorWatchScanner(overlay_name=FACTORY_OVERLAY).scan()

        assert sorted(duty.origin_key.rsplit(":", 1)[0] for duty in _duties()) == [
            "watch:weekly-pace",
            "watch:weekly-quota",
        ]


class TestTheWatchAndTheLedgerLoopShipOn(TestCase):
    def test_with_no_setting_row_the_watch_files_and_the_ledger_tick_runs(self) -> None:
        register_owner()
        _stalled_review()

        assert _watch() == ["factory_followup.coordinator_watch"]
        assert "switched off" not in tick()

        [duty] = _duties()
        assert duty.origin_key == f"watch:stalled-review:{_MR}"
        assert OwnerAskDispatch.objects.filter(ask=duty).count() == 1

    def test_an_admins_explicit_false_switches_each_off(self) -> None:
        register_owner()
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {COORDINATOR_WATCH_ENABLED: False}})
        _failed()

        assert _watch() == []
        assert (_duties(), _standing()) == ([], [])

        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: False}})
        assert "switched off" in tick()


class TestASeededBlockerIsRoutedToAWorker(TestCase):
    def test_a_stalled_review_starts_one_worker(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})
        _stalled_review()

        _watch()
        tick()
        _watch()
        tick()

        [duty] = _duties()
        [dispatch] = OwnerAskDispatch.objects.filter(ask=duty)
        assert duty.origin_key == f"watch:stalled-review:{_MR}"
        assert f"ask:{duty.pk}" in dispatch.task.execution_reason


class TestEveryWatchPassIsRecordedInTheLedger(TestCase):
    def setUp(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})

    def test_a_pass_that_finds_nothing_still_records_itself_on_one_standing_duty(self) -> None:
        assert _watch() == []
        assert _watch() == []

        [standing] = _standing()
        assert (standing.origin, standing.origin_key) == (AskOrigin.DUTY, f"coordinator-watch:{FACTORY_OVERLAY}")
        assert _passes(standing) == [_read(), _read()]
        assert _duties() == []

    def test_until_the_owner_says_yes_a_pass_records_nothing_and_links_no_agent(self) -> None:
        call_command("approval_dial", "set", COORDINATOR_WATCH_RECORD, "ask", stdout=StringIO())

        assert _watch() == []

        assert _standing() == []
        assert not OwnerAsk.objects.exclude(agent_id="").exists()

    def test_a_pass_records_what_each_source_read(self) -> None:
        _failed()
        _stalled_review()

        _watch(_pressure(**{"weekly-quota": 1.0, "load": 0.95}))

        [standing] = _standing()
        assert _passes(standing) == [_read(failed=1, stalled=1, pressure="weekly-quota, load")]

    def test_a_pass_that_could_not_read_a_source_does_not_record_it_as_a_clean_one(self) -> None:
        def unreadable() -> AdmissionPressure:
            msg = "quota cache unreadable"
            raise OSError(msg)

        _watch()
        with self.assertLogs("teatree.owner_asks.coordinator_watch", "ERROR"):
            CoordinatorWatchScanner(overlay_name=FACTORY_OVERLAY, pressure=unreadable).scan()

        [standing] = _standing()
        assert _passes(standing) == [_read(), _read(pressure="not read")]

    def test_the_ledger_starts_no_worker_for_the_record_while_passes_keep_coming(self) -> None:
        _watch()
        tick()
        _watch()
        tick()

        [standing] = _standing()
        assert OwnerAskDispatch.objects.filter(ask=standing).count() == 0

    def test_a_watch_that_stops_running_goes_stale_in_the_ledger_and_gets_one_worker_until_it_runs_again(self) -> None:
        _watch()
        [standing] = _standing()
        _stop_the_watch_for(standing, hours=25)

        assert {ask["id"]: ask["stale"] for ask in status_json()["asks"]}[standing.pk]
        tick()
        tick()

        [dispatch] = OwnerAskDispatch.objects.filter(ask=standing)
        assert f"ask:{standing.pk}" in dispatch.task.execution_reason
        assert standing.events.filter(kind=EventKind.STALE).count() == 1

        _watch()
        _stop_the_watch_for(standing, hours=1)
        tick()

        assert OwnerAskDispatch.objects.filter(ask=standing).count() == 1

    def test_the_record_does_not_hold_the_done_check_while_fresh_and_does_once_the_watch_has_stopped(self) -> None:
        _watch()
        [standing] = _standing()

        code, output = asks("status", "--done-check")
        assert code == 0
        assert "NOT DONE" not in output

        _stop_the_watch_for(standing, hours=25)

        code, output = asks("status", "--done-check")
        assert code == 1
        assert "NOT DONE: 1 ask(s) still open" in output
        assert "STALE" in output

    def test_a_record_the_owner_withdrew_is_not_written_to_again(self) -> None:
        _watch()
        [standing] = _standing()
        owner_dm("1730000950.000100", text=f"withdraw ask {standing.pk}")
        with core_agrees_on_the_owner():
            assert asks("withdraw", str(standing.pk), "--message", "1730000950.000100")[0] == 0

        assert _watch() == []

        standing.refresh_from_db()
        assert (standing.state, _passes(standing)) == (AskState.WITHDRAWN, [_read()])
        assert _standing() == [standing]

    def _deliver_and_close(self, standing: OwnerAsk) -> None:
        artefact = Path(self.enterContext(tempfile.TemporaryDirectory())) / f"why-the-watch-stopped-{standing.pk}.txt"
        artefact.write_text("the followup loop was paused and is running again\n")
        for step in ("planned", "in_flight"):
            asks("evidence", str(standing.pk), "--kind", "note", "--ref", "worker", "--to", step)
        asks("evidence", str(standing.pk), "--kind", "file", "--ref", str(artefact), "--to", "delivered")
        tick()
        standing.refresh_from_db()
        assert standing.state == AskState.ACKNOWLEDGED

    def test_a_duty_its_worker_delivered_and_the_loop_closed_gets_the_next_pass_on_a_fresh_duty(self) -> None:
        _watch()
        [first] = _standing()
        _stop_the_watch_for(first, hours=25)
        tick()
        self._deliver_and_close(first)

        assert _watch() == []

        [closed, second] = _standing()
        assert closed.pk == first.pk
        assert second.origin_key == f"coordinator-watch:{FACTORY_OVERLAY}:after:{first.pk}"
        assert (second.state, second.agent_id) == (AskState.ASKED, "coordinator-watch")
        assert (_passes(closed), _passes(second)) == ([_read()], [_read()])

        self._deliver_and_close(second)
        _watch()
        _watch()

        [*_, third] = _standing()
        assert third.origin_key == f"coordinator-watch:{FACTORY_OVERLAY}:after:{second.pk}"
        assert _passes(third) == [_read(), _read()]
        assert OwnerAskDispatch.objects.filter(ask=third).count() == 0

        _stop_the_watch_for(third, hours=25)
        assert {ask["id"]: ask["stale"] for ask in status_json()["asks"]}[third.pk]


def _hold_off_in_stored_postures(loop: str) -> None:
    for posture in ("present", "afk"):
        mode = Mode.objects.get(name=posture)
        mode.entries = {**mode.entries, loop: False}
        mode.save(update_fields=["entries"])


class TestAScheduledLoopHeldOffIsFiled(TestCase):
    def setUp(self) -> None:
        _enable()
        seed_default_presets_and_schedules()

    def test_a_loop_the_shipped_preset_runs_but_the_box_holds_off_is_filed_once_a_day(self) -> None:
        _hold_off_in_stored_postures("docs_refresh")

        assert _watch() == ["factory_followup.coordinator_watch"]
        _watch()

        [duty] = _duties()
        assert duty.origin_key == f"watch:loop-held-off:docs_refresh:{timezone.now():%Y-%m-%d}"
        assert "docs_refresh" in duty.versions.get().text

    def test_a_held_off_loop_that_ran_within_its_cadence_is_not_filed(self) -> None:
        _hold_off_in_stored_postures("docs_refresh")
        Loop.objects.filter(name="docs_refresh").update(last_run_at=timezone.now())

        assert _watch() == []
        assert _duties() == []

    def test_a_loop_held_on_purpose_is_no_drift_and_is_filed_once_as_an_order_to_confirm(self) -> None:
        _hold_off_in_stored_postures("docs_refresh")
        order = "Admin order: the docs refresh stays off until the forge move"
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason=order)

        assert _watch() == ["factory_followup.coordinator_watch"]
        _watch()

        [duty] = _duties()
        assert ordered_off(duty.origin_key) == ("docs_refresh", Loop.objects.get(name="docs_refresh").override_set_at)
        assert order in duty.versions.get().text

    def test_an_order_with_a_lift_day_still_ahead_is_left_alone(self) -> None:
        lift = timezone.now() + dt.timedelta(days=2)
        Loop.objects.set_manual_override(
            "docs_refresh", runs=False, reason="the forge move is not finished", expected_lift_at=lift
        )

        assert _watch() == []
        assert _duties() == []

    def test_an_order_on_a_loop_that_ran_within_its_cadence_is_left_alone(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="the forge move is not finished")
        Loop.objects.filter(name="docs_refresh").update(last_run_at=timezone.now())

        assert _watch() == []
        assert _duties() == []

    def test_an_order_the_owner_lifted_files_nothing(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="the forge move is not finished")
        Loop.objects.set_manual_override("docs_refresh", runs=None, reason="")

        assert _watch() == []
        assert _duties() == []

    def test_a_loop_held_off_by_its_preset_or_by_an_order_starts_no_worker(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})
        _hold_off_in_stored_postures("docs_refresh")
        Loop.objects.set_manual_override("news", runs=False, reason="the forge move is not finished")

        _watch()
        tick()

        assert len(_duties()) == 2
        assert not OwnerAskDispatch.objects.exists()

    def test_a_box_that_holds_nothing_off_files_nothing(self) -> None:
        assert _watch() == []
        assert _duties() == []


ORDER = "Admin order: the docs refresh stays off until the forge move"


def _order_cards() -> list[DeferredQuestion]:
    return list(
        DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER_PREFIX, dedupe_marker__contains=":order:")
    )


class TestAnOrderThatHoldsALoopOffIsPutToTheOwnerAndHisAnswerResolvesIt(TestCase):
    def setUp(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})
        seed_default_presets_and_schedules()
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason=ORDER)

    def _answer(self, answer: str) -> None:
        [card] = _order_cards()
        assert card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        with core_agrees_on_the_owner():
            tick()

    def test_the_finding_raises_one_owner_card_quoting_the_order_however_often_the_watch_runs(self) -> None:
        _watch()
        _watch()

        [card] = _order_cards()
        [duty] = _duties()
        assert card.dedupe_marker.startswith(f"{MARKER_PREFIX}{duty.pk}:order:")
        assert [option["label"] for option in json.loads(card.options_json)] == ["run again", "keep it off"]
        assert card.evidence["quoted"] == ORDER

    def test_running_it_again_clears_the_order_and_closes_the_finding(self) -> None:
        _watch()

        self._answer("run again")

        duty = _duties()[0]
        assert Loop.objects.get(name="docs_refresh").enabled is None
        assert duty.state == AskState.WITHDRAWN

    def test_keeping_it_off_leaves_the_order_closes_the_finding_and_asks_nothing_again(self) -> None:
        _watch()

        self._answer("keep it off")
        _watch()

        duty = _duties()[0]
        assert Loop.objects.get(name="docs_refresh").enabled is False
        assert duty.state == AskState.WITHDRAWN
        assert len(_order_cards()) == 1

    def test_a_typed_reply_that_names_no_option_leaves_the_order_in_force(self) -> None:
        _watch()

        self._answer("Answer: not now, ask me on Monday")

        assert Loop.objects.get(name="docs_refresh").enabled is False

    def test_a_new_order_on_the_same_loop_is_put_to_the_owner_again(self) -> None:
        _watch()
        self._answer("keep it off")
        Loop.objects.set_manual_override("docs_refresh", runs=None)
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="a second order the same day")

        _watch()

        assert len(_order_cards()) == 2


class TestAnOrderWithNoRecordedTimeIsStillPutToTheOwner(TestCase):
    def setUp(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})
        seed_default_presets_and_schedules()
        Loop.objects.filter(name="docs_refresh").update(enabled=False, override_reason="", override_set_at=None)

    def test_the_watch_files_it_once_under_a_stable_key_and_run_again_lifts_it(self) -> None:
        _watch()
        _watch()

        [duty] = _duties()
        [card] = _order_cards()
        assert ordered_off(duty.origin_key) == ("docs_refresh", None)
        assert card.question == "Does your order still hold the docs refresh off?"
        assert card.apply_answer("run again", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        with core_agrees_on_the_owner():
            tick()
        assert Loop.objects.get(name="docs_refresh").enabled is None


class TestTheOwnersSlackAnswerToAnOrderActsWithNoLedgerPass(TestCase):
    def setUp(self) -> None:
        register_owner()
        _enable(**{LOOP_ENABLED: True})
        seed_default_presets_and_schedules()
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason=ORDER)
        _watch()
        [card] = _order_cards()
        self.thread = PostedCardThread(self, card)
        self.enterContext(core_agrees_on_the_owner())

    def _answer(self, text: str) -> DeferredQuestion:
        [card] = _order_cards()
        with self.captureOnCommitCallbacks(execute=True):
            answer_on_slack(card, text)
        card.refresh_from_db()
        return card

    def _said_in_the_thread(self) -> str:
        return self.thread.said()

    def test_run_again_clears_the_order_marks_the_card_applied_and_says_so_in_its_thread(self) -> None:
        card = self._answer("run again")

        assert Loop.objects.get(name="docs_refresh").enabled is None
        assert card.applied_at is not None
        assert "docs refresh runs again" in self._said_in_the_thread()

    def test_keep_it_off_leaves_the_order_and_marks_the_card_applied(self) -> None:
        card = self._answer("keep it off")

        assert Loop.objects.get(name="docs_refresh").enabled is False
        assert card.applied_at is not None
        assert "docs refresh stays off" in self._said_in_the_thread()

    def test_run_again_never_lifts_an_order_set_again_the_same_day(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="a second order")

        card = self._answer("run again")

        loop = Loop.objects.get(name="docs_refresh")
        assert (loop.enabled, loop.override_reason) == (False, "a second order")
        assert card.applied_at is not None
        assert "A newer order on the docs refresh still stands" in self._said_in_the_thread()

    def test_run_again_on_an_order_lifted_by_hand_since_changes_nothing_and_says_so(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=None)

        card = self._answer("run again")

        [duty] = _duties()
        assert Loop.objects.get(name="docs_refresh").enabled is None
        assert duty.events.filter(kind=EventKind.NOT_APPLIED).count() == 1
        assert card.applied_at is not None
        assert "no longer holds the docs refresh off" in self._said_in_the_thread()

    def test_a_card_whose_finding_names_no_exact_order_is_refused_before_the_finding_closes(self) -> None:
        [duty] = _duties()
        OwnerAsk.objects.filter(pk=duty.pk).update(
            origin_key=f"watch:loop-ordered-off:docs_refresh:{timezone.now():%Y-%m-%d}"
        )

        card = self._answer("run again")

        duty.refresh_from_db()
        assert Loop.objects.get(name="docs_refresh").enabled is False
        assert duty.state != AskState.WITHDRAWN
        assert duty.events.filter(kind=EventKind.NOT_APPLIED).count() == 1
        assert card.applied_at is not None
        assert "Nothing was done with this answer" in self._said_in_the_thread()

    def test_a_policy_answer_is_not_the_owners_word_and_leaves_the_order(self) -> None:
        [card] = _order_cards()
        with self.captureOnCommitCallbacks(execute=True):
            auto_answer_by_policy(card, "run again")
            apply_answered(question_ids=[card.pk])
        card.refresh_from_db()

        assert Loop.objects.get(name="docs_refresh").enabled is False
        assert card.applied_at is not None
        assert "Nothing was done with this answer" in self._said_in_the_thread()
