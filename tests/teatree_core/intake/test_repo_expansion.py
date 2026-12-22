"""The coordinator adds repositories to a ticket in flight: recorded and audited, then checked out by a worker job."""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django_tasks_db.models import DBTaskResult

from teatree.core.intake.repo_expansion import (
    ExpansionOutcome,
    ExpansionRefusedError,
    Provisioning,
    expand_in_flight,
    provision_added_repos,
)
from teatree.core.intake.ticket_repos import repos_without_live_checkout
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from teatree.core.provision.failure_question import PROVISION_RETRY_DELAYS, provision_failure_marker
from teatree.core.question_heal import withdraw_healed
from teatree.core.runners.base import RunnerResult
from teatree.task_queues import tasks_setting
from teatree.utils.url_slug import conversation_anchor
from tests._git_repo import make_git_repo

REASON = "the version pin lives in charts"
BY = "task:41"
ISSUE = "https://gitlab.com/acme/tracker/-/issues/{}"


PROJECT_PATHS = {"charts": "acme/charts"}


class _Acme:
    def repo_project_paths(self) -> dict[str, str]:
        return PROJECT_PATHS

    def get_workspace_repos(self) -> list[str]:
        return ["billingapi", "charts", "infra"]


def _queued(ticket: Ticket) -> list[list[int]]:
    rows = DBTaskResult.objects.filter(task_path=provision_added_repos.module_path)
    return sorted(row.args_kwargs["args"] for row in rows if row.args_kwargs["args"][0] == ticket.pk)


@override_settings(TASKS=tasks_setting())
class _ExpansionCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.intake.ticket_repos.get_overlay_for_ticket", return_value=_Acme()))
        self.enterContext(
            patch(
                "teatree.core.modelkit.project_repo_identity.get_resolver", return_value=lambda _ticket: PROJECT_PATHS
            )
        )
        self.checkouts = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _ticket(self, state: str = Ticket.State.TESTED, **fields: object) -> Ticket:
        values = {
            "issue_url": ISSUE.format(Ticket.objects.count() + 7),
            "repos": ["billingapi"],
            "extra": {"branch": "7-fix"},
            **fields,
        }
        return Ticket.objects.create(overlay="acme", state=state, **values)

    def _live_checkout(self, ticket: Ticket, repo: str) -> Worktree:
        path = self.checkouts / repo
        make_git_repo(path)
        return Worktree.objects.create(
            ticket=ticket, overlay="acme", repo_path=repo, branch="7-fix", extra={"worktree_path": str(path)}
        )

    def _expand(self, ticket: Ticket, repos: list[str], *, reason: str = REASON, by: str = BY) -> ExpansionOutcome:
        with self.captureOnCommitCallbacks(execute=True):
            return expand_in_flight(ticket, repos, reason=reason, by=by)


class TestTheRecord(_ExpansionCase):
    def test_a_tested_ticket_with_a_live_claim_gains_the_repository_and_its_claim_is_untouched(self) -> None:
        ticket = self._ticket(state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        task = Task.objects.create(ticket=ticket, session=session, phase="planning")
        task.claim(claimed_by="loop-slot")
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.TESTED)
        ticket.refresh_from_db()
        task.refresh_from_db()
        before = (task.status, task.claimed_by, task.lease_expires_at, task.heartbeat_at)

        outcome = self._expand(ticket, ["charts"])

        ticket.refresh_from_db()
        task.refresh_from_db()
        (entry,) = ticket.extra["repo_expansions"]
        assert ticket.repos == ["billingapi", "charts"]
        assert (entry["repos"], entry["reason"], entry["by"]) == (["charts"], REASON, BY)
        assert entry["at"]
        assert (outcome.added, outcome.repos) == (("charts",), ("billingapi", "charts"))
        assert (task.status, task.claimed_by, task.lease_expires_at, task.heartbeat_at) == before
        assert "external_delivery" not in ticket.extra

    def test_a_ticket_with_no_repository_yet_still_gets_an_audited_entry(self) -> None:
        ticket = self._ticket(repos=[])

        self._expand(ticket, ["billingapi"])

        ticket.refresh_from_db()
        assert ticket.repos == ["billingapi"]
        assert ticket.extra["repo_expansions"][0]["by"] == BY

    def test_a_repeat_call_adds_no_name_and_no_second_entry(self) -> None:
        ticket = self._ticket()
        self._expand(ticket, ["charts"])

        again = self._expand(ticket, ["charts"])

        ticket.refresh_from_db()
        assert again.added == ()
        assert ticket.repos == ["billingapi", "charts"]
        assert len(ticket.extra["repo_expansions"]) == 1

    def test_a_project_path_and_its_alias_are_one_name(self) -> None:
        ticket = self._ticket()

        self._expand(ticket, ["acme/charts", "charts"])

        ticket.refresh_from_db()
        assert ticket.repos == ["billingapi", "acme/charts"]
        assert len(ticket.extra["repo_expansions"]) == 1


