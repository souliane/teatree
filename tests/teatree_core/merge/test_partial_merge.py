"""A merged pull request that links its issue without closing it holds the ticket unless it delivers every item.

The reading tests use paraphrased shapes of real merged bodies. The keystone tests drive
``merge_ticket_pr`` and then the board's per-tick reconcile, with only the GitLab HTTP client
and the issue read stubbed.
"""

import io
import logging
from contextlib import AbstractContextManager, redirect_stdout
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.cli.doctor.checks_blank_work_overlays import check_blank_work_overlays
from teatree.core.merge import merge_ticket_pr
from teatree.core.merge.partial_merge import MergedPrReading, PrLink, blocks_settlement, read_merged_pr
from teatree.core.merge.post_hook import record_merge_and_advance
from teatree.core.models import MergeAudit, MergeClear, PullRequest, Rubric, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_partial_merge import settlement_block
from teatree.utils.pr_ref import PrRef
from tests._forge_stub import CLEAN_PR_BODY, CLEAN_PR_TITLE
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.teatree_core.merge.partial_merge_helpers import activate_factory_off
from tests.teatree_core.models.test_plan_artifact_record import _full_adequacy
from tests.teatree_core.test_merge_execution import _clear

_ISSUE_URL = "https://gitlab.com/souliane/teatree/-/issues/4242"
_REQUEST = PrRef("souliane/teatree", 859, host="gitlab.com")
_ISSUE_READ = "teatree.backends.gitlab.client.GitLabCodeHost.get_issue"
_DELIVERY_READ = "teatree.core.merge.partial_merge.delivered_on_default_branch"


class TestPartialMergeDryRun(TestCase):
    def _prediction_matches_apply(self, state: str, *, same_pr: bool = False) -> None:
        ticket = _ticket_in(state)
        reading = MergedPrReading(PrLink.NON_CLOSING, ("Finish the remaining group",))
        read = (reading, "https://gitlab.com/souliane/teatree/-/merge_requests/860")
        if same_pr:
            PullRequest.objects.create(
                ticket=ticket, url=read[1], repo="souliane/teatree", iid="860", state=PullRequest.State.MERGED
            )
            ticket.merge_extra(
                set_keys={
                    "partial_merge_hold": {"merged_pr": "souliane/teatree#860", "unmet": list(reading.unmet)},
                    "reopened_over_pr_urls": [read[1]],
                }
            )
        before = dict(ticket.extra)
        tasks = list(Task.objects.values_list("pk", flat=True))

        preview = settlement_block(ticket, read, reason="merged PR row", dry_run=True)

        ticket.refresh_from_db()
        assert ticket.state == state
        assert ticket.extra == before
        assert list(Task.objects.values_list("pk", flat=True)) == tasks
        applied = settlement_block(ticket, read, reason="merged PR row", dry_run=False)
        ticket.refresh_from_db()
        assert preview is not None
        assert applied is not None
        assert preview.to_state == ticket.state == applied.to_state
        assert not preview.applied
        assert ticket.state != Ticket.State.MERGED
        if same_pr:
            assert ticket.state == state

    def test_plan_recorded_predicts_its_unchanged_state_when_planning_cannot_restart(self) -> None:
        self._prediction_matches_apply(Ticket.State.PLAN_RECORDED)

    def test_paused_plan_recorded_predicts_its_manual_hold_state(self) -> None:
        activate_factory_off()
        self._prediction_matches_apply(Ticket.State.PLAN_RECORDED)

    def test_coded_predicts_the_rework_transition(self) -> None:
        self._prediction_matches_apply(Ticket.State.CODED)

    def test_same_merged_pr_predicts_preserved_coded_work(self) -> None:
        activate_factory_off()
        self._prediction_matches_apply(Ticket.State.CODED, same_pr=True)

    def test_a_verified_remainder_is_durable_without_a_planning_transition(self) -> None:
        ticket = _ticket_in(Ticket.State.PLAN_RECORDED)
        reading = MergedPrReading(PrLink.NON_CLOSING, ("remaining work",))

        assert blocks_settlement(ticket, reading, merged_pr="https://gitlab.com/souliane/teatree/-/merge_requests/860")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert ticket.extra["partial_merge_hold"] == {
            "merged_pr": "souliane/teatree#860",
            "unmet": ["remaining work"],
        }


