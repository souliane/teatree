import datetime as dt

import pytest
from django.utils import timezone

from teatree.core import agent_admission
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import Decision
from teatree.core.models import AutoReviewDispatch, MRReviewLock, PullRequest, Session, Task, Ticket
from teatree.loop.phases import orchestrate
from tests._expedite_kit import due_today, expedite_rows
from tests._machine_probe import pinned_capacity_inputs

SLUG = "example-group/tooling/example-factory"
PR_ID = 812
HEAD = "feedfacecafebabe1234567890abcdef12345678"
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}"


class _Seats:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        monkeypatch.setattr(measured_runtime, "recorded_count", lambda: self.count)
        monkeypatch.setattr(agent_admission, "read_capacity", self._capacity)

    def _capacity(self, _running: int) -> Decision:
        return Decision(self.count, "headroom", self.count, hold=False, inputs=pinned_capacity_inputs())


@pytest.fixture
def seats(monkeypatch: pytest.MonkeyPatch) -> _Seats:
    return _Seats(monkeypatch)


def _author_ticket(*, expedited: bool, number: int = 900) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        overlay="t3-teatree",
        extra=due_today(expedited=expedited),
        issue_url=f"https://gitlab.com/{SLUG}/-/work_items/{number}",
    )
    PullRequest.objects.create(ticket=ticket, url=PR_URL, repo=SLUG, iid=str(PR_ID))
    return ticket


def _expedited_coding_task(number: int) -> Task:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        overlay="t3-teatree",
        extra=due_today(),
        issue_url=f"https://gitlab.com/{SLUG}/-/work_items/{number}",
    )
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return Task.objects.create(ticket=ticket, session=session, phase="coding")


def _dispatch() -> AutoReviewDispatch:
    row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay="t3-teatree")
    assert row is not None
    assert row.task is not None
    return row


def _running_review() -> tuple[Task, dt.datetime]:
    """The dispatched review once a worker claimed it, and when its lease ends."""
    task = _dispatch().task
    assert task is not None
    now = timezone.now()
    lease = now + dt.timedelta(minutes=5)
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.CLAIMED, claimed_by="worker", claimed_at=now, lease_expires_at=lease
    )
    return task, lease


def _expire_claims() -> None:
    past = timezone.now() - dt.timedelta(minutes=1)
    AutoReviewDispatch.objects.filter(slug=SLUG, pr_id=PR_ID).update(deadline=past)
    MRReviewLock.objects.filter(slug=SLUG, pr_id=PR_ID).update(deadline=past)


def _open_review_tasks() -> list[Task]:
    return list(Task.objects.filter(phase="reviewing", status__in=Task.Status.active()))


class TestAutoReviewDispatchSeat:
    @pytest.mark.django_db
    def test_the_reviewer_ticket_of_an_expedited_author_ticket_is_expedited(self) -> None:
        _author_ticket(expedited=True)

        row = _dispatch()

        assert row.task is not None
        assert row.task.ticket.role == Ticket.Role.REVIEWER
        assert row.task.ticket.due_now is True

    @pytest.mark.django_db
    def test_the_reviewer_ticket_of_an_ordinary_author_ticket_stays_ordinary(self) -> None:
        _author_ticket(expedited=False)

        row = _dispatch()

        assert row.task is not None
        assert row.task.ticket.due_now is False

    @pytest.mark.django_db
    def test_an_existing_reviewer_ticket_follows_the_author_ticket_when_it_is_expedited_later(self) -> None:
        author = _author_ticket(expedited=False)
        _dispatch()
        expedite_rows(Ticket.objects.filter(pk=author.pk))
        _expire_claims()

        row = _dispatch()

        assert row.task is not None
        assert row.task.ticket.due_now is True

    @pytest.mark.django_db
    def test_the_orchestrator_seats_the_review_while_every_author_task_is_expedited(self, seats: _Seats) -> None:
        _author_ticket(expedited=True)
        _expedited_coding_task(901)
        row = _dispatch()
        seats.count = 1

        manifest = orchestrate.orchestrate_phase()

        assert [entry.task_id for entry in manifest.entries] == [row.task_id]

    @pytest.mark.django_db
    def test_re_arming_an_expired_dispatch_leaves_one_open_review_task(self) -> None:
        _author_ticket(expedited=True)
        first = _dispatch()
        _expire_claims()

        again = _dispatch()

        open_tasks = _open_review_tasks()
        assert [task.pk for task in open_tasks] == [again.task_id]
        retired = Task.objects.get(pk=first.task_id)
        assert retired.status == Task.Status.FAILED
        assert retired.failure_reason.startswith("superseded: ")

    @pytest.mark.django_db
    def test_re_arming_never_retires_a_review_task_that_is_running(self) -> None:
        _author_ticket(expedited=True)
        running, lease = _running_review()
        _expire_claims()

        again = _dispatch()

        running.refresh_from_db()
        assert (running.status, running.lease_expires_at) == (Task.Status.CLAIMED, lease)
        assert running.owns_phase_slot
        assert again.task is not None
        assert again.task.pk != running.pk
        assert not again.task.owns_phase_slot

    @pytest.mark.django_db
    def test_a_running_review_is_not_replaced_while_another_review_task_holds_the_tickets_slot(self) -> None:
        _author_ticket(expedited=True)
        running, lease = _running_review()
        scheduled = Task.objects.create(ticket=running.ticket, session=running.session, phase="review")
        _expire_claims()

        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL) is None

        running.refresh_from_db()
        assert (running.status, running.lease_expires_at) == (Task.Status.CLAIMED, lease)
        assert AutoReviewDispatch.objects.get(slug=SLUG, pr_id=PR_ID).task == running
        assert set(Task.objects.filter(ticket=running.ticket)) == {running, scheduled}

        Task.objects.filter(pk=scheduled.pk).update(status=Task.Status.COMPLETED)

        assert _dispatch().task != running

    @pytest.mark.django_db
    def test_re_arming_a_review_parked_for_a_usage_window_keeps_the_replacement_out_of_that_window(self) -> None:
        _author_ticket(expedited=True)
        first = _dispatch()
        window_end = timezone.now() + dt.timedelta(hours=2)
        Task.objects.get(pk=first.task_id).park(not_before=window_end)
        _expire_claims()

        again = _dispatch()

        replacement = Task.objects.get(pk=again.task_id)
        assert replacement.pk != first.task_id
        assert replacement.not_before == window_end
        assert Task.objects.get(pk=first.task_id).status == Task.Status.FAILED
