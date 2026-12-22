"""A loop's schedule row records no plan: it is not a work item, so nothing could be planned on it."""

import pytest
from django.test import TestCase

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import PlanArtifact
from teatree.core.models.errors import TaskMintRefusedError
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL, slack_conversation_anchor
from tests.factories import loop_schedule_row, record_test_plan, ticket_at


class TestAScheduleRowRecordsNoPlan(TestCase):
    def test_record_is_refused_on_every_registered_schedule_row_and_writes_no_row(self) -> None:
        for scheme in LoopAnchorScheme:
            anchor = loop_schedule_row(scheme)
            with self.subTest(scheme=scheme), pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
                record_test_plan(anchor)
            assert not PlanArtifact.objects.filter(ticket=anchor).exists()

    def test_record_bypass_is_refused_on_a_schedule_row_and_writes_no_row(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.SCANNING_NEWS)

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            PlanArtifact.record_bypass(ticket=anchor, plan_text="bypass", recorded_by="owner")

        assert not PlanArtifact.objects.filter(ticket=anchor).exists()

    def test_a_conversation_and_an_owner_message_row_still_record_a_plan(self) -> None:
        rows = [
            ticket_at(slack_conversation_anchor(channel="D-owner", slack_ts="1.0")),
            ticket_at(f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=97"),
        ]

        for row in rows:
            with self.subTest(issue_url=row.issue_url):
                assert record_test_plan(row).ticket_id == row.pk