_STATUS_TABLE = """Part of #4242

## Acceptance status

| Item | Status | Evidence |
| --- | --- | --- |
| 1. Route rows for the three phases | **Unmet** | Not in this change. Stays on #4242. |
| 2a. Plugin probe refusal | **Met in code, live receipt pending** | Canary check added. |
| 2b. Mount of the checkouts | **Partly met** | Refusal names the path. Not done: re-homing live rows. |
| 2d. Unreadable issue body | **Met** | Empty body for forge-less tickets. |
"""
_OPEN_LINE = "Part of #4242\n\nopen: items 1, 2h, 3 and 4 above are not delivered here; they stay on #4242.\n"
_REMAINING_AFTER = "Relates to #4242\n\n- Remaining after this PR: the retro route rows and the live measurement.\n"
_ISSUE_REMAINS_OPEN = (
    "Part of #4242 (a merge never closes an issue).\n\nThe issue remains open: step two is still to do.\n"
)
_STAYS_ON_THIS_ISSUE = "Part of #4242\n\nThe live measurement stays on #4242.\n"
_BOILERPLATE = (
    "Tidies the widget.\n\n"
    "## Update at abc1234 (live head)\n"
    "- Independent review at this head: no blocking finding. The remaining readers moved. "
    "Nit-class points are listed for follow-ups.\n"
    "- Related issue: Part of #4242 (a merge never closes an issue).\n"
)
_OTHER_ISSUE_STAYS = "Part of #4242\n\nThe second step stays on #9999.\n"
_NOTHING_OPEN = "Part of #4242\n\nUnmet: none.\n"
_SPACE_AT_THE_CAP = "Part of #4242\n\nUnmet: " + "x" * 299 + " and then more words\n"
_OPEN_CAVEAT = "Part of #4242\n\nopen: independent review still needs completion before merge.\n"
_KEEPS_ISSUE_OPEN = "Part of #4242\n\nThis change keeps the issue open: the link rules need a separate path.\n"

_QUOTED_MARKERS = (
    "Part of #4242\n\n"
    "A body that says `does not close` or `the issue remains open` in code declares nothing.\n\n"
    "> The issue remains open: a quoted description of the marker.\n\n"
    "```\nUnmet: inside a fence\n```\n"
)
_PLAIN_MARKERS = "Part of #4242\n\nThis change does not close the issue: step two is still to do.\n"

_NO_ITEMS_ISSUE = {"state": "open", "body": "Do the thing."}
_ITEMS = ("Route rows exist for the three phases", "The probe refuses a missing plugin", "Live rows are re-homed")
_ISSUE_SHAPES = {
    "numbered": "## Acceptance\n\n1. Route rows exist for the three phases\n2. The probe refuses a missing plugin\n"
    "3. Live rows are re-homed\n",
    "bullets": "## Acceptance\n- Route rows exist for the three phases\n- The probe refuses a missing plugin\n"
    "- Live rows are re-homed\n",
    "checkboxes": "## Acceptance\n- [ ] Route rows exist for the three phases\n- [ ] The probe refuses a missing "
    "plugin\n- [ ] Live rows are re-homed\n",
    "dated section": "## Acceptance\n- Route rows exist for the three phases\n- The probe refuses a missing plugin\n\n"
    "## Request added (2026-10-31)\n\n## Acceptance\n- Live rows are re-homed\n",
}
_LINK_PHRASES = ("Part of", "Relates to", "Related to", "Tracks", "Touches", "Refs")


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The author gate is exercised by test_merge_execution_author_gate.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _ticket() -> Ticket:
    return Ticket(issue_url=_ISSUE_URL, issue_number="4242", repo_namespaced_key="souliane/teatree#4242")


