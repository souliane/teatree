from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import (
    BroadcastObservation,
    OperatorIdentity,
    ReviewRequestPost,
    ScannedBroadcast,
    ThreadBinding,
    Ticket,
)
from teatree.core.models.operator_identity import verified_identity
from teatree.core.publishing.own_message_egress import OwnMessageEgress, OwnMessageRefusedError, OwnReaction
from tests.teatree_loop.test_incoming_event_handling_gitlab import BOT, CHANNEL, TS, URLS, FakeSlack


class TestReviewReactionProducerProof(TestCase):
    def setUp(self) -> None:
        self.backend = FakeSlack(
            message={
                "ts": TS,
                "user": "U-owner",
                "text": "Please review.",
                "reactions": [{"name": "eyes", "users": [BOT], "count": 1}],
            }
        )
        self.egress = OwnMessageEgress(self.backend)
        self.reaction = OwnReaction(CHANNEL, TS, "eyes")
        self.source = ScannedBroadcast.record(
            BroadcastObservation(
                channel=CHANNEL,
                slack_ts=TS,
                mr_urls=list(URLS),
                classification="pending",
            )
        )

    def test_an_ordinary_caller_cannot_borrow_a_recorded_maintenance_source(self) -> None:
        with pytest.raises(OwnMessageRefusedError, match="authenticated user"):
            self.egress.remove_own_reaction(
                channel=CHANNEL, ts=TS, emoji="eyes", target=CHANNEL, action="mcp_slack_unreact"
            )
        assert self.backend.wire == []

    def test_a_forged_unsaved_record_is_refused(self) -> None:
        forged = ScannedBroadcast(pk=self.source.pk, channel=CHANNEL, slack_ts=TS, mr_urls=list(URLS))
        self._refused(forged)

    def test_a_record_for_another_message_is_refused(self) -> None:
        self._refused(self.source, OwnReaction(CHANNEL, "999.0", "eyes"))

    def test_a_record_for_another_channel_is_refused(self) -> None:
        self._refused(self.source, OwnReaction("C-other", TS, "eyes"))

    def test_changed_in_memory_provenance_is_refused(self) -> None:
        self.source.mr_urls = [URLS[0]]
        self._refused(self.source)

    def test_deleted_provenance_is_refused(self) -> None:
        ScannedBroadcast.objects.filter(pk=self.source.pk).delete()
        self._refused(self.source)

    def test_a_changed_bot_post_proof_is_refused(self) -> None:
        post = ReviewRequestPost.objects.create(mr_url=URLS[0], slack_channel_id=CHANNEL, slack_thread_ts=TS)
        post.slack_thread_ts = "999.0"
        self._refused(post)

    def test_inspecting_a_reaction_requires_the_same_authenticated_person(self) -> None:
        for handle in ("U-owner", "U-other"):
            user = get_user_model().objects.create_user(username=handle)
            OperatorIdentity.objects.create(user=user, platform="slack", handle=handle)
            OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
        ticket = Ticket.objects.create(requested_by="slack:U-owner")
        ThreadBinding.bind(ticket=ticket, channel=CHANNEL, thread_ts=TS)
        with verified_identity("slack:U-owner"):
            assert self.egress.inspect_own_reaction(channel=CHANNEL, ts=TS, emoji=":eyes:") == self.reaction
        with verified_identity("slack:U-other"), pytest.raises(OwnMessageRefusedError, match="authenticated user"):
            self.egress.inspect_own_reaction(channel=CHANNEL, ts=TS, emoji="eyes")
        assert self.backend.wire == []

    def test_another_users_reaction_cannot_be_borrowed_even_with_recorded_producer_proof(self) -> None:
        self.backend.message["reactions"] = [{"name": "eyes", "users": ["U-other"], "count": 1}]
        with pytest.raises(OwnMessageRefusedError, match="not the factory bot's own reaction"):
            self.egress.remove_review_reaction(self.source, self.reaction, target=CHANNEL, action="review_reconcile")
        assert self.backend.wire == []

    def _refused(self, source: ReviewRequestPost | ScannedBroadcast, reaction: OwnReaction | None = None) -> None:
        with (
            patch.object(self.backend, "reacted_message", wraps=self.backend.reacted_message) as read,
            pytest.raises(OwnMessageRefusedError, match="producer record"),
        ):
            self.egress.remove_review_reaction(
                source, reaction or self.reaction, target=CHANNEL, action="review_reconcile"
            )
        read.assert_not_called()
        assert self.backend.wire == []
