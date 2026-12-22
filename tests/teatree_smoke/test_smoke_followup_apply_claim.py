"""An admin's answer on a stuck smoke run is claimed, acted on with no row lock held, then stamped applied."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.smoke.smoke_followup import APPLY_CLAIM_KEY, CARD_PREFIX, EVIDENCE_KEY, FIX_TICKET_LABEL, apply_answer_row

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("private_forge_projects", "smoke_filing_allowed"),
]

_STUCK = {"run": "smoke-box-a-20261208", "error": "the model route refused the run", "url": "https://example.test/9"}


class _Host:
    forge = "gitlab"

    def __init__(self) -> None:
        self.filed_inside_a_transaction: list[bool] = []

    def create_issue(self, *, repo: str, **_: object) -> dict[str, str]:
        self.filed_inside_a_transaction.append(connection.in_atomic_block)
        return {"web_url": f"https://example.test/{repo}/-/issues/1"}


def _answered(**evidence: object) -> DeferredQuestion:
    return DeferredQuestion.objects.create(
        question="The smoke test is stuck: what should the factory do?",
        dedupe_marker=f"{CARD_PREFIX}{_STUCK['run']}",
        evidence={EVIDENCE_KEY: _STUCK, **evidence},
        answered_at=timezone.now(),
        answer_text=FIX_TICKET_LABEL,
        resolved_via=DeferredQuestion.ResolvedVia.SLACK,
    )


def _apply(row: DeferredQuestion, host: _Host) -> bool:
    with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
        return apply_answer_row(row)


class TestApplyingAnAdminsAnswer:
    def test_the_issue_is_filed_with_no_transaction_open_and_the_answer_is_stamped_applied(self) -> None:
        row, host = _answered(), _Host()

        assert _apply(row, host) is True

        row.refresh_from_db()
        assert host.filed_inside_a_transaction == [False]
        assert row.applied_at is not None
        assert APPLY_CLAIM_KEY not in row.evidence

    def test_an_answer_another_applier_holds_is_left_to_it(self) -> None:
        row, host = _answered(**{APPLY_CLAIM_KEY: timezone.now().isoformat()}), _Host()

        assert _apply(row, host) is False

        assert host.filed_inside_a_transaction == []

    def test_an_answer_whose_applier_died_is_taken_again_once_its_claim_expired(self) -> None:
        stale = (timezone.now() - timedelta(hours=1)).isoformat()
        row, host = _answered(**{APPLY_CLAIM_KEY: stale}), _Host()

        assert _apply(row, host) is True

        assert host.filed_inside_a_transaction == [False]

    def test_a_failed_filing_releases_the_claim_and_leaves_the_answer_unapplied(self) -> None:
        row = _answered()

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=None):
            assert apply_answer_row(row) is False

        row.refresh_from_db()
        assert row.applied_at is None
        assert APPLY_CLAIM_KEY not in row.evidence