class TestTheRefusals(_ExpansionCase):
    def _refused(self, ticket: Ticket, repos: list[str], **call: str) -> str:
        with pytest.raises(ExpansionRefusedError) as raised:
            self._expand(ticket, repos, **call)
        ticket.refresh_from_db()
        assert ticket.repos == ["billingapi"]
        assert "repo_expansions" not in ticket.extra
        assert not DBTaskResult.objects.exists()
        return str(raised.value)

    def test_an_undeclared_name_refuses_the_whole_call_and_is_named(self) -> None:
        refusal = self._refused(self._ticket(), ["charts", "no-such-repo"])

        assert "no-such-repo" in refusal
        assert "charts" not in refusal

    def test_a_blank_reason_a_blank_caller_and_an_empty_list_are_refused(self) -> None:
        ticket = self._ticket()

        for repos, call in (
            (["charts"], {"reason": "  "}),
            (["charts"], {"by": ""}),
            ([], {}),
            (["  "], {}),
        ):
            with self.subTest(repos=repos, call=call):
                self._refused(ticket, repos, **call)

    def test_a_ticket_that_has_merged_or_been_dropped_is_closed_to_expansion(self) -> None:
        for state in Ticket.finished_states():
            with self.subTest(state=state):
                ticket = self._ticket(state=state)

                assert state in self._refused(ticket, ["charts"])

    def test_a_reviewer_ticket_and_a_conversation_are_refused(self) -> None:
        reviewer = self._ticket(role=Ticket.Role.REVIEWER)
        conversation = self._ticket(issue_url=conversation_anchor(kind="slack", key="C1/1.2"))

        for ticket in (reviewer, conversation):
            with self.subTest(ticket=ticket.pk):
                self._refused(ticket, ["charts"])

    def test_every_state_before_merge_is_accepted(self) -> None:
        for state in (
            Ticket.State.NOT_STARTED,
            Ticket.State.WORK_STARTED,
            Ticket.State.TESTED,
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
        ):
            with self.subTest(state=state):
                ticket = self._ticket(state=state)

                assert self._expand(ticket, ["charts"]).added == ("charts",)