@pytest.mark.parametrize(
    ("body", "unmet"),
    [
        (_STATUS_TABLE, ("1. Route rows for the three phases", "2b. Mount of the checkouts")),
        (_OPEN_LINE, ("open: items 1, 2h, 3 and 4 above are not delivered here; they stay on #4242.",)),
        (_REMAINING_AFTER, ("the retro route rows and the live measurement.",)),
        (_ISSUE_REMAINS_OPEN, ("The issue remains open: step two is still to do.",)),
        (_STAYS_ON_THIS_ISSUE, ("The live measurement stays on #4242.",)),
        (_KEEPS_ISSUE_OPEN, ("This change keeps the issue open: the link rules need a separate path.",)),
    ],
    ids=[
        "status-table",
        "open-line",
        "remaining-after",
        "issue-remains-open",
        "stays-on-this-issue",
        "keeps-issue-open",
    ],
)
def test_a_declared_remainder_is_named_from_the_body(body: str, unmet: tuple[str, ...]) -> None:
    reading = MergedPrReading.parse(body, _ticket(), request=_REQUEST)

    assert reading.link is PrLink.NON_CLOSING
    assert reading.unmet == unmet
    assert reading.leaves_remainder


@pytest.mark.parametrize(
    "body",
    [_BOILERPLATE, _OTHER_ISSUE_STAYS, _NOTHING_OPEN, _OPEN_CAVEAT],
    ids=["boilerplate", "other-issue", "unmet-none", "open-caveat"],
)
def test_a_part_of_link_with_no_declared_remainder_leaves_none(body: str) -> None:
    reading = MergedPrReading.parse(body, _ticket(), request=_REQUEST)

    assert reading.link is PrLink.NON_CLOSING
    assert not reading.leaves_remainder


def test_marker_words_inside_code_spans_quotes_and_fences_declare_nothing() -> None:
    reading = MergedPrReading.parse(_QUOTED_MARKERS, _ticket(), request=_REQUEST)

    assert reading.link is PrLink.NON_CLOSING
    assert reading.unmet == ()


def test_the_same_marker_words_as_a_plain_sentence_still_declare_a_remainder() -> None:
    reading = MergedPrReading.parse(_PLAIN_MARKERS, _ticket(), request=_REQUEST)

    assert reading.unmet == ("This change does not close the issue: step two is still to do.",)


@pytest.mark.parametrize(
    ("body", "link"),
    [
        ("Closes #4242\n\nopen: the rest.\n", PrLink.CLOSING),
        ("Fixes souliane/teatree#4242. Remaining after this PR: nothing real.", PrLink.CLOSING),
        ("Part of https://gitlab.com/souliane/teatree/-/issues/4242\n\nopen: step two\n", PrLink.NON_CLOSING),
        ("Related to souliane/teatree#4242\n\nopen: step two\n", PrLink.NON_CLOSING),
        ("Tracks #4242\n\nopen: step two\n", PrLink.NON_CLOSING),
        ("Moves the widget (#4242).\n", PrLink.NON_CLOSING),
        ("Part of #1111\n\nopen: step two\n", PrLink.NONE),
        ("Part of other/repo#4242\n\nopen: step two\n", PrLink.NONE),
        ("Tidies the widget.\n\nopen: step two\n", PrLink.NONE),
    ],
    ids=[
        "closing-wins",
        "closing-qualified",
        "partial-url",
        "related-qualified",
        "tracks",
        "bare-mention",
        "other-issue",
        "other-repo",
        "no-link",
    ],
)
def test_the_link_is_read_for_the_tickets_own_issue_only(body: str, link: PrLink) -> None:
    assert MergedPrReading.parse(body, _ticket(), request=_REQUEST).link is link


def test_a_remainder_item_cut_at_the_cap_carries_no_trailing_space() -> None:
    (item,) = MergedPrReading.parse(_SPACE_AT_THE_CAP, _ticket(), request=_REQUEST).unmet

    assert item == "x" * 299


class _BodyStub(GitLabApiStub):
    """The keystone GitLab stub, answering the title/description read with the scripted body."""

    def __init__(self, body: str, *, unreadable_after_merge: bool = False, forge_closes: bool | None = None) -> None:
        super().__init__(title=CLEAN_PR_TITLE, description=body)
        self.unreadable_after_merge = unreadable_after_merge
        self.forge_closes = "Closes #4242" in body if forge_closes is None else forge_closes

    def get_json(self, endpoint: str) -> object:
        result = super().get_json(endpoint)
        if (
            isinstance(result, dict)
            and (iid := endpoint.rsplit("/", 1)[-1]).isdigit()
            and "/merge_requests/" in endpoint
        ):
            result["web_url"] = f"https://gitlab.com/souliane/teatree/-/merge_requests/{iid}"
            self.web_url = str(result["web_url"])
        return result

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        if "/closed_by?" in endpoint and self.forge_closes:
            return [{"web_url": self.web_url, "state": "merged", "target_branch": "main"}]
        return super().get_json_paginated(endpoint, require_list=require_list)

    def _merge_request(self) -> dict[str, object]:
        payload = super()._merge_request()
        if self.unreadable_after_merge and self.merged:
            payload["title"] = ""
        return payload


