"""The previous merged smoke run left no checkout, no database and no unshipped work behind."""

from types import SimpleNamespace

import pytest

from teatree.core.models import Ticket, UnshippedWorkRecord, Worktree
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED
from teatree.smoke.worker_probes import SMOKE_RUN_KEY, RunContext
from teatree.ticket_database import database_reclaim

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("local_shared_db_password")]

_SLUG = "example-group/tooling/example-factory"


def _run(number: int, state: str, **extra: str) -> Ticket:
    return Ticket.objects.create(
        overlay=FACTORY_OVERLAY,
        role=Ticket.Role.AUTHOR,
        state=state,
        issue_url=f"https://gitlab.com/{_SLUG}/-/work_items/{number}",
        extra={SMOKE_RUN_KEY: f"smoke-box-a-2026111{number % 10}", **extra},
    )


def _service(monkeypatch: pytest.MonkeyPatch, *names: str, returncode: int = 0) -> None:
    listing = "".join(f"{name}\t100\t0\t1790000000\t\n" for name in names)
    monkeypatch.setattr(
        database_reclaim,
        "run_allowed_to_fail",
        lambda *_a, **_kw: SimpleNamespace(returncode=returncode, stdout=listing),
    )


def _probe(current: Ticket) -> tuple[str, str]:
    result = WORKER_CHECKS["previous-run-reclaimed"](RunContext(current, {}))
    return result.result, result.evidence


class TestPreviousRunProbe:
    def test_the_first_run_has_no_previous_run_to_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _service(monkeypatch)
        _run(1, Ticket.State.PR_OPENED, branch="smoke-old")

        assert _probe(_run(2, Ticket.State.MERGED))[0] == NOT_TESTABLE

    def test_a_previous_run_that_left_nothing_worked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        previous = _run(1, Ticket.State.DELIVERED, branch="smoke-old")
        current = _run(3, Ticket.State.MERGED)
        _service(monkeypatch, "wt_999", f"wt_{current.pk}", "postgres")

        assert _probe(current) == (
            WORKED,
            f"run of ticket {previous.pk}: 0 checkouts, 0 databases and 0 checkouts with unshipped work left",
        )

    def test_a_previous_run_that_left_a_checkout_a_database_and_untracked_work_failed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        previous = _run(1, Ticket.State.MERGED, branch="smoke-old")
        Worktree.objects.create(
            overlay=FACTORY_OVERLAY, ticket=previous, repo_path="example-factory", branch="smoke-old", db_name=""
        )
        UnshippedWorkRecord.objects.create(
            checkout_path="/work/smoke-old", branch="smoke-old", overlay=FACTORY_OVERLAY, dirty_paths=["notes.txt"]
        )
        UnshippedWorkRecord.objects.create(checkout_path="/work/other", branch="other", overlay=FACTORY_OVERLAY)
        _service(monkeypatch, f"wt_{previous.pk}", f"test_wt_{previous.pk}_gw1")

        result, evidence = _probe(_run(2, Ticket.State.MERGED))

        assert (result, evidence) == (
            FAILED,
            f"run of ticket {previous.pk}: 1 checkouts, 2 databases and 1 checkouts with unshipped work left",
        )

    @pytest.mark.parametrize("left", ["checkout", "database", "unshipped work"])
    def test_a_previous_run_that_left_any_one_of_them_failed(self, monkeypatch: pytest.MonkeyPatch, left: str) -> None:
        previous = _run(1, Ticket.State.MERGED, branch="smoke-old")
        if left == "checkout":
            Worktree.objects.create(
                overlay=FACTORY_OVERLAY, ticket=previous, repo_path="example-factory", branch="smoke-old", db_name=""
            )
        if left == "unshipped work":
            UnshippedWorkRecord.objects.create(
                checkout_path="/work/smoke-old",
                branch="smoke-old",
                overlay=FACTORY_OVERLAY,
                unpushed_commits=["abc1234"],
            )
        _service(monkeypatch, *([f"wt_{previous.pk}"] if left == "database" else []))

        assert _probe(_run(2, Ticket.State.MERGED))[0] == FAILED

    def test_a_previous_run_that_names_no_branch_is_blocked_never_worked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _run(1, Ticket.State.MERGED)
        _service(monkeypatch)

        assert _probe(_run(2, Ticket.State.MERGED))[0] == BLOCKED

    def test_an_unlistable_database_service_is_blocked_never_worked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _run(1, Ticket.State.MERGED, branch="smoke-old")
        _service(monkeypatch, returncode=2)

        assert _probe(_run(2, Ticket.State.MERGED))[0] == BLOCKED