class TestTheCheckoutJob(_ExpansionCase):
    def test_a_started_ticket_queues_exactly_one_job_and_a_repeat_queues_no_second(self) -> None:
        ticket = self._ticket()
        self._live_checkout(ticket, "billingapi")

        outcome = self._expand(ticket, ["charts"])
        self._expand(ticket, ["charts"])

        assert outcome.provisioning is Provisioning.QUEUED
        assert _queued(ticket) == [[ticket.pk]]

    def test_a_ticket_that_has_not_provisioned_yet_leaves_the_checkout_to_intake(self) -> None:
        ticket = self._ticket(state=Ticket.State.SCOPED)

        outcome = self._expand(ticket, ["charts"])

        assert outcome.provisioning is Provisioning.LEFT_TO_INTAKE
        assert _queued(ticket) == []

    def test_a_call_that_leaves_every_named_repository_checked_out_queues_nothing(self) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        for repo in ("billingapi", "charts"):
            self._live_checkout(ticket, repo)

        outcome = self._expand(ticket, ["charts"])

        assert outcome.provisioning is Provisioning.NOT_NEEDED
        assert _queued(ticket) == []

    def test_an_adopted_checkout_named_by_its_leaf_is_the_live_checkout_of_the_project_the_ticket_names(self) -> None:
        ticket = self._ticket(repos=["acme/infra"])
        self._live_checkout(ticket, "infra")

        assert repos_without_live_checkout(ticket) == []

    def test_a_named_repository_whose_recorded_checkout_is_gone_is_queued_again(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(
            ticket=ticket,
            overlay="acme",
            repo_path="billingapi",
            branch="7-fix",
            extra={"worktree_path": str(self.checkouts / "gone")},
        )

        outcome = self._expand(ticket, ["billingapi"])

        assert (outcome.added, outcome.provisioning) == ((), Provisioning.QUEUED)
        assert _queued(ticket) == [[ticket.pk]]

    def test_the_job_checks_the_ticket_out_on_its_branch_and_derives_one_when_it_has_none(self) -> None:
        ticket = self._ticket(extra={}, repos=["billingapi", "charts"])
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned")

            provision_added_repos.call(ticket.pk)

        ticket.refresh_from_db()
        assert provisioner.return_value.run.call_count == 1
        assert ticket.extra["branch"] == f"{ticket.ticket_number}-ticket"

    def test_the_job_skips_a_ticket_that_has_merged_and_one_with_nothing_left_to_check_out(self) -> None:
        merged = self._ticket(state=Ticket.State.MERGED, repos=["billingapi", "charts"])
        complete = self._ticket(repos=["billingapi"])
        self._live_checkout(complete, "billingapi")
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provision_added_repos.call(merged.pk)
            provision_added_repos.call(complete.pk)

        provisioner.assert_not_called()

    def test_a_repository_added_while_the_job_runs_is_checked_out_by_a_follow_up_job(self) -> None:
        ticket = self._ticket()
        self._live_checkout(ticket, "billingapi")
        self._expand(ticket, ["charts"])
        DBTaskResult.objects.update(status=TaskResultStatus.RUNNING)
        added_mid_run: list[Provisioning] = []

        def check_out_helm_charts_while_a_second_call_arrives() -> RunnerResult:
            self._live_checkout(ticket, "charts")
            added_mid_run.append(self._expand(ticket, ["infra"]).provisioning)
            return RunnerResult(ok=True, detail="provisioned")

        def check_out_infra() -> RunnerResult:
            self._live_checkout(ticket, "infra")
            return RunnerResult(ok=True, detail="provisioned")

        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.side_effect = check_out_helm_charts_while_a_second_call_arrives
            provision_added_repos.call(ticket.pk)

            assert added_mid_run == [Provisioning.QUEUED]
            assert repos_without_live_checkout(ticket) == ["infra"]
            assert DBTaskResult.objects.filter(status=TaskResultStatus.READY).count() == 1

            provisioner.return_value.run.side_effect = check_out_infra
            DBTaskResult.objects.filter(status=TaskResultStatus.READY).update(status=TaskResultStatus.RUNNING)
            provision_added_repos.call(ticket.pk)

        assert repos_without_live_checkout(ticket) == []
        assert DBTaskResult.objects.filter(status=TaskResultStatus.READY).count() == 0

    def test_a_job_whose_repositories_all_stay_unchanged_queues_no_follow_up(self) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned")

            provision_added_repos.call(ticket.pk)

        assert _queued(ticket) == []

    def test_a_failed_checkout_raises_one_question_that_names_the_verb_and_not_workspace_ticket(self) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = RunnerResult(ok=False, detail="no clone of charts")

            provision_added_repos.call(ticket.pk)
            provision_added_repos.call(ticket.pk)

        question = DeferredQuestion.objects.get()
        assert provision_failure_marker(ticket.pk) in question.dedupe_marker
        assert "no clone of charts" in question.question
        assert "ticket_add_repos" in question.question
        assert "workspace ticket" not in question.question

    def test_the_failure_question_of_a_ticket_past_planning_survives_the_heal_sweep_until_every_repository_is_out(
        self,
    ) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        self._live_checkout(ticket, "billingapi")
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = RunnerResult(ok=False, detail="no clone of charts")

            provision_added_repos.call(ticket.pk)

        question = DeferredQuestion.objects.get()
        assert withdraw_healed([question]) == [question]
        question.refresh_from_db()
        assert question.is_pending

        self._live_checkout(ticket, "charts")

        assert withdraw_healed([question]) == []

    def test_a_checkout_that_raises_is_a_failed_checkout(self) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.side_effect = RuntimeError("the clone root is unreadable")

            provision_added_repos.call(ticket.pk)

        assert "the clone root is unreadable" in DeferredQuestion.objects.get().question

    def test_a_retryable_failure_queues_the_next_attempt_and_asks_only_when_the_budget_is_spent(self) -> None:
        ticket = self._ticket(repos=["billingapi", "charts"])
        retryable = RunnerResult(ok=False, detail="remote unreadable", retryable=True)
        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = retryable

            provision_added_repos.call(ticket.pk)
            assert _queued(ticket) == [[ticket.pk, 1]]
            assert not DeferredQuestion.objects.exists()

            provision_added_repos.call(ticket.pk, len(PROVISION_RETRY_DELAYS))

        assert _queued(ticket) == [[ticket.pk, 1]]
        assert DeferredQuestion.objects.count() == 1
