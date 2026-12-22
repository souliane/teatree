"""The stored pre-start verdict: every task creation reads it, and only a definite not-wanted verdict refuses."""

import json
from typing import get_type_hints
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.task_relevance import relevant_q
from teatree.core.modelkit.due_date import DUE_DATE
from teatree.core.models import PullRequest, Task, TaskMintRefusedError, Ticket
from teatree.core.models.operator_identity import verified_identity
from teatree.core.models.ticket_wanted_record import (
    WantedVerdict,
    record_verdict,
    stored_verdict,
    superseding_verdict_q,
    wanted_refusal,
)
from teatree.core.models.types import WantedVerdictRecord
from teatree.core.tasks import execute_provision
from tests._expedite_kit import use_due_label_forge
from tests._issue_forge import IssueForge, answering, merge_request, record_closing_verdict
from tests._owner_aliases import register_owner_aliases
from tests._registered_person import registered
from tests.teatree_core.test_tasks import IMMEDIATE_BACKEND


def _started(number: int, **fields: object) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/acme/app/-/issues/{number}",
        repos=["repo-a"],
        extra={"branch": f"ac-repo-a-{number}-x"},
        **fields,
    )
    ticket.state = Ticket.State.WORK_STARTED
    ticket.save(update_fields=["state"])
    return ticket


class TestTaskCreationReadsTheVerdict(TestCase):
    def test_a_duplicate_ticket_gets_no_planning_task(self) -> None:
        ticket = _started(1)
        record_verdict(ticket, WantedVerdict(verdict="DUPLICATE_OF", target="7", reason="closed as duplicate", key="k"))

        with pytest.raises(TaskMintRefusedError, match="DUPLICATE_OF 7"):
            create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it")

        assert not Task.objects.filter(ticket=ticket).exists()

    def test_work_and_no_verdict_proceed(self) -> None:
        judged = _started(2)
        record_verdict(judged, WantedVerdict(verdict="WORK", reason="needed", key="k"))

        assert create_phase_task(judged, phase="planning", agent_id="t", reason="plan it").pk
        assert create_phase_task(_started(3), phase="planning", agent_id="t", reason="plan it").pk

    def test_a_persisted_done_based_only_on_an_attached_merge_allows_planning(self) -> None:
        ticket = _started(14)
        url = "https://gitlab.com/acme/app/-/merge_requests/8"
        PullRequest.objects.create(ticket=ticket, repo="acme/app", iid="8", url=url, state="merged")
        ticket.merge_extra(
            set_keys={"wanted_verdict": {"verdict": "ALREADY_DONE", "confirmed": True, "evidence": [url]}}
        )
        ticket.refresh_from_db()

        assert create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it").pk

    def test_an_existing_planning_task_keeps_its_place_until_the_done_verdict_has_current_proof(self) -> None:
        ticket = _started(15)
        task = create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it")
        for proof in ({}, {"proof_version": 0}):
            with self.subTest(proof=proof):
                ticket.merge_extra(set_keys={"wanted_verdict": {"verdict": "ALREADY_DONE", "confirmed": True, **proof}})
                assert Task.objects.filter(relevant_q(), pk=task.pk).exists()

        record_closing_verdict(ticket, WantedVerdict(verdict="ALREADY_DONE", reason="merged with a closing reference"))
        assert not Task.objects.filter(relevant_q(), pk=task.pk).exists()

    def test_a_reviewer_ticket_is_not_judged(self) -> None:
        ticket = _started(4, role=Ticket.Role.REVIEWER)
        record_closing_verdict(ticket, WantedVerdict(verdict="ALREADY_DONE", reason="merged", key="k"))

        assert wanted_refusal(ticket) is None


