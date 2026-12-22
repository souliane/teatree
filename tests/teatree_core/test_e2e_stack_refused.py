"""An e2e attempt whose stack did not come up says where its cause is recorded, posts nothing, waives nothing."""

import io
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.agent_sandbox import e2e_login_refusal
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, Ticket
from teatree.core.models.e2e_blocked_outside import blocked_entry_at, blocked_outside_at
from tests._published_e2e_requests import serving_e2e_requests
from tests.teatree_core.test_e2e_login_refused import COMMAND, ENVELOPE, MR, SPEC, Scene

CAUSE = "stack_up: ImportError: failed to find libmagic"


def record_block(scene: Scene, cause: str, detail: str = CAUSE) -> tuple[object, object, str]:
    out = io.StringIO()
    with (
        serving_e2e_requests() as requests,
        patch(f"{COMMAND}.publish_text") as published,
        patch(f"{COMMAND}.build_publish_host") as host,
    ):
        requests.publish_checkout(MR, str(scene.forge.root))
        call_command(
            "ticket",
            "e2e-blocked",
            str(scene.ticket.pk),
            *("--head-sha", scene.forge.head, "--cause", cause, "--spec", SPEC, "--detail", detail),
            stderr=out,
        )
    return published, host, out.getvalue()


def record_stack_refused(scene: Scene, cause: str = CAUSE) -> tuple[object, object]:
    published, host, _ = record_block(scene, "stack", cause)
    return published, host


@pytest.mark.django_db
class TestAStackThatDidNotComeUp:
    def test_the_attempt_says_where_the_cause_is_recorded_and_nothing_is_posted(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        published, host = record_stack_refused(scene)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        scene.task.refresh_from_db()
        assert attempt.error == (
            "result_error: the e2e stack did not come up, so no spec ran; "
            f"its cause is recorded on the ticket at {scene.forge.head[:8]}"
        )
        assert blocked_entry_at(Ticket.objects.get(pk=scene.ticket.pk), scene.forge.head)["detail"] == CAUSE
        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert scene.task.status == Task.Status.FAILED
        assert not published.called
        assert not host.called

    @pytest.mark.parametrize(
        "cause",
        ["the resumed conversation ended without taking a turn; context_exhausted", "test login refused: HTTP 401"],
    )
    def test_the_cause_text_never_changes_how_the_attempt_is_read(self, tmp_path: Path, cause: str) -> None:
        scene = Scene(tmp_path)
        record_stack_refused(scene, cause=cause)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert cause not in attempt.error
        assert re.search(e2e_login_refusal.REFUSAL_WORDS, attempt.error, re.IGNORECASE) is None

    def test_the_refusal_waives_nothing(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        record_stack_refused(scene)
        scene.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        ticket = Ticket.objects.get(pk=scene.ticket.pk)
        assert blocked_outside_at(ticket, scene.forge.head) is None
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(ticket)

    def test_a_refusal_recorded_before_this_attempt_started_is_not_this_attempts(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        record_stack_refused(scene)
        Task.objects.filter(pk=scene.task.pk).update(claimed_at=timezone.now() + timedelta(minutes=1))
        scene.task.refresh_from_db()

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        assert attempt.error.startswith("result_error: the e2e run executed no spec")

    def test_a_head_already_stated_blocked_from_outside_answers_with_that_record(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        record_block(scene, "egress", "the test site does not answer")

        _, _, said = record_block(scene, "stack")

        entry = blocked_entry_at(Ticket.objects.get(pk=scene.ticket.pk), scene.forge.head)
        assert (entry["cause"], bool(entry.get("noted"))) == ("egress", True)
        assert "blocked from outside (egress)" in said
