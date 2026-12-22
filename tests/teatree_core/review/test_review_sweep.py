"""The review sweep names the bot's false review reactions and the approvals owed, and changes nothing."""

from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import ReviewVerdict, ScannedBroadcast, Session, Task, Ticket
from tests._forge_heads import forge_blockers, forge_shows
from tests._slack_reaction_wire import FakeSlackWire

_MR = "https://gitlab.example.com/team/project/-/merge_requests/111"
_CHANNEL, _TS = "C0REVIEW", "1795313000.000100"
_BOT, _COLLEAGUE = "U0FACTORYBOT", "U0COLLEAGUE"


def _held(*names: str, by: str = _BOT) -> dict[str, object]:
    return {"reactions": [{"name": name, "users": [by]} for name in names]}


def _delivered(url: str) -> None:
    ticket = Ticket.objects.create(issue_url=url, overlay="team-overlay", role=Ticket.Role.REVIEWER)
    session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
    Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)


class TestTheReviewSweep(TestCase):
    def setUp(self) -> None:
        ScannedBroadcast.objects.create(channel=_CHANNEL, slack_ts=_TS, mr_urls=[_MR])
        self.wire = FakeSlackWire(_TS, _held("eyes", "question"))
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        backend = SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0")
        self.enterContext(patch("teatree.core.management.commands.post.messaging_from_overlay", return_value=backend))
        self.checks = "green"
        query = SimpleNamespace(for_ref=lambda _ref: SimpleNamespace(required_checks_status=lambda: self.checks))
        self.enterContext(patch("teatree.core.review.review_sweep.CodeHostQuery", query))

    def sweep(self) -> str:
        return str(call_command("post", "review-sweep"))

    def test_eyes_and_question_on_a_hold_nobody_was_told_about_are_named_for_removal(self) -> None:
        forge_shows(_MR, reviewed_by_factory=True, verdict=ReviewVerdict.Verdict.HOLD)

        listed = self.sweep()

        assert f"remove :eyes: {_CHANNEL} {_TS}" in listed
        assert f"post unreact --channel {_CHANNEL} --ts {_TS} --emoji question" in listed
        assert "comments_pending" in listed
        assert self.wire.calls == []

    def test_a_delivered_review_whose_blockers_are_not_on_the_forge_is_named(self) -> None:
        _delivered(_MR)
        forge_shows(_MR, reviewed_by_factory=True, verdict=ReviewVerdict.Verdict.HOLD)

        listed = self.sweep()

        assert f"blockers recorded and not on the forge: {_MR}" in listed
        assert "approval owed" not in listed

    def test_true_reactions_are_left_alone(self) -> None:
        forge_shows(_MR, reviewed_by_factory=True, verdict=ReviewVerdict.Verdict.HOLD)
        forge_blockers(_MR)

        assert self.sweep() == "nothing to sweep in 1 message(s)"

    def test_a_clean_review_not_approved_at_the_head_is_named_as_an_approval_owed(self) -> None:
        _delivered(_MR)
        forge_shows(_MR, reviewed_by_factory=True)

        listed = self.sweep()

        assert f"approval owed at the current head: {_MR}" in listed
        assert "remove :question:" in listed
        assert "remove :eyes:" not in listed

    def test_a_clean_review_with_red_checks_owes_no_approval(self) -> None:
        _delivered(_MR)
        forge_shows(_MR, reviewed_by_factory=True)
        self.checks = "failed"

        assert "approval owed" not in self.sweep()

    def test_a_check_without_an_approval_at_the_head_and_eyes_on_an_unreviewed_merge_request_go(self) -> None:
        self.wire.message.update(_held("eyes", "white_check_mark"))
        forge_shows(_MR)

        listed = self.sweep()

        assert "remove :eyes:" in listed
        assert "remove :white_check_mark:" in listed

    def test_a_colleagues_reaction_is_never_named(self) -> None:
        self.wire.message.update(_held("eyes", "question", by=_COLLEAGUE))
        forge_shows(_MR)

        assert self.sweep() == "nothing to sweep in 1 message(s)"

    def test_an_unreadable_merge_request_is_reported_and_nothing_is_named(self) -> None:
        listed = self.sweep()

        assert listed.startswith(f"unread: {_CHANNEL} {_TS}")
        assert "remove" not in listed
