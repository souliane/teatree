"""A colleague's review admitted at a head goes on while its run does, at that head only; anything else ends it."""

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.review_origin import ORIGIN_KEY, OWN
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.ticket_external_review import schedule_external_review
from teatree.core.review.started_review import admitted_at, continuing_colleague_review
from tests._forge_heads import forge_shows
from tests._pr_open_state_stub import pr_open_state

_MR = "https://gitlab.com/acme/app/-/merge_requests/9"
_ADMITTED, _LATER = "a" * 40, "b" * 40


def _admitted(url: str = _MR, *, head: str = _ADMITTED) -> Ticket:
    """A colleague's review the admission let in at *head*, its run claimable."""
    ticket = Ticket.objects.create(issue_url=url, role=Ticket.Role.REVIEWER)
    with pr_open_state(PrOpenState.OPEN):
        assert isinstance(schedule_external_review(ticket, head_sha=head), Task)
    return Ticket.objects.get(pk=ticket.pk)


def _end_the_run(ticket: Ticket, *, status: str, error: str = "") -> None:
    task = ticket.tasks.get()
    Task.objects.filter(pk=task.pk).update(status=status)
    if error:
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=error)


class TestTheAdmittedHead(TestCase):
    def test_the_review_is_admitted_at_the_head_its_mint_was_let_in_at(self) -> None:
        ticket = _admitted()

        assert admitted_at(ticket, lambda: _ADMITTED)

    def test_a_reaim_of_the_running_review_to_a_later_head_ends_the_admission(self) -> None:
        ticket = _admitted()
        with pr_open_state(PrOpenState.OPEN):
            schedule_external_review(ticket, head_sha=_LATER)
        ticket.refresh_from_db()

        assert ticket.extra["reviewed_sha"] == _LATER
        assert not admitted_at(ticket, lambda: _LATER)
        assert not admitted_at(ticket, lambda: _ADMITTED)

    def test_a_reaim_away_and_back_is_admitted_again_once_it_aims_at_its_admitted_head(self) -> None:
        ticket = _admitted()
        with pr_open_state(PrOpenState.OPEN):
            schedule_external_review(ticket, head_sha=_LATER)
            ticket.refresh_from_db()
            assert not admitted_at(ticket, lambda: _LATER)
            schedule_external_review(ticket, head_sha=_ADMITTED)
        ticket.refresh_from_db()

        assert admitted_at(ticket, lambda: _ADMITTED)

    def test_a_verdict_bound_to_another_head_ends_the_admission(self) -> None:
        ticket = _admitted()
        ticket.bind_review_head(_LATER)

        assert not admitted_at(ticket, lambda: _ADMITTED)
        assert not admitted_at(ticket, lambda: _LATER)

    def test_a_review_minted_with_no_head_is_not_admitted_at_any(self) -> None:
        ticket = Ticket.objects.create(issue_url=_MR, role=Ticket.Role.REVIEWER, extra={"reviewed_sha": _ADMITTED})
        Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="reviewer"), phase="reviewing"
        )

        assert not admitted_at(ticket, lambda: _ADMITTED)

    def test_a_run_that_crashed_stays_admitted_so_it_runs_again(self) -> None:
        ticket = _admitted()
        _end_the_run(ticket, status=Task.Status.FAILED, error="the session died")

        assert admitted_at(ticket, lambda: _ADMITTED)

    def test_a_run_cancelled_by_hand_is_not_admitted_any_more(self) -> None:
        ticket = _admitted()
        _end_the_run(ticket, status=Task.Status.FAILED, error=f"{CANCELLED_PREFIX}dropped by hand")

        assert not admitted_at(ticket, lambda: _ADMITTED)


class TestAContinuingColleagueReview(TestCase):
    def test_a_running_review_at_the_current_head_continues(self) -> None:
        _admitted()
        forge_shows(_MR, head=_ADMITTED)

        assert continuing_colleague_review("acme/app", 9)

    def test_a_review_whose_run_ended_with_its_verdict_is_settled_and_does_not_continue(self) -> None:
        ticket = _admitted()
        forge_shows(_MR, head=_ADMITTED, reviewed_by_factory=True)
        _end_the_run(ticket, status=Task.Status.COMPLETED)

        assert not continuing_colleague_review("acme/app", 9)

    def test_a_later_head_on_the_forge_ends_it(self) -> None:
        _admitted()
        forge_shows(_MR, head=_LATER)

        assert not continuing_colleague_review("acme/app", 9)

    def test_an_unreadable_head_ends_it(self) -> None:
        _admitted()

        assert not continuing_colleague_review("acme/app", 9)

    def test_the_review_of_a_project_whose_path_only_ends_the_same_does_not_continue(self) -> None:
        nested = "https://gitlab.com/group/acme/app/-/merge_requests/9"
        _admitted(nested)
        forge_shows(nested, head=_ADMITTED)

        assert not continuing_colleague_review("acme/app", 9)

    def test_the_slug_matches_whatever_its_case(self) -> None:
        _admitted()
        forge_shows(_MR, head=_ADMITTED)

        assert continuing_colleague_review("Acme/App", 9)

    def test_the_review_of_an_own_merge_request_is_no_colleague_review(self) -> None:
        ticket = _admitted()
        ticket.merge_extra(set_keys={ORIGIN_KEY: OWN})
        forge_shows(_MR, head=_ADMITTED)

        assert not continuing_colleague_review("acme/app", 9)