class TestProvisionDecidesBeforePlanning(TestCase):
    def _provision(self, ticket: Ticket, answer: dict[str, object] | None) -> dict[str, object]:
        from teatree.core.runners.base import RunnerResult

        with (
            patch("teatree.core.runners.WorktreeProvisioner") as provisioner,
            patch("teatree.core.intake.landscape_persist.run_landscape", return_value={}),
            patch("teatree.agents.one_shot.run_one_shot_strict", return_value=json.dumps(answer) if answer else None),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned 1 worktree(s)")
            return execute_provision.enqueue(ticket.pk).return_value

    @override_settings(**IMMEDIATE_BACKEND)
    @pytest.mark.real_ticket_assessment
    def test_an_already_done_ticket_gets_no_planning_task(self) -> None:
        ticket = _started(5)
        PullRequest.objects.create(
            ticket=ticket,
            url="https://gitlab.com/acme/app/-/merge_requests/9",
            repo="app",
            iid="9",
            state=PullRequest.State.MERGED,
        )

        url = ticket.pull_requests.get().url
        with answering(
            IssueForge(related=[merge_request(url, state="merged", author="a", repo="acme/app", closes=True)])
        ):
            result = self._provision(ticket, {"verdict": "ALREADY_DONE", "evidence": []})

        ticket.refresh_from_db()
        assert not ticket.tasks.filter(phase="planning").exists()
        assert "ALREADY_DONE" in str(result["detail"])
        assert (verdict := stored_verdict(ticket)) is not None
        assert verdict.verdict == "ALREADY_DONE"
        assert verdict.evidence == (url,)
        assert url in ticket.context

    @override_settings(**IMMEDIATE_BACKEND)
    def test_of_two_tickets_on_the_same_files_the_second_waits(self) -> None:
        first = _started(6)
        second = _started(7)

        self._provision(second, {"verdict": "WAIT_FOR", "target": str(first.pk), "reason": "both rewrite repo-a/a.py"})

        assert not second.tasks.filter(phase="planning").exists()

    @override_settings(**IMMEDIATE_BACKEND)
    def test_an_undecided_ticket_proceeds_and_is_stored_as_a_failed_check(self) -> None:
        ticket = _started(8)

        self._provision(ticket, None)

        ticket.refresh_from_db()
        assert ticket.tasks.filter(phase="planning").exists()
        assert stored_verdict(ticket).failed


class TestAParkedTicketIsNeverSilent(TestCase):
    _provision = TestProvisionDecidesBeforePlanning._provision

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_parked_ticket_carries_the_verdict_evidence_and_overrule_in_its_context(self) -> None:
        other = _started(3)
        ticket = _started(9)

        self._provision(
            ticket, {"verdict": "WAIT_FOR", "target": str(other.pk), "reason": "same files", "evidence": ["!12"]}
        )

        ticket.refresh_from_db()
        assert f"WAIT_FOR {other.pk}" in ticket.context
        assert "!12" in ticket.context
        assert "same files" in ticket.context
        assert "ticket expedite" in ticket.context

    @override_settings(**IMMEDIATE_BACKEND)
    @pytest.mark.real_ticket_assessment
    def test_a_confirmed_done_or_wait_raises_one_admin_card_each(self) -> None:
        from teatree.core.models import EscalationRequest

        done = _started(10)
        waiting = _started(11)
        PullRequest.objects.create(
            ticket=done,
            url="https://gitlab.com/acme/app/-/merge_requests/9",
            repo="app",
            iid="9",
            state=PullRequest.State.MERGED,
        )

        url = done.pull_requests.get().url
        with answering(
            IssueForge(related=[merge_request(url, state="merged", author="a", repo="acme/app", closes=True)])
        ):
            self._provision(done, {"verdict": "ALREADY_DONE"})
            self._provision(done, {"verdict": "ALREADY_DONE"})
        with answering(IssueForge()):
            self._provision(waiting, {"verdict": "WAIT_FOR", "target": str(done.pk), "reason": "same files"})

        assert EscalationRequest.objects.filter(ticket=done, situation_kind="ticket-not-wanted").count() == 1
        assert EscalationRequest.objects.filter(ticket=waiting, situation_kind="ticket-not-wanted").count() == 1

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_done_verdict_no_merged_merge_request_confirms_parks_nothing(self) -> None:
        ticket = _started(13)

        self._provision(ticket, {"verdict": "ALREADY_DONE", "reason": "a comment says so"})

        ticket.refresh_from_db()
        assert ticket.tasks.filter(phase="planning").exists()
        assert not stored_verdict(ticket).confirmed

    def test_expedite_overrules_the_verdict(self) -> None:
        use_due_label_forge(self)
        ticket = _started(12)
        record_verdict(ticket, WantedVerdict(verdict="SUPERSEDED", reason="replaced by #5", key="k"))

        registered("gitlab:owner")
        with patch("teatree.core.management.commands._ticket_show.acting_operator", return_value="gitlab:owner"):
            call_command("ticket", "expedite", str(ticket.pk))
        ticket.refresh_from_db()

        assert wanted_refusal(ticket) is None
        assert create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it").pk


def _swept_as_superseded(ticket: Ticket) -> bool:
    return Ticket.objects.filter(superseding_verdict_q(), pk=ticket.pk).exists()


class TestOnlyAnAdminsExpediteOverrulesTheVerdict(TestCase):
    def test_a_past_due_date_on_the_forge_keeps_the_ticket_held_until_an_admin_expedites_it(self) -> None:
        use_due_label_forge(self)
        register_owner_aliases("alice")
        ticket = _started(15)
        ticket.merge_extra(set_keys={DUE_DATE: "2020-01-02"})
        record_verdict(ticket, WantedVerdict(verdict="SUPERSEDED", reason="replaced by #5", key="k"))

        assert wanted_refusal(ticket) is not None
        assert _swept_as_superseded(ticket)

        call_command("ticket", "expedite", str(ticket.pk))
        ticket.refresh_from_db()

        assert wanted_refusal(ticket) is not None
        assert _swept_as_superseded(ticket)

        with verified_identity("gitlab:alice"):
            registered("gitlab:owner")
        with patch("teatree.core.management.commands._ticket_show.acting_operator", return_value="gitlab:owner"):
            call_command("ticket", "expedite", str(ticket.pk))
        ticket.refresh_from_db()

        assert wanted_refusal(ticket) is None
        assert not _swept_as_superseded(ticket)


def test_stored_proof_version_is_an_optional_integer() -> None:
    assert get_type_hints(WantedVerdictRecord)["proof_version"] is int
    assert "proof_version" in WantedVerdictRecord.__optional_keys__