def _issue_read(issue: dict[str, str] | Exception) -> AbstractContextManager[MagicMock]:
    return (
        patch(_ISSUE_READ, side_effect=issue)
        if isinstance(issue, Exception)
        else patch(_ISSUE_READ, return_value=issue)
    )


def _merge(
    ticket: Ticket,
    body: str | _BodyStub,
    *,
    pr_id: int = 859,
    issue: dict[str, str] | Exception = _NO_ITEMS_ISSUE,
) -> str:
    clear = _clear(ticket, pr_id=pr_id)
    stub = _BodyStub(body) if isinstance(body, str) else body
    with patch_gitlab(stub), _issue_read(issue):
        return merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop").ticket_state


def _ticket_in(state: str, *, issue_url: str = _ISSUE_URL) -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=issue_url, state=state)
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url="https://gitlab.com/souliane/teatree/-/merge_requests/859",
        repo="souliane/teatree",
        iid="859",
    )
    return ticket


def _work_waiting() -> list[int]:
    """Every task a merge left to run; the review and the critic it rests on have already returned."""
    return list(Task.objects.filter(status__in=Task.Status.active()).values_list("pk", flat=True))


def _planning_tasks(ticket: Ticket) -> list[Task]:
    return list(Task.objects.filter(ticket=ticket, phase="planning", status=Task.Status.PENDING))


