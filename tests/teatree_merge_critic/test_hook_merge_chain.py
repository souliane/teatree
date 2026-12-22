from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.gates.merge_quality_gate import build_merge_quality_contract, unmet_items
from teatree.core.models import CriticVerdict
from teatree.core.models.critic_verdict import CriticEvidenceUnavailableError
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.critic_continuity import merge_critic_continuity
from teatree.merge_critic.critic_lineage import MergeLineage
from teatree.ops.models import CriticItemWaiver
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._merge_chain_fixtures import CRITIC, merge_verdict, planned_ticket

_OLD_HEAD = "a" * 40
_NEW_HEAD = "b" * 40
_FAIL = {"test_value": "FAIL: tests/t.py::test_x REDUNDANT", "cleanliness": "x.py:3"}


class _MergeChainCase(TestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)
        self.ticket = planned_ticket()
        merge_verdict(self.ticket, _OLD_HEAD, **_FAIL)

    def without_the_hook(self, name: str):
        return patch.object(self.review, name, None)


class TestTheMergeCriticContractListsTheRoundsOfItsOwnMergeRequest(_MergeChainCase):
    def test_the_overlays_prior_rounds_block_replaces_the_ticket_wide_history(self) -> None:
        contract = build_merge_quality_contract(self.ticket, _NEW_HEAD)

        assert "PRIOR ROUNDS on this merge request's branch, oldest first" in contract
        assert "EARLIER MERGE VERDICTS" not in contract

    def test_core_lists_every_verdict_of_the_ticket_when_no_overlay_answers(self) -> None:
        with self.without_the_hook("prior_rounds_block"):
            contract = build_merge_quality_contract(self.ticket, _NEW_HEAD)

        assert "EARLIER MERGE VERDICTS (oldest first)" in contract
        assert "PRIOR ROUNDS" not in contract


class TestAWaivedMergeCriticItemIsNotUnmet(_MergeChainCase):
    def setUp(self) -> None:
        super().setUp()
        self.verdict = CriticVerdict.objects.get(ticket=self.ticket, head_sha=_OLD_HEAD)
        CriticItemWaiver.grant(ticket=self.ticket, slug="test_value", approved_by="alex.doe", why="pinned twice")

    def test_the_slug_the_overlay_names_waived_is_met(self) -> None:
        assert "test_value" not in unmet_items(self.verdict)

    def test_core_counts_the_slug_unmet_when_no_overlay_names_a_waiver(self) -> None:
        with self.without_the_hook("waived_critic_items"):
            assert "test_value" in unmet_items(self.verdict)


class TestAVerdictAnswersForTheFindingsOfItsOwnMergeRequest(_MergeChainCase):
    def record_a_pass_without_resolutions(self) -> CriticVerdict:
        envelope = {
            "grader_identity": CRITIC,
            "items": [
                {"slug": "test_value", "status": "pass", "citation": "tests/t.py::test_y"},
                {"slug": "cleanliness", "status": "pass", "citation": "y.py:1"},
            ],
        }
        return CriticVerdict.record_from_envelope(
            ticket=self.ticket, transition="merge", head_sha=_NEW_HEAD, envelope=envelope
        )

    def test_a_previous_round_the_overlay_does_not_count_demands_no_resolution(self) -> None:
        no_earlier_round = MagicMock(**{"read.return_value.previous.return_value": None})
        with patch.object(self.review, "merge_lineage", no_earlier_round):
            assert self.record_a_pass_without_resolutions().head_sha == _NEW_HEAD

    def test_core_demands_the_resolution_of_the_ticket_newest_round_when_no_overlay_answers(self) -> None:
        with self.without_the_hook("merge_lineage"), pytest.raises(CriticEvidenceUnavailableError):
            self.record_a_pass_without_resolutions()

    def test_the_hook_reads_the_lineage_the_overlay_helper_reads(self) -> None:
        assert isinstance(self.review.merge_lineage.read(self.ticket, _NEW_HEAD), MergeLineage)


class TestTheMergeCriticBriefPrintsEveryFindingIdToCite(_MergeChainCase):
    def test_it_names_the_ids_the_check_demands(self) -> None:
        brief = merge_critic_continuity(self.ticket, _NEW_HEAD)

        assert "FINDING IDS TO RESOLVE" in brief
        assert f"- test_value: {_OLD_HEAD}:test_value:0" in brief

    def test_core_prints_the_prior_judgment_alone_when_no_overlay_answers(self) -> None:
        with self.without_the_hook("merge_lineage"):
            brief = merge_critic_continuity(self.ticket, _NEW_HEAD)

        assert f"CONTINUITY FROM {_OLD_HEAD}" in brief
        assert "FINDING IDS TO RESOLVE" not in brief
