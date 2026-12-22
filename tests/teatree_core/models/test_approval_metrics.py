"""Per-action-class trust metrics off the SendAudit + DeferredQuestion ledgers.

The metrics feed the dial's auto-re-tighten: a graduated class re-tightens once its
trailing-window decline rate / defect escapes / rework breach. These tests pin the
attribution (which ledger row belongs to which class), the window, and the breach
predicate.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from teatree.core.models import DeferredQuestion, SendAudit
from teatree.core.models.approval_dial import auto_answer_by_policy
from teatree.core.models.approval_metrics import DECLINE_RATE_THRESHOLD, WINDOW_DAYS, compute_metrics, metrics_breached
from teatree.core.models.approval_policy import DIRECTIVE_ADMIT, ON_BEHALF_POST, PUBLIC_ISSUE_CREATE
from tests._owner_channel import answer_on_slack

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _answered(options_hash: str, answer: str) -> None:
    answer_on_slack(DeferredQuestion.record("q?", options_hash=options_hash), answer)


class TestQuestionMetrics:
    def test_ratify_declines_drive_the_decline_rate(self) -> None:
        _answered("directive_ratify:1", "yes")  # approval
        _answered("directive_ratify:2", "no")  # decline
        metrics = compute_metrics(DIRECTIVE_ADMIT)
        assert metrics.interventions == 2
        assert metrics.resolved == 2
        assert metrics.declines == 1
        assert metrics.decline_rate == pytest.approx(0.5)

    def test_directive_ratify_prefix_maps_to_directive_admit(self) -> None:
        _answered("directive_ratify:5:0", "no, scope it down")
        metrics = compute_metrics(DIRECTIVE_ADMIT)
        assert metrics.interventions == 1
        assert metrics.declines == 1

    def test_a_prose_ratify_approval_is_not_a_decline(self) -> None:
        # The dial re-tightens on distrust of the auto-graduation, and the owner
        # approving in prose is not distrust.
        _answered("directive_ratify:7:0", "RATIFIED, NO SETTING — go ahead.")
        metrics = compute_metrics(DIRECTIVE_ADMIT)
        assert metrics.resolved == 1
        assert metrics.declines == 0

    def test_a_decline_counts_from_any_answer_but_an_agent_surface(self) -> None:
        for resolved_via in (
            DeferredQuestion.ResolvedVia.AGENT,
            DeferredQuestion.ResolvedVia.LOCAL,
            DeferredQuestion.ResolvedVia.UNRESOLVED,
            DeferredQuestion.ResolvedVia.SLACK,
        ):
            DeferredQuestion.record("q?", options_hash="directive_ratify:9:0").apply_answer(
                "no", resolved_via=resolved_via
            )
        metrics = compute_metrics(DIRECTIVE_ADMIT)
        assert metrics.interventions == 4
        assert (metrics.resolved, metrics.declines) == (3, 3)

    def test_an_approval_counts_only_on_an_owner_channel(self) -> None:
        for resolved_via in (
            DeferredQuestion.ResolvedVia.AGENT,
            DeferredQuestion.ResolvedVia.LOCAL,
            DeferredQuestion.ResolvedVia.UNRESOLVED,
        ):
            DeferredQuestion.record("q?", options_hash="directive_ratify:10:0").apply_answer(
                "approve", resolved_via=resolved_via
            )
        auto_answer_by_policy(DeferredQuestion.record("q?", options_hash="directive_ratify:11:0"), "approve")
        _answered("directive_ratify:12:0", "approve")
        metrics = compute_metrics(DIRECTIVE_ADMIT)
        assert metrics.interventions == 5
        assert (metrics.resolved, metrics.declines) == (2, 0)

    def test_a_question_of_another_class_is_not_counted(self) -> None:
        _answered("unmapped_class:5:0", "no")
        assert compute_metrics(DIRECTIVE_ADMIT).interventions == 0

    def test_rows_outside_the_window_are_excluded(self) -> None:
        question = DeferredQuestion.record("q?", options_hash="directive_ratify:1")
        DeferredQuestion.consume(question.pk, answer="no")
        DeferredQuestion.objects.filter(pk=question.pk).update(
            created_at=timezone.now() - timedelta(days=WINDOW_DAYS + 1)
        )
        assert compute_metrics(DIRECTIVE_ADMIT).interventions == 0


class TestSendMetrics:
    def test_denied_verdict_is_a_defect_escape(self) -> None:
        SendAudit.objects.create(channel="github", action="post_comment", allowlist_verdict=SendAudit.Verdict.DENIED)
        assert compute_metrics(ON_BEHALF_POST).defect_escapes == 1

    def test_redaction_is_rework(self) -> None:
        SendAudit.objects.create(
            channel="slack",
            action="post_comment",
            allowlist_verdict=SendAudit.Verdict.ALLOWED,
            redaction_applied=True,
        )
        assert compute_metrics(ON_BEHALF_POST).rework == 1

    def test_issue_action_maps_to_public_issue_create(self) -> None:
        SendAudit.objects.create(channel="github", action="issue_create", allowlist_verdict=SendAudit.Verdict.DENIED)
        assert compute_metrics(PUBLIC_ISSUE_CREATE).defect_escapes == 1
        assert compute_metrics(ON_BEHALF_POST).defect_escapes == 0


class TestBreach:
    def test_a_clean_class_is_not_breached(self) -> None:
        assert metrics_breached(DIRECTIVE_ADMIT) is False

    def test_decline_rate_over_threshold_breaches(self) -> None:
        # One approval, one decline → 0.5 > threshold.
        assert DECLINE_RATE_THRESHOLD < 0.5
        _answered("directive_ratify:1", "yes")
        _answered("directive_ratify:2", "no")
        assert metrics_breached(DIRECTIVE_ADMIT) is True

    def test_any_defect_escape_breaches(self) -> None:
        SendAudit.objects.create(channel="github", action="post_comment", allowlist_verdict=SendAudit.Verdict.DENIED)
        assert metrics_breached(ON_BEHALF_POST) is True


class TestOwnerIntervention:
    def test_an_owner_answer_starts_as_an_unresolved_learning_gap(self) -> None:
        question = DeferredQuestion.record("Which configuration applies?", options_hash="directive_ratify:72")
        answer_on_slack(question, "Use the existing default")
        assert DeferredQuestion.objects.filter(pk=question.pk, intervention__is_gap=True).exists()
