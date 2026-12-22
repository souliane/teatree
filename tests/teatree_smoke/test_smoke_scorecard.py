"""A scored smoke run: one stored row per run, one comment on its ticket, compared with the runs before it."""

import pytest
from django.test import TestCase

from teatree.core.models import PullRequest, Ticket
from teatree.ops.models import SmokeRunScore
from teatree.scorecard.constants import TICKET_KEY
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_rubric import Entry, Header, Rubric
from teatree.smoke.smoke_scorecard import OUTCOME_KEY, SCORE_KEY, SCORE_MARKER, outcome_of, score_runs
from teatree.smoke.worker_probes import SMOKE_RUN_KEY
from tests._send_gate import allow_forge_repos

_REPO = "example-group/tooling/example-factory"
_PROJECT = f"https://gitlab.com/{_REPO}"


class FakeHost:
    forge = "gitlab"

    def __init__(self, *, refuses: bool = False) -> None:
        self.comments: list[tuple[str, str]] = []
        self.refuses = refuses

    def post_issue_comment(self, *, issue_url: str, body: str) -> dict[str, object]:
        if self.refuses:
            msg = "the forge is away"
            raise RuntimeError(msg)
        self.comments.append((issue_url, body))
        return {"id": len(self.comments)}


def _rubric(run: str, *, failed: int = 0) -> Rubric:
    results = [smoke_rubric.FAILED] * failed + [smoke_rubric.WORKED] * (8 - failed) + [smoke_rubric.NOT_TESTABLE] * 2
    entries = [Entry(f"check-{number}", "x", "tested", result, "one line", "") for number, result in enumerate(results)]
    entries += [Entry(name, "gitlab", "tested", smoke_rubric.WORKED, "ok", "") for name in ("merge", "issue-closed")]
    return Rubric(Header(run, "2026-11-17", "rev-1", "box-a"), tuple(entries))


def _card(*, cost: float = 4.0, hours: float = 2.0, touches: int = 0) -> dict[str, object]:
    return {
        "cost_usd": cost,
        "cost_estimated_share": 0.75,
        "tokens": 1425,
        "elapsed_hours": hours,
        "failed": 0,
        "backward": 0,
        "repeated": 0,
        "stranded": [],
        "human_touches": [{"kind": "owner_answer"}] * touches,
    }


def _merged_run(number: int, *, failed: int = 0, card: dict[str, object] | None = None, version: str = "") -> Ticket:
    run = f"smoke-box-a-202611{number:02d}" + (f"-{version}" if version else "")
    ticket = Ticket.objects.create(
        overlay=FACTORY_OVERLAY,
        role=Ticket.Role.AUTHOR,
        issue_url=f"{_PROJECT}/-/work_items/{number}",
        state=Ticket.State.MERGED,
        extra={SMOKE_RUN_KEY: run, OUTCOME_KEY: outcome_of(_rubric(run, failed=failed))},
    )
    PullRequest.objects.create(
        ticket=ticket,
        overlay=FACTORY_OVERLAY,
        url=f"{_PROJECT}/-/merge_requests/{number}",
        repo=_REPO,
        iid=str(number),
        state=PullRequest.State.MERGED,
    )
    if card is not None:
        ticket.merge_extra(set_keys={TICKET_KEY: card})
    return ticket


