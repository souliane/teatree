"""The ship checks answer once per commit, and every route that opens a ticket's pull request goes by that answer."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree import visual_qa
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.gates.e2e_waiver import record_e2e_waiver
from teatree.core.intake.repo_scope import RepoIdentity
from teatree.core.management.commands._ensure_pr import create_or_defer_pr
from teatree.core.management.commands._ensure_pr_remote import RemotePrText, ensure_remote_pr
from teatree.core.management.commands._ship.checks import change_refusal
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.models.e2e_bypass import E2EBypassApproval
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.core.models.task_phase_disposition import advance_shipped_ticket
from teatree.core.models.ticket_status import record_ship_checks, ship_checks_answer, standing_ship_refusal
from teatree.core.push.new_merge_request import new_merge_request
from teatree.core.push.opening_wait import opening_wait
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.worktree.branch_owner import BranchOwnership
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._git_repo import run_git
from tests.teatree_core._refused_ship_kit import BRANCH, PAGE, PR_URL, RefusedShip

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

REPOSITORY = RepoIdentity("github.com", "acme/shop")
SUITE = {"runner": "project", "e2e_dir": "e2e"}
SPEC = "e2e/test_hours.py"
NOTE = "https://github.com/acme/shop/issues/61#issuecomment-9"
_VISUAL_QA = "teatree.core.management.commands._ship.visual_qa_gate"
_ENSURE_PR = "teatree.core.management.commands._ensure_pr"


class TestEveryOpenerGoesByTheAnswer(RefusedShip):
    def _wait(self) -> str:
        return opening_wait(BranchOwnership.resolve(BRANCH, repository=REPOSITORY))

    def test_a_commit_no_ship_checked_opens_nowhere(self) -> None:
        assert self.head[:12] in self._wait()

    def test_a_refused_commit_opens_nowhere_and_says_what_refused_it(self) -> None:
        record_ship_checks(self.ticket, self.head, refused_by="pr_budget", refusal="two requests are open already")

        assert "two requests are open already" in self._wait()

    def test_a_passed_commit_opens_and_a_later_one_waits_again(self) -> None:
        record_ship_checks(self.ticket, self.head)
        assert self._wait() == ""

        run_git(self.checkout, "commit", "-q", "--allow-empty", "-m", "feat: one more")

        assert "ship checks" in self._wait()

    def test_the_checkouts_own_auto_ticket_never_ships_so_nothing_is_waited_for(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url=f"auto:{BRANCH}")

        assert self._wait() == ""

    def test_the_hooks_route_owes_the_request_instead_of_opening_it(self) -> None:
        with (
            patch(
                "teatree.core.management.commands._ensure_pr.code_host_for_repo_from_overlay", return_value=self.host
            ),
            patch(f"{_ENSURE_PR}.evaluate_ship_diff_gates", return_value=None),
            patch(f"{_ENSURE_PR}.unapprovable_author_refusal", return_value=""),
        ):
            result = create_or_defer_pr(str(self.checkout), BRANCH)

        assert str(result.get("deferred") or result.get("skipped") or result).count(HELD_MERGE_REQUEST) >= 1
        self.assert_nothing_opened()

    def test_the_route_of_a_pushed_branch_waits(self) -> None:
        remote = "teatree.core.management.commands._ensure_pr_remote"
        self.host.list_unshipped_branches.return_value = [BRANCH]
        with (
            patch(f"{remote}._project_remote", return_value="https://github.com/acme/shop.git"),
            patch(f"{remote}._authoring_host", return_value=self.host),
            patch(f"{remote}.read_open_pr_url", return_value=""),
            patch(f"{remote}._validated_description", return_value=("## What\nIt.", "")),
        ):
            result = ensure_remote_pr("acme/shop", BRANCH, RemotePrText("feat: hours"), overlay=self.overlay)

        assert str(result.get("skipped")).startswith(HELD_MERGE_REQUEST)
        self.host.create_pr.assert_not_called()

    def test_a_fast_push_and_an_opening_push_withhold_the_request(self) -> None:
        with (
            patch("teatree.core.push.new_merge_request.probe_open_pr") as probe,
            patch("teatree.core.push.new_merge_request.pr_from_branch_would_be_empty", return_value=False),
            patch("teatree.core.push.new_merge_request.ci_definition_pending", return_value=""),
            patch("teatree.core.push.new_merge_request.evaluate_guard_rail_ratchet", return_value=None),
        ):
            probe.return_value.is_found = probe.return_value.is_unknown = False
            opening = new_merge_request(str(self.checkout), BRANCH)

        assert opening.withheld is not None
        assert "ship checks" in opening.withheld[1]


class TestTheTicketFollowsTheAnswer(RefusedShip):
    def _completed_shipping(self) -> Task:
        task = self.shipping_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        task.refresh_from_db()
        return task

    def test_a_refusal_holds_the_ticket_only_at_the_commit_it_names(self) -> None:
        record_ship_checks(self.ticket, "0" * 40, refused_by="pr_budget", refusal="too many")

        assert advance_shipped_ticket(self._completed_shipping(), self.ticket) is True

    def test_a_ticket_with_a_card_open_gets_no_second_question(self) -> None:
        record_ship_checks(self.ticket, self.head, refused_by="visual_qa", refusal="not looked at")
        DeferredQuestion.objects.create(
            question="Waive it?", audience=DeferredQuestion.Audience.ADMIN_QUESTION, task_session=self.session
        )

        assert advance_shipped_ticket(self._completed_shipping(), self.ticket) is False
        assert not DeferredQuestion.internal_pending().exists()

    def test_the_admins_waiver_for_the_commit_ships_it_and_the_request_opens(self) -> None:
        self.pr_create()
        assert self.state() == Ticket.State.SELF_REVIEWED
        assert standing_ship_refusal(self.ticket, self.head)
        assert record_e2e_waiver(self.ticket, self.head, approver="octocat", reason="Skip the browser check once.")

        assert advance_shipped_ticket(self._completed_shipping(), self.ticket) is True
        self.ticket.refresh_from_db()

        assert change_refusal(self.ticket, self.worktree, title="") == ""
        assert "an admin waived" in self.ticket.extra["visual_qa"]["bypass"]["reason"]

    def test_a_waiver_lifts_no_other_refusal(self) -> None:
        record_ship_checks(self.ticket, self.head, refused_by="debt_delta", refusal="a new noqa")
        E2EBypassApproval.record(ticket=self.ticket, head_sha=self.head, approver_id="octocat")

        assert standing_ship_refusal(self.ticket, self.head) == "a new noqa"


class TestTheAnswerIsKept(RefusedShip):
    def test_checks_a_person_skipped_are_not_asked_by_the_ship_job(self) -> None:
        with patch(f"{_VISUAL_QA}.visual_qa.evaluate") as browser:
            result = self.pr_create(skip_validation=True)

        browser.assert_not_called()
        assert result["ok"] is True, result
        self.ticket.refresh_from_db()
        assert (ship_checks_answer(self.ticket, self.head) or {})["waived"] == "--skip-validation"

    def test_a_skip_for_one_pr_create_is_none_for_the_next(self) -> None:
        self.pr_create(skip_validation=True, dry_run=True)

        assert "DID NOT RUN" in str(self.pr_create()["error"])

    def test_a_page_looked_at_once_is_not_looked_at_again_for_the_same_commit(self) -> None:
        looked = visual_qa.VisualQAReport(targets=["/"], pages=[visual_qa.PageResult(url="http://x/")])
        with patch(f"{_VISUAL_QA}.visual_qa.evaluate", return_value=looked) as browser:
            result = self.pr_create()

        assert result["ok"] is True, result
        browser.assert_called_once()
        self.host.create_pr.assert_called_once()
        self.ticket.refresh_from_db()
        assert self.ticket.extra["pr_urls"] == [PR_URL]


class TestTheBrowserSuiteAnswersWhereNoPageCanBeServed(RefusedShip):
    def setUp(self) -> None:
        super().setUp()
        self.overlay.suite = SUITE

    def _green_run_posted(self) -> None:
        E2eMandatoryRun.objects.create(
            ticket=self.ticket,
            head_sha=self.head,
            spec=SPEC,
            result="green",
            target="local",
            posted_url=NOTE,
            repository="github.com/acme/shop",
        )

    def test_the_request_opens_and_its_review_and_merge_wait_for_the_green_run(self) -> None:
        result = self.pr_create()

        assert result["ok"] is True, result
        self.ticket.refresh_from_db()
        assert self.ticket.extra["visual_qa"]["browser_suite"] == "owed"
        assert self.ticket.extra[E2E_EVIDENCE_PENDING_KEY] is True
        assert self.ticket.state == Ticket.State.PR_OPENED
        (spec,) = self.host.create_pr.call_args.args
        assert "No browser has looked at these pages yet" in spec.description

    def test_a_posted_green_run_at_the_commit_is_the_evidence(self) -> None:
        self._green_run_posted()
        with patch("teatree.core.models.e2e_gate_inputs.GateInputs.lacks_a_spec", new=False):
            assert change_refusal(self.ticket, self.worktree, title="") == ""

        self.ticket.refresh_from_db()
        assert self.ticket.extra["visual_qa"]["browser_suite"] == "posted"

    def test_an_instance_that_merges_without_the_run_is_refused(self) -> None:
        with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "merge_without_e2e"}):
            assert "DID NOT RUN" in change_refusal(self.ticket, self.worktree, title="")

    def test_without_a_suite_the_refusal_says_what_to_set_up(self) -> None:
        self.overlay.suite = {}

        refusal = change_refusal(self.ticket, self.worktree, title="")

        assert "e2e_repos" in refusal
        assert "docs/install.md, step 7" in refusal
        assert f"ticket e2e-bypass {self.ticket.pk} --head-sha {self.head}" in refusal
        install = (Path(__file__).resolve().parents[2] / "docs" / "install.md").read_text(encoding="utf-8")
        step = install.split("## 7. ", 1)[1].split("## 8. ", 1)[0]
        assert "e2e_repos" in step
        assert "pull request" in step

    def test_a_page_with_findings_is_refused_whatever_the_suite_says(self) -> None:
        broken = visual_qa.PageResult(url="http://x/", errors=[visual_qa.PageError("http://x/", "page", "boom")])
        found = visual_qa.VisualQAReport(targets=["/"], pages=[broken])
        with patch(f"{_VISUAL_QA}.visual_qa.evaluate", return_value=found):
            assert "1 blocking finding" in change_refusal(self.ticket, self.worktree, title="")

    def test_a_server_that_fails_to_start_is_no_missing_server(self) -> None:
        failed = visual_qa.VisualQAReport(targets=["/"], not_run_reason="the headless browser failed to launch")
        with patch(f"{_VISUAL_QA}.visual_qa.evaluate", return_value=failed):
            assert "DID NOT RUN" in change_refusal(self.ticket, self.worktree, title="")

    def test_a_change_that_shows_nothing_asks_no_browser(self) -> None:
        with patch("teatree.visual_qa.changed_files", return_value=["src/shop/tax.py"]):
            assert change_refusal(self.ticket, self.worktree, title="") == ""

        assert PAGE not in str(self.ticket.extra["visual_qa"])
