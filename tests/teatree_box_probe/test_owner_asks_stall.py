"""The stalled-work alarm: a flagged ask nobody is working is found from tasks, commits and evidence, not from words."""

import datetime as dt
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from teatree.box_probe.box_probe_rows import Row, State
from teatree.box_probe.box_probe_work import owner_ask_stalled_rows
from teatree.core.factory import operational_health
from teatree.core.models import (
    OwnMrDecision,
    OwnMrObservation,
    OwnMrStatus,
    PullRequest,
    Session,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.models.bot_ping import BotPing
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskEvent
from teatree.ops.models.owner_ask_dispatch import DispatchOutcome, OwnerAskDispatch
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, EventKind, RefKind
from teatree.owner_asks import dispatch, stall
from teatree.owner_asks.cards import MARKER_PREFIX
from teatree.seam_default.overlay import DefaultOverlay
from tests._cleanup_proof_kit import GIT, git_env
from tests._owner_ask_kit import (
    AGENT_SLACK_ID,
    OwnerWithTheLoopOnTestCase,
    ask_in,
    asks,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    owner_dm,
    register_owner,
    says_and_files,
    status_json,
    tick,
)


def unattended(ask: OwnerAsk, minutes: int) -> OwnerAsk:
    OwnerAsk.objects.filter(pk=ask.pk).update(created_at=timezone.now() - dt.timedelta(minutes=minutes))
    return ask


def owner_types(text: str, ts: str, *args: str) -> tuple[int, str]:
    owner_dm(ts, text=text)
    with core_agrees_on_the_owner():
        return asks(*args, "--message", ts)


def flagged(ask: OwnerAsk) -> OwnerAsk:
    code, _ = owner_types(f"flag ask {ask.pk}", f"1730000{ask.pk:03d}.000100", "flag", str(ask.pk))
    assert code == 0
    return ask


def stalled_causes() -> dict[int, str]:
    return {ask["id"]: ask["stalled"] for ask in status_json()["asks"]}


def commit_minutes_ago(repo: Path, minutes: int) -> None:
    when = (timezone.now() - dt.timedelta(minutes=minutes)).isoformat()
    env = git_env() | {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run([GIT, "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    subprocess.run([GIT, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "work"], check=True, env=env)


def ask_on(ticket: Ticket) -> OwnerAsk:
    return says_and_files(f"work on ticket {ticket.pk}", ticket=ticket)


def ticket_with_merge_request(number: int) -> tuple[Ticket, str]:
    ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/o/p/-/issues/{number}")
    url = f"https://gitlab.com/o/p/-/merge_requests/{number}"
    PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=url, repo="o/p", iid=str(number))
    return ticket, url


def pipeline_reads(url: str, status: str, *, seen_minutes_ago: int = 0) -> None:
    seen = timezone.now() - dt.timedelta(minutes=seen_minutes_ago)
    observation = OwnMrObservation(
        pr_url=url,
        head_sha="a" * 40,
        ci_status=status,
        red=status == "failed",
        decision=OwnMrDecision.NO_ACTION,
        reason="read",
    )
    OwnMrStatus.objects.record(observation, now=seen)


def checkout_of(ticket: Ticket, path: Path) -> None:
    Worktree.objects.create(ticket=ticket, repo_path="repo", branch="work", extra={"worktree_path": str(path)})


class TestAFlaggedAskNobodyIsWorkingIsStalled(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_only_a_flagged_ask_idle_past_the_threshold_is_stalled_and_status_then_exits_nonzero(self) -> None:
        stalled = flagged(unattended(filed_ask(), 31))
        unflagged = unattended(filed_ask(), 31)
        recent = flagged(unattended(filed_ask(), 10))

        code, _ = asks("status", "--json")
        causes = stalled_causes()

        assert code == 1
        assert causes[stalled.pk] != ""
        assert (causes[unflagged.pk], causes[recent.pk]) == ("", "")

    def test_a_recent_commit_on_its_branch_suppresses_it_and_a_failed_read_of_the_branch_does_not(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        commit_minutes_ago(tmp / "recent", 10)
        committing, unreadable, unstarted = (
            Ticket.objects.create(issue_url=f"https://gitlab.com/o/p/-/issues/{n}") for n in (1, 2, 3)
        )
        Ticket.objects.filter(pk=unreadable.pk).update(state=Ticket.State.MERGED)
        checkout_of(committing, tmp / "recent")
        checkout_of(unreadable, tmp / "missing")

        with_commit, with_failed_read, without_checkout = (
            flagged(unattended(ask_on(ticket), 31)) for ticket in (committing, unreadable, unstarted)
        )
        causes = stalled_causes()

        assert causes[with_commit.pk] == ""
        assert "commit state unknown" in causes[with_failed_read.pk]
        assert causes[without_checkout.pk] != ""

    def test_a_not_started_ticket_whose_branch_cannot_be_read_stays_stalled_beside_a_free_text_wait(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/o/p/-/issues/6")
        checkout_of(ticket, tmp / "missing")
        ask = flagged(unattended(ask_on(ticket), 31))

        asks("evidence", str(ask.pk), "--kind", "note", "--ref", "wait", "--observed", "blocked on the vendor's answer")
        code, _ = asks("status", "--json")

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.NOT_STARTED
        assert code == 1
        assert "commit state unknown: 1 checkout(s) not readable" in stalled_causes()[ask.pk]

    def test_an_active_task_on_its_ticket_is_work_until_the_task_ends(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/o/p/-/issues/4")
        ask = flagged(unattended(ask_on(ticket), 31))
        running = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="reviewer"),
            phase="reviewing",
            status=Task.Status.PENDING,
        )

        assert stalled_causes()[ask.pk] == ""

        Task.objects.filter(pk=running.pk).update(status=Task.Status.COMPLETED)

        assert stalled_causes()[ask.pk] != ""

    def test_a_task_nobody_picked_up_for_a_whole_window_is_no_work_but_a_claimed_one_always_is(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/o/p/-/issues/5")
        ask = flagged(unattended(ask_on(ticket), 90))
        queued = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="reviewer"),
            phase="reviewing",
            status=Task.Status.PENDING,
        )
        assert stalled_causes()[ask.pk] == ""

        Task.objects.filter(pk=queued.pk).update(created_at=timezone.now() - dt.timedelta(minutes=31))
        assert stalled_causes()[ask.pk] != ""

        Task.objects.filter(pk=queued.pk).update(status=Task.Status.CLAIMED)
        assert stalled_causes()[ask.pk] == ""

    def test_a_pipeline_running_on_its_own_merge_request_is_work_until_it_ends_or_its_read_goes_stale(self) -> None:
        ticket, url = ticket_with_merge_request(7)
        _, other_url = ticket_with_merge_request(8)
        ask = flagged(unattended(ask_on(ticket), 90))

        pipeline_reads(other_url, "running")
        assert stalled_causes()[ask.pk] != ""

        pipeline_reads(url, "running")
        assert stalled_causes()[ask.pk] == ""
        assert owner_ask_stalled_rows() == []

        pipeline_reads(url, "success")
        assert stalled_causes()[ask.pk] != ""

        pipeline_reads(url, "running", seen_minutes_ago=61)
        assert stalled_causes()[ask.pk] != ""

    def test_a_pipeline_is_work_only_while_the_forge_runs_it_for_a_merge_request_that_is_still_live(self) -> None:
        live, settled = PullRequest.State.OPEN, PullRequest.State.MERGED
        cases = {
            "running": ("running", live, True),
            "pending": ("pending", live, True),
            "created": ("created", live, True),
            "failed": ("failed", live, False),
            "success": ("success", live, False),
            "blank": ("", live, False),
            "merged": ("running", settled, False),
            "closed": ("running", PullRequest.State.CLOSED, False),
        }
        flagged_asks = {}
        for number, (name, (status, state, _)) in enumerate(cases.items(), start=20):
            ticket, url = ticket_with_merge_request(number)
            PullRequest.objects.filter(url=url).update(state=state)
            pipeline_reads(url, status, seen_minutes_ago=5)
            flagged_asks[name] = flagged(unattended(ask_on(ticket), 90))

        causes = stalled_causes()

        for name, (_, _, is_work) in cases.items():
            with self.subTest(name):
                assert (causes[flagged_asks[name].pk] == "") is is_work

    def test_a_free_text_waiting_note_is_no_activity_but_a_read_back_artefact_is(self) -> None:
        artefact = Path(self.enterContext(tempfile.TemporaryDirectory())) / "patch.txt"
        artefact.write_text("done", encoding="utf-8")
        ask = flagged(unattended(filed_ask(), 31))

        asks("evidence", str(ask.pk), "--kind", "note", "--ref", "wait", "--observed", "waiting for the vendor")
        assert stalled_causes()[ask.pk] != ""

        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact))
        assert stalled_causes()[ask.pk] == ""

    def test_an_owner_accepted_dated_wait_is_quiet_until_its_end_and_observation_then_resumes(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        until = (timezone.now() + dt.timedelta(days=5)).date().isoformat()

        code, _ = owner_types(
            f"wait ask {ask.pk} until {until}", "1730000900.000100", "wait", str(ask.pk), "--until", until
        )
        assert code == 0
        assert stalled_causes()[ask.pk] == ""
        assert ask.events.filter(kind=EventKind.WAIT_ACCEPTED).count() == 1

        OwnerAsk.objects.filter(pk=ask.pk).update(wait_until=timezone.now() - dt.timedelta(days=1))
        assert stalled_causes()[ask.pk] != ""

    def test_an_older_owner_message_cannot_set_the_wait_again_after_a_newer_one(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        first = (timezone.now() + dt.timedelta(days=9)).date().isoformat()
        newer = (timezone.now() + dt.timedelta(days=3)).date().isoformat()
        owner_types(f"wait ask {ask.pk} until {first}", "1730000910.000100", "wait", str(ask.pk), "--until", first)
        owner_types(f"wait ask {ask.pk} until {newer}", "1730000911.000100", "wait", str(ask.pk), "--until", newer)

        with pytest.raises(CommandError, match="already set a wait"), core_agrees_on_the_owner():
            asks("wait", str(ask.pk), "--until", first, "--message", "1730000910.000100")

        ask.refresh_from_db()
        assert ask.wait_until.date().isoformat() == newer
        assert ask.events.filter(kind=EventKind.WAIT_ACCEPTED).count() == 2

    def test_a_wait_the_owner_did_not_type_with_that_date_is_refused(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        typed = (timezone.now() + dt.timedelta(days=5)).date().isoformat()
        asked_for = (timezone.now() + dt.timedelta(days=6)).date().isoformat()

        with pytest.raises(CommandError, match="not the owner's own command"):
            owner_types(
                f"wait ask {ask.pk} until {typed}", "1730000901.000100", "wait", str(ask.pk), "--until", asked_for
            )

        assert stalled_causes()[ask.pk] != ""

    def test_an_open_decision_for_the_owner_is_waiting_until_he_dismisses_it(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        asks("need", str(ask.pk), "Which customer should the patch cover?")
        assert stalled_causes()[ask.pk] == ""

        (card,) = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:")
        assert DeferredQuestion.consume(card.pk, dismissed_reason="not now") is not None

        assert stalled_causes()[ask.pk] != ""


class TestFlagAndWaitAreTheOwnersWordOnAnOpenAsk(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_flag_typed_by_anyone_else_or_a_second_time_or_on_a_closed_ask_is_refused(self) -> None:
        ask = filed_ask()
        owner_dm("1730000950.000100", user=AGENT_SLACK_ID, text=f"flag ask {ask.pk}")
        with core_agrees_on_the_owner(), pytest.raises(CommandError, match="not from the owner"):
            asks("flag", str(ask.pk), "--message", "1730000950.000100")
        assert OwnerAsk.objects.get(pk=ask.pk).flagged_at is None

        flagged(ask)
        with pytest.raises(CommandError, match="already flagged"):
            owner_types(f"flag ask {ask.pk}", "1730000951.000100", "flag", str(ask.pk))

        with core_agrees_on_the_owner():
            closed = ask_in(AskState.WITHDRAWN)
        with pytest.raises(CommandError, match="closed"):
            owner_types(f"flag ask {closed.pk}", "1730000952.000100", "flag", str(closed.pk))

    def test_a_wait_needs_a_real_date_in_the_future(self) -> None:
        ask = flagged(filed_ask())

        for number, (until, refusal) in enumerate(
            (("2026-02-30", "not a YYYY-MM-DD date"), ("soon", "not a YYYY-MM-DD date"), ("2020-01-01", "is past"))
        ):
            with self.subTest(until=until), pytest.raises(CommandError, match=refusal):
                owner_types(
                    f"wait ask {ask.pk} until {until}",
                    f"17300009{60 + number}.000100",
                    "wait",
                    str(ask.pk),
                    "--until",
                    until,
                )

        assert not ask.events.filter(kind=EventKind.WAIT_ACCEPTED).exists()


class TestAStalledAskIsActedOn(OwnerWithTheLoopOnTestCase):
    def test_one_tick_starts_exactly_one_worker_for_a_stalled_ask_whose_step_was_already_spent(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        OwnerAskDispatch.objects.create(ask=ask, step=AskState.ASKED, generation=0, outcome=DispatchOutcome.DONE)

        tick()
        tick()

        fresh = OwnerAskDispatch.objects.filter(ask=ask, outcome=DispatchOutcome.RUNNING)
        assert (fresh.count(), fresh.get().generation) == (1, 1)
        assert ask.events.filter(kind=EventKind.STALLED).count() == 1
        assert stalled_causes()[ask.pk] == ""

    def test_forty_nine_point_nine_hours_idle_is_stalled_at_the_thirty_minute_line(self) -> None:
        ask = flagged(filed_ask())
        idle_since = timezone.now() - dt.timedelta(hours=49.9)
        OwnerAsk.objects.filter(pk=ask.pk).update(created_at=idle_since, last_evidence_at=idle_since)

        [found] = stall.stalled()
        assert (found.ask.pk, "idle 2994m" in found.describe()) == (ask.pk, True)

        tick()
        tick()

        assert ask.events.filter(kind=EventKind.STALLED).count() == 1
        assert OwnerAskDispatch.objects.filter(ask=ask, outcome=DispatchOutcome.RUNNING).count() == 1
        assert Task.objects.filter(owner_ask_dispatches__ask=ask).count() == 1
        assert stalled_causes()[ask.pk] == ""
        assert not DeferredQuestion.objects.filter(dedupe_marker__contains=":stalled:").exists()

    def test_a_stalled_ask_is_taken_from_the_agent_linked_to_it_and_given_a_worker(self) -> None:
        ask = flagged(confirmed(filed_ask()))
        asks("link", str(ask.pk), "--agent-id", "agent-77")
        later = timezone.now() + dt.timedelta(minutes=45)

        with patch("django.utils.timezone.now", return_value=later):
            assert stalled_causes()[ask.pk] != ""
            tick()

        ask.refresh_from_db()
        assert ask.agent_id == ""
        assert OwnerAskDispatch.objects.filter(ask=ask, outcome=DispatchOutcome.RUNNING).count() == 1

    def test_two_ticks_that_both_read_a_stalled_ask_requeue_it_once(self) -> None:
        ask = flagged(unattended(filed_ask(), 31))
        first, second = OwnerAsk.objects.get(pk=ask.pk), OwnerAsk.objects.get(pk=ask.pk)
        since = ask.last_activity_at()

        results = [copy.requeue_as_stalled(since=since) for copy in (first, second)]

        assert [result is not None for result in results] == [True, False]
        ask.refresh_from_db()
        assert (ask.generation, ask.events.filter(kind=EventKind.STALLED).count()) == (1, 1)

    def test_work_that_stays_absent_has_one_health_row_then_one_card_and_returning_activity_clears_both(self) -> None:
        ask = flagged(ask_in(AskState.DELIVERED))
        tick()
        (delivery,) = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:")
        assert DeferredQuestion.consume(delivery.pk, dismissed_reason="not now") is not None
        now = timezone.now()

        assert owner_ask_stalled_rows(now + dt.timedelta(minutes=29)) == []
        [row] = owner_ask_stalled_rows(now + dt.timedelta(minutes=31))
        assert (row.check, row.state) == ("owner-ask-stalled", State.RED)
        assert f"ask:{ask.pk}" in row.detail
        dispatch.tick(now + dt.timedelta(minutes=31))
        assert not DeferredQuestion.objects.filter(dedupe_marker__contains=":stalled:").exists()

        dispatch.tick(now + dt.timedelta(minutes=62))
        dispatch.tick(now + dt.timedelta(minutes=70))
        (card,) = DeferredQuestion.objects.filter(dedupe_marker__contains=":stalled:")
        assert (card.dismissed_at, card.answered_at) == (None, None)

        OwnerAskEvent.objects.create(
            ask=ask,
            kind=EventKind.EVIDENCE,
            actor=Actor.AGENT,
            ref_kind=RefKind.FILE,
            ref=__file__,
            observed="sha256:read-back",
            created_at=now + dt.timedelta(minutes=72),
        )
        dispatch.tick(now + dt.timedelta(minutes=75))

        assert owner_ask_stalled_rows(now + dt.timedelta(minutes=75)) == []
        card.refresh_from_db()
        assert card.dismissed_at is not None

    def test_a_stall_card_of_an_earlier_stall_is_retired_when_the_ask_stalls_again_between_two_ticks(self) -> None:
        ask = flagged(ask_in(AskState.DELIVERED))
        tick()
        (delivery,) = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:")
        assert DeferredQuestion.consume(delivery.pk, dismissed_reason="not now") is not None
        now = timezone.now()
        dispatch.tick(now + dt.timedelta(minutes=62))
        dispatch.tick(now + dt.timedelta(minutes=70))
        (first,) = DeferredQuestion.objects.filter(dedupe_marker__contains=":stalled:")
        OwnerAskEvent.objects.create(
            ask=ask,
            kind=EventKind.EVIDENCE,
            actor=Actor.AGENT,
            ref_kind=RefKind.FILE,
            ref=__file__,
            observed="sha256:read-back",
            created_at=now + dt.timedelta(minutes=72),
        )

        dispatch.tick(now + dt.timedelta(minutes=135))

        waiting = DeferredQuestion.objects.filter(
            dedupe_marker__contains=":stalled:", dismissed_at__isnull=True, answered_at__isnull=True
        )
        assert waiting.count() == 1
        first.refresh_from_db()
        assert first.dismissed_at is not None

    def test_the_tick_that_raises_the_delivery_card_raises_no_stall_card_for_the_same_ask(self) -> None:
        ask = flagged(ask_in(AskState.DELIVERED))

        dispatch.tick(timezone.now() + dt.timedelta(minutes=62))

        cards = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:")
        assert cards.count() == 1
        assert not cards.filter(dedupe_marker__contains=":stalled:").exists()

    def test_the_probe_names_each_stalled_ask_in_its_own_red_row(self) -> None:
        first, second = (flagged(unattended(filed_ask(), 40)) for _ in range(2))

        rows = owner_ask_stalled_rows(timezone.now())

        assert [r.check for r in rows] == ["owner-ask-stalled"] * 2
        assert {f"ask:{ask.pk}" for ask in (first, second)} == {r.detail.split()[0] for r in rows}
        assert all(isinstance(r, Row) and r.state is State.RED for r in rows)


class TestUnattendedHealth(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_one_warning_for_many_asks_resolves_without_owner_questions(self) -> None:
        repeated = [
            filed_ask(f"Finish synthetic task {number}", summary=f"Summary of task {number} " + "f" * 90)
            for number in range(7)
        ]
        for ask in repeated:
            says_and_files(ask=ask)
        with (
            patch.object(operational_health, "_COLLECTORS", (operational_health._overlay_health_signals,)),
            patch(
                "teatree.core.factory.operational_health.get_all_overlays", return_value={"example": DefaultOverlay()}
            ),
            patch("teatree.seam_default.overlay.handover_delivery.health_signals", return_value=[]),
            patch("teatree.seam_default.overlay.broadcast_links.health_signals", return_value=[]),
            patch("teatree.seam_default.overlay.factory_instance.health_signals", return_value=[]),
        ):
            report = operational_health.reconcile_health()
            assert report.status == operational_health.HealthStatus.YELLOW
            assert report.open_count == 1
            issue = report.open_issues[0]
            assert issue.fingerprint == "factory-owner-asks-unattended"
            assert "7 unattended" in issue.summary
            quote = repeated[0].in_force_version().summary
            assert quote[:60] in issue.summary
            assert quote[:61] not in issue.summary
            assert f"ask:{repeated[0].pk} x2" in issue.summary
            assert f"ask:{repeated[5].pk} x2" not in issue.summary
            for ask in repeated:
                ask.advance(AskState.PLANNED, Evidence(RefKind.NOTE, "plan"), actor=Actor.AGENT)
                ask.advance(AskState.IN_FLIGHT, Evidence(RefKind.NOTE, "start"), actor=Actor.AGENT)
            assert operational_health.reconcile_health().open_count == 0
        assert not DeferredQuestion.objects.exists()
        assert not BotPing.objects.exists()

    def test_unreadable_store_has_its_own_warning(self) -> None:
        with patch.object(OwnerAsk.objects, "unattended", side_effect=DatabaseError("synthetic unreadable store")):
            signals = DefaultOverlay().get_health_signals()
        signal = next(s for s in signals if s.fingerprint == "factory-owner-asks-unreadable")
        assert signal.severity == "warning"
        assert signal.kind == "owner-ask"

    def test_active_worker_clears_unattended_until_it_ends(self) -> None:
        ticket = Ticket.objects.create()
        ask = says_and_files(ticket=ticket)
        says_and_files(ask=ask)
        worker = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing", status=Task.Status.CLAIMED
        )
        assert not OwnerAsk.objects.unattended().exists()
        Task.objects.filter(pk=worker.pk).update(status=Task.Status.COMPLETED)
        assert list(OwnerAsk.objects.unattended()) == [ask]