class TestPartOfWithDeclaredRemainder(TestCase):
    def test_the_ticket_stays_out_of_merged_and_one_planning_task_names_the_unmet_items(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        state = _merge(ticket, _STATUS_TABLE)

        ticket.refresh_from_db()
        assert state == ticket.state == Ticket.State.WORK_STARTED
        (task,) = _planning_tasks(ticket)
        assert "1. Route rows for the three phases" in task.execution_reason
        assert "2b. Mount of the checkouts" in task.execution_reason
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 1

    def test_the_boards_per_tick_reconcile_does_not_merge_the_held_ticket(self) -> None:
        for held_from in (
            Ticket.State.REVIEW_REQUESTED,
            Ticket.State.PR_OPENED,
            Ticket.State.CODED,
            Ticket.State.TESTED,
            Ticket.State.SELF_REVIEWED,
            Ticket.State.WORK_STARTED,
            Ticket.State.NOT_STARTED,
        ):
            with self.subTest(held_from=held_from):
                Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
                ticket = _ticket_in(held_from)

                _merge(ticket, _OPEN_LINE)
                reconcile_board(probe_forge=False)

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.WORK_STARTED
                assert len(_planning_tasks(ticket)) == 1

    def test_the_merged_branch_is_no_longer_bound_to_its_pull_request(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        merged_url = "https://gitlab.com/souliane/teatree/-/merge_requests/859"
        other_url = "https://gitlab.com/souliane/teatree/-/merge_requests/12"
        Ticket.objects.filter(pk=ticket.pk).update(
            extra={"pr_url_by_branch": {"5670-first-step": merged_url, "other-branch": other_url}}
        )
        ticket.refresh_from_db()

        _merge(ticket, _STATUS_TABLE)

        ticket.refresh_from_db()
        assert ticket.extra["pr_url_by_branch"] == {"other-branch": other_url}

    def test_paused_plan_recorded_hold_releases_only_the_landed_branch(self) -> None:
        activate_factory_off()
        ticket = _ticket_in(Ticket.State.PLAN_RECORDED)
        merged_url = "https://gitlab.com/souliane/teatree/-/merge_requests/859"
        other_url = "https://gitlab.com/souliane/teatree/-/merge_requests/12"
        ticket.merge_extra(set_keys={"pr_url_by_branch": {"first-step": merged_url, "other": other_url}})
        before = _work_waiting()

        assert _merge(ticket, _STATUS_TABLE) == Ticket.State.PLAN_RECORDED

        ticket.refresh_from_db()
        assert ticket.extra["pr_url_by_branch"] == {"other": other_url}
        assert ticket.extra["partial_merge_hold"]["merged_pr"] == "souliane/teatree#859"
        assert _work_waiting() == before

    def test_the_doctor_accepts_a_held_ticket_whose_merged_branch_was_released(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        merged_url = "https://gitlab.com/souliane/teatree/-/merge_requests/859"
        Ticket.objects.filter(pk=ticket.pk).update(
            extra={"pr_urls": [merged_url], "pr_url_by_branch": {"5670-first-step": merged_url}}
        )
        ticket.refresh_from_db()

        _merge(ticket, _STATUS_TABLE)

        output = io.StringIO()
        with redirect_stdout(output):
            passed = check_blank_work_overlays()
        assert passed is True, output.getvalue()

    def test_the_doctor_still_flags_an_open_pull_request_with_no_branch(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        open_url = "https://gitlab.com/souliane/teatree/-/merge_requests/12"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=open_url, repo="souliane/teatree", iid="12")
        Ticket.objects.filter(pk=ticket.pk).update(extra={"pr_urls": [open_url], "pr_url_by_branch": {}})

        output = io.StringIO()
        with redirect_stdout(output):
            passed = check_blank_work_overlays()

        assert passed is False
        assert "1 unresolved PR branch row(s)" in output.getvalue()

    def test_an_item_cut_at_the_cap_on_a_space_is_still_recognised_by_a_second_merge(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        _merge(ticket, _SPACE_AT_THE_CAP)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)

        state = _merge(ticket, _SPACE_AT_THE_CAP, pr_id=860)

        assert state == Ticket.State.WORK_STARTED
        assert len(_planning_tasks(ticket)) == 1

    def test_a_second_merge_declaring_the_identical_remainder_keeps_the_issue_held(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        _merge(ticket, _STATUS_TABLE)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)

        state = _merge(ticket, _STATUS_TABLE, pr_id=860)

        assert state == Ticket.State.WORK_STARTED
        assert len(_planning_tasks(ticket)) == 1


class TestPartOfWhileFactoryOff(TestCase):
    def test_a_paused_planned_hold_preserves_later_manual_coding(self) -> None:
        activate_factory_off()
        ticket = _ticket_in(Ticket.State.PLAN_RECORDED)
        PlanArtifact.record(
            ticket=ticket,
            plan_text="Implement the remaining group through manual gated phases without scheduling a worker",
            recorded_by="manual-planner",
            base_sha="a" * 40,
            adequacy=_full_adequacy(),
        )
        tasks_before = _work_waiting()

        assert _merge(ticket, _STATUS_TABLE) == Ticket.State.PLAN_RECORDED
        ticket.refresh_from_db()
        ticket.code(schedule_followup=False)
        ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

        clear = MergeClear.objects.get(ticket=ticket)
        with patch_gitlab(_BodyStub(_STATUS_TABLE)), _issue_read(_NO_ITEMS_ISSUE):
            reading = read_merged_pr(clear, "souliane/teatree")
        result = settlement_block(
            ticket,
            (reading, "https://gitlab.com/souliane/teatree/-/merge_requests/859"),
            reason="merged PR row",
            dry_run=False,
        )

        ticket.refresh_from_db()
        assert result is not None
        assert result.to_state == ticket.state == Ticket.State.CODED
        assert _work_waiting() == tasks_before

    def test_repeated_group_merges_hold_the_issue_without_minting_factory_work(self) -> None:
        activate_factory_off()
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        tasks_before = _work_waiting()

        for pr_id in (859, 860):
            if pr_id == 860:
                ticket.refresh_from_db()
                remainder = ticket.extra["partial_merge_hold"]
                Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)
                ticket.refresh_from_db()
                ticket.rework()
                ticket.save()
                ticket.refresh_from_db()
                assert ticket.extra["partial_merge_hold"] == remainder
                PullRequest.objects.create(
                    ticket=ticket,
                    overlay=ticket.overlay,
                    url="https://gitlab.com/souliane/teatree/-/merge_requests/860",
                    repo="souliane/teatree",
                    iid="860",
                )
                Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)
                ticket.refresh_from_db()

            state = _merge(ticket, _STATUS_TABLE, pr_id=pr_id)
            reconcile_board(probe_forge=False)

            ticket.refresh_from_db()
            assert state == ticket.state == Ticket.State.WORK_STARTED
            assert _work_waiting() == tasks_before
            assert PullRequest.objects.get(ticket=ticket, iid=str(pr_id)).state == PullRequest.State.MERGED
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 2


class TestMergeSettlement(TestCase):
    def test_settlement_needs_a_verified_relation_or_a_complete_related_request(self) -> None:
        bodies = {
            "closing keyword beside a remainder": ("Closes #4242\n\nopen: the rest stays on #4242.\n", True),
            "related with no acceptance section": (_BOILERPLATE, False),
            "unrelated body": (CLEAN_PR_BODY, False),
            "link to another issue": ("Part of #1111\n\nopen: step two\n", False),
        }
        for name, (body, settles) in bodies.items():
            with self.subTest(name):
                Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
                ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

                assert (_merge(ticket, body) == Ticket.State.MERGED) is settles
                assert _planning_tasks(ticket) == []

    def test_a_forge_closing_relation_can_settle_even_when_the_body_has_no_link(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        stub = _BodyStub(CLEAN_PR_BODY, forge_closes=True)

        assert _merge(ticket, stub) == Ticket.State.MERGED
        with patch_gitlab(stub):
            reading = read_merged_pr(MergeClear.objects.get(ticket=ticket), "souliane/teatree")
        assert reading.link is PrLink.CLOSING

    def test_a_bare_closing_link_in_another_repository_cannot_settle_the_ticket(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED, issue_url="https://gitlab.com/team/other/-/issues/4242")
        clear = _clear(ticket)
        stub = _BodyStub("Closes #4242", forge_closes=False)
        stub.state = "merged"

        with patch_gitlab(stub):
            state = record_merge_and_advance(
                clear=clear, merged_sha=stub.merge_sha, required_checks_status="success", repo_slug="souliane/teatree"
            )
        ticket.refresh_from_db()
        assert state == ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_later_closing_pull_request_merges_the_held_ticket(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://gitlab.com/souliane/teatree/-/merge_requests/860",
            repo="souliane/teatree",
            iid="860",
        )
        _merge(ticket, _STATUS_TABLE)

        assert _merge(ticket, "Closes #4242\n", pr_id=860) == Ticket.State.MERGED
        ticket.refresh_from_db()
        assert "partial_merge_hold" not in ticket.extra

    def test_a_later_related_request_with_no_closing_relation_keeps_the_held_ticket(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        _merge(ticket, _STATUS_TABLE)

        assert _merge(ticket, _BOILERPLATE, pr_id=860) == Ticket.State.WORK_STARTED
        ticket.refresh_from_db()
        assert "partial_merge_hold" in ticket.extra

    def test_a_related_request_settles_once_the_default_branch_delivers_the_issue(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with patch(_DELIVERY_READ, return_value=True) as delivered:
            assert _merge(ticket, _BOILERPLATE) == Ticket.State.MERGED
        delivered.assert_called_once_with(ticket, _NO_ITEMS_ISSUE, landed="")

    def test_a_related_request_with_nothing_delivered_on_the_default_branch_is_a_definite_refusal(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with patch_gitlab(_BodyStub(_BOILERPLATE)), _issue_read(_NO_ITEMS_ISSUE):
            reading = read_merged_pr(_clear(ticket), "souliane/teatree")

        assert reading.unreadable == ""
        assert reading.settlement_refusal(ticket) == reading.unproven != ""

    def test_a_related_request_stays_unread_while_its_default_branch_cannot_be_read(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with patch(_DELIVERY_READ, side_effect=TimeoutError("git ls-remote")):
            assert _merge(ticket, _BOILERPLATE) == Ticket.State.REVIEW_REQUESTED
            with patch_gitlab(_BodyStub(_BOILERPLATE)), _issue_read(_NO_ITEMS_ISSUE):
                reading = read_merged_pr(MergeClear.objects.get(ticket=ticket), "souliane/teatree")

        assert reading.unreadable
        assert reading.settlement_refusal(ticket) == reading.unreadable

    def test_a_delivery_check_its_configuration_cannot_run_refuses_with_the_reason(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        Ticket.objects.filter(pk=ticket.pk).update(repos=["souliane/teatree"])
        ticket.refresh_from_db()
        clear = _clear(ticket)
        Rubric.populate(ticket, ["Do the thing."])

        with (
            patch_gitlab(_BodyStub(_BOILERPLATE)),
            _issue_read(_NO_ITEMS_ISSUE),
            patch.object(type(get_overlay_for_ticket(ticket)), "repo_clone_url", return_value=""),
        ):
            reading = read_merged_pr(clear, "souliane/teatree")

        assert reading.unreadable == ""
        assert "No unique forge repository configured" in reading.settlement_refusal(ticket)

    def test_a_reviewer_ticket_keeps_the_merge(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        Ticket.objects.filter(pk=ticket.pk).update(role=Ticket.Role.REVIEWER)
        ticket.refresh_from_db()

        with self.assertNoLogs("teatree.core.merge.partial_merge", level=logging.WARNING):
            state = _merge(ticket, _STATUS_TABLE)

        assert state == Ticket.State.MERGED
        assert _planning_tasks(ticket) == []

    def test_a_hold_that_fails_still_leaves_the_merge_recorded(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with (
            patch("teatree.core.models.ticket.Ticket.begin_planning", side_effect=InvalidTransitionError("refused")),
            self.assertLogs("teatree.core.merge.partial_merge", level=logging.WARNING),
        ):
            state = _merge(ticket, _STATUS_TABLE)

        ticket.refresh_from_db()
        assert state == ticket.state == Ticket.State.REVIEW_REQUESTED
        assert MergeClear.objects.get(ticket=ticket).consumed_at is not None
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 1
        assert ticket.extra["partial_merge_hold"] == {
            "merged_pr": "souliane/teatree#859",
            "unmet": ["1. Route rows for the three phases", "2b. Mount of the checkouts"],
        }

    def test_a_ticket_with_no_edge_back_to_planning_does_not_claim_completion(self) -> None:
        ticket = _ticket_in(Ticket.State.PLAN_RECORDED)

        assert _merge(ticket, _STATUS_TABLE) == Ticket.State.PLAN_RECORDED
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 1

    def test_an_issue_the_forge_reports_closed_lets_the_merge_through(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        closed = {"state": "closed", "body": _ISSUE_SHAPES["bullets"]}

        assert _merge(ticket, "Part of #4242\n", issue=closed) == Ticket.State.MERGED

    def test_an_umbrella_issue_holds_on_declared_markers_only_not_on_unquoted_items(self) -> None:
        umbrella = {"state": "open", "body": "# Never close this issue\n\n" + _ISSUE_SHAPES["bullets"]}
        quiet = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        assert _merge(quiet, "Part of #4242\n", issue=umbrella) == Ticket.State.MERGED

        Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
        declared = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        assert _merge(declared, _OPEN_LINE, issue=umbrella) == Ticket.State.WORK_STARTED


def _delivering(phrase: str, items: tuple[str, ...]) -> str:
    return f"{phrase} #4242\n\nDelivered:\n" + "".join(f"- {item}\n" for item in items)


class TestNonClosingLinkHoldsUntilEveryItemIsDelivered(TestCase):
    def test_each_link_phrase_holds_on_an_unquoted_item_and_merges_once_every_item_is_quoted(self) -> None:
        issue = {"state": "open", "body": _ISSUE_SHAPES["bullets"]}
        for phrase in _LINK_PHRASES:
            with self.subTest(phrase=phrase):
                Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
                held = _ticket_in(Ticket.State.REVIEW_REQUESTED)

                assert _merge(held, _delivering(phrase, _ITEMS[:2]), issue=issue) == Ticket.State.WORK_STARTED
                (task,) = _planning_tasks(held)
                assert _ITEMS[2] in task.execution_reason
                assert _ITEMS[0] not in task.execution_reason

                Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
                complete = _ticket_in(Ticket.State.REVIEW_REQUESTED)

                assert _merge(complete, _delivering(phrase, _ITEMS), issue=issue) == Ticket.State.MERGED
                assert _planning_tasks(complete) == []

    def test_each_issue_shape_names_the_item_the_body_omits(self) -> None:
        for shape, body in _ISSUE_SHAPES.items():
            with self.subTest(shape=shape):
                Ticket.objects.filter(issue_url=_ISSUE_URL).delete()
                ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

                state = _merge(ticket, _delivering("Part of", _ITEMS[:2]), issue={"state": "open", "body": body})

                assert state == Ticket.State.WORK_STARTED
                (task,) = _planning_tasks(ticket)
                assert _ITEMS[2] in task.execution_reason

    def test_a_closing_keyword_reaches_merged_with_an_item_unquoted(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        issue = {"state": "open", "body": _ISSUE_SHAPES["bullets"]}

        assert _merge(ticket, "Closes #4242\n", issue=issue) == Ticket.State.MERGED
        assert _planning_tasks(ticket) == []

    def test_an_item_quoted_only_in_an_unmet_row_is_not_delivered(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)
        issue = {"state": "open", "body": _ISSUE_SHAPES["bullets"]}
        body = (
            "Part of #4242\n\n| Item | Status |\n| --- | --- |\n"
            f"| {_ITEMS[0]} | Met |\n| {_ITEMS[1]} | Met |\n| {_ITEMS[2]} | **Unmet** |\n"
        )

        assert _merge(ticket, body, issue=issue) == Ticket.State.WORK_STARTED
        (task,) = _planning_tasks(ticket)
        assert _ITEMS[2] in task.execution_reason


class TestAnUnreadableMergeIsNotSettled(TestCase):
    def test_an_issue_read_that_raises_consumes_the_clear_and_leaves_the_ticket_where_it_was(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with self.assertLogs("teatree.core.merge.partial_merge", level=logging.WARNING) as logs:
            state = _merge(ticket, _BOILERPLATE, issue=RuntimeError("forge down"))

        ticket.refresh_from_db()
        assert state == ticket.state == Ticket.State.REVIEW_REQUESTED
        assert MergeClear.objects.get(ticket=ticket).consumed_at is not None
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 1
        assert _planning_tasks(ticket) == []
        assert any("859" in line for line in logs.output)

    def test_a_body_the_forge_stops_returning_after_the_merge_leaves_the_ticket_where_it_was(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        with self.assertLogs("teatree.core.merge.partial_merge", level=logging.WARNING):
            state = _merge(ticket, _BodyStub(_STATUS_TABLE, unreadable_after_merge=True))

        ticket.refresh_from_db()
        assert state == ticket.state == Ticket.State.REVIEW_REQUESTED
        assert MergeAudit.objects.filter(clear__ticket=ticket).count() == 1

    def test_a_closing_keyword_merge_does_not_wait_for_the_issue_to_be_readable(self) -> None:
        ticket = _ticket_in(Ticket.State.REVIEW_REQUESTED)

        assert _merge(ticket, "Closes #4242\n", issue=RuntimeError("forge down")) == Ticket.State.MERGED


class TestFailedPartialHoldRecovery(TestCase):
    @staticmethod
    def _held_ticket() -> tuple[Ticket, str, str]:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        landed = "https://gitlab.com/example/project/-/merge_requests/18"
        other = "https://gitlab.com/example/project/-/merge_requests/19"
        PullRequest.objects.create(
            ticket=ticket, url=landed, repo="example/project", iid="18", state=PullRequest.State.MERGED
        )
        ticket.merge_extra(set_keys={"pr_url_by_branch": {"landed": landed, "active": other}})
        return ticket, landed, other

    def test_planning_failure_releases_landed_binding(self) -> None:
        ticket, landed, other = self._held_ticket()
        reading = MergedPrReading(PrLink.NON_CLOSING, ("remaining item",))
        with patch.object(Ticket, "begin_planning", side_effect=InvalidTransitionError("temporary refusal")):
            assert blocks_settlement(ticket, reading, merged_pr=landed)
        ticket.refresh_from_db()
        assert ticket.extra["pr_url_by_branch"] == {"active": other}

    def test_failed_hold_can_be_reconciled_after_dispatch_is_turned_off(self) -> None:
        ticket, landed, other = self._held_ticket()
        reading = MergedPrReading(PrLink.NON_CLOSING, ("remaining item",))
        with patch.object(Ticket, "begin_planning", side_effect=InvalidTransitionError("temporary refusal")):
            assert blocks_settlement(ticket, reading, merged_pr=landed)
        activate_factory_off()
        assert blocks_settlement(ticket, reading, merged_pr=landed)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert ticket.extra["pr_url_by_branch"] == {"active": other}
        assert not Task.objects.filter(ticket=ticket).exists()