@pytest.mark.usefixtures("private_forge_projects")
class TestScoringARun(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(_REPO)

    def test_the_first_run_is_stored_and_said_once_on_its_ticket_with_no_run_to_compare_with(self) -> None:
        ticket = _merged_run(1, card=_card())
        host = FakeHost()

        score_runs(host, FACTORY_OVERLAY)
        score_runs(host, FACTORY_OVERLAY)

        row = SmokeRunScore.objects.get()
        assert (row.run, row.instance, row.image, row.score, row.verdict) == (
            "smoke-box-a-20261101",
            "box-a",
            "rev-1",
            100,
            "green",
        )
        assert (row.worked, row.failed, row.blocked, row.not_testable) == (10, 0, 0, 2)
        assert (row.cost_usd, row.estimated_share, row.tokens, row.hours, row.no_baseline) == (
            4.0,
            0.75,
            1425,
            2.0,
            True,
        )
        [(url, body)] = host.comments
        assert url == ticket.issue_url
        assert body.startswith(f"{SCORE_MARKER} smoke-box-a-20261101")
        assert "Smoke score: 100 of 100 (green)" in body
        assert "no previous run yet" in body
        assert "75% of it estimated" in body
        ticket.refresh_from_db()
        assert ticket.extra[SCORE_KEY] == 100

    def test_a_later_run_is_compared_with_the_previous_one_and_the_best_of_the_last_runs(self) -> None:
        host = FakeHost()
        _merged_run(1, card=_card())
        score_runs(host, FACTORY_OVERLAY)
        _merged_run(2, failed=5, card=_card())
        score_runs(host, FACTORY_OVERLAY)
        _merged_run(3, failed=2, card=_card(cost=8.0, touches=1))

        score_runs(host, FACTORY_OVERLAY)

        scores = dict(SmokeRunScore.objects.values_list("run", "score"))
        assert scores == {"smoke-box-a-20261101": 100, "smoke-box-a-20261102": 80, "smoke-box-a-20261103": 85}
        body = host.comments[-1][1]
        assert "+5 against the previous run" in body
        assert "-15 against the best of the last 10 runs" in body
        assert not SmokeRunScore.objects.get(run="smoke-box-a-20261103").no_baseline

    def test_a_run_started_after_a_deploy_and_one_asked_for_are_each_compared_only_with_their_own_kind(self) -> None:
        host = FakeHost()
        _merged_run(1, card=_card())
        score_runs(host, FACTORY_OVERLAY)
        _merged_run(2, failed=5, card=_card(), version="a1b2c3d4e5f6")
        score_runs(host, FACTORY_OVERLAY)
        _merged_run(3, failed=2, card=_card(cost=8.0, touches=1))

        score_runs(host, FACTORY_OVERLAY)

        after_a_deploy, on_demand = host.comments[1][1], host.comments[2][1]
        assert SmokeRunScore.objects.get(run="smoke-box-a-20261102-a1b2c3d4e5f6").no_baseline
        assert "Started after a deploy" in after_a_deploy
        assert "no previous run yet" in after_a_deploy
        assert "Started on demand" in on_demand
        assert "-15 against the previous run" in on_demand

    def test_a_run_whose_ticket_card_is_not_ready_waits(self) -> None:
        _merged_run(1)
        host = FakeHost()

        assert score_runs(host, FACTORY_OVERLAY) == []
        assert not SmokeRunScore.objects.exists()
        assert host.comments == []

    def test_a_comment_the_forge_refuses_is_posted_on_the_next_tick_and_the_row_is_written_once(self) -> None:
        ticket = _merged_run(1, card=_card())

        score_runs(FakeHost(refuses=True), FACTORY_OVERLAY)
        ticket.refresh_from_db()
        assert SCORE_KEY not in ticket.extra
        host = FakeHost()
        score_runs(host, FACTORY_OVERLAY)

        assert SmokeRunScore.objects.count() == 1
        assert len(host.comments) == 1

    def test_a_run_above_the_cost_ceiling_says_so(self) -> None:
        _merged_run(1, card=_card(cost=500.0))
        host = FakeHost()

        score_runs(host, FACTORY_OVERLAY)

        assert "above the ceiling" in host.comments[0][1]
        assert SmokeRunScore.objects.get().over_cost_ceiling


class TestWhatTheRubricSays:
    def test_the_outcome_keeps_the_totals_the_deploy_and_the_two_delivery_rows(self) -> None:
        rubric = _rubric("smoke-box-a-20261101", failed=3)

        assert outcome_of(rubric) == {
            "instance": "box-a",
            "image": "rev-1",
            "totals": {"worked": 7, "failed": 3, "blocked": 0, "not testable yet": 2},
            "merged": True,
            "issue_closed": True,
        }
