"""A coordinator answer is repaired, never refused as a card; a refused one is kept, told to its author and paged."""

from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.owner_answer import post_owner_answer
from teatree.agents.withheld_answer import FED_BACK_ACTION, MARKER, withheld_feedback_lines
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.modelkit.question_card import internal_shorthand
from teatree.core.modelkit.shorthand_repair import without_internal_shorthand
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Session, Task, ThreadBinding, Ticket
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from tests._owner_channel import ADMIN_CHANNEL

_THREAD = "1794996000.000100"
_ISSUE = "https://gitlab.com/acme/factory/-/issues/825"
_PAGE_HASH = "0fed75750f67"


class _SlackWire:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, method: str, *, token: str, json: dict[str, object], idempotent: bool = True) -> dict[str, object]:
        del token, idempotent
        if method == "chat.postMessage":
            self.posts.append(str(json["text"]))
        return {"ok": True, "ts": f"1795000000.{len(self.posts):06d}", "channel": json.get("channel")}

    def get(self, method: str, *, token: str, params: dict[str, str | int]) -> dict[str, object]:
        del method, token
        return {"ok": True, "channel": {"id": params.get("channel"), "is_ext_shared": False}}


class TestACoordinatorAnswerIsRepairedNotRefused(TestCase):
    def setUp(self) -> None:
        conversation = Ticket.objects.create(overlay="t3-teatree")
        self.task = Task.objects.create(
            ticket=conversation,
            session=Session.objects.create(ticket=conversation, overlay="t3-teatree"),
            phase=COORDINATING_PHASE,
            slack_origin={"channel": ADMIN_CHANNEL, "slack_ts": _THREAD, "asker_level": "admin"},
        )
        ThreadBinding.objects.create(channel=ADMIN_CHANNEL, thread_ts=_THREAD, ticket=conversation)
        self.backend = SlackBotBackend(bot_token="xoxb-test")
        self.wire = _SlackWire()
        self.backend._http = cast("object", self.wire)  # ty: ignore[invalid-assignment]
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))

    def test_an_answer_with_a_page_hash_and_a_link_is_sent_with_the_hash_dropped(self) -> None:
        answer = f"The scope is in <{_ISSUE}|the status ticket>; page {_PAGE_HASH} lists the rows."

        assert post_owner_answer(self.task, answer)

        [sent] = self.wire.posts
        assert _PAGE_HASH not in sent
        assert f"<{_ISSUE}|the status ticket>" in sent

    def test_a_link_keeps_the_hash_in_its_address_while_the_bare_one_is_dropped(self) -> None:
        link = f"<https://www.notion.so/Status-{_PAGE_HASH}|the status page>"

        assert without_internal_shorthand(f"Read {link}, page {_PAGE_HASH} has it.") == f"Read {link}, page has it."

    def test_a_card_that_carries_a_hash_is_still_refused_as_shorthand(self) -> None:
        assert _PAGE_HASH in internal_shorthand(f"Which page: {_PAGE_HASH}?")
        assert internal_shorthand(without_internal_shorthand(f"Which page: {_PAGE_HASH}?")) == []

    def test_an_answer_the_contract_still_refuses_is_kept_told_to_its_author_and_paged(self) -> None:
        answer = "The file is at <path> now."

        with patch("teatree.agents.withheld_answer.page_withheld_answer") as page:
            sent = post_owner_answer(self.task, answer)

        assert sent
        assert self.wire.posts == []
        [row] = DeferredQuestion.objects.filter(parked_task=self.task, dedupe_marker__startswith=MARKER)
        assert "<path>" in row.question
        page.assert_called_once()
        assert "was never filled in" in page.call_args.args[0]
        assert page.call_args.args[1] == answer

        assert run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.backend).withheld == 1

        [told] = withheld_feedback_lines(self.task)
        assert "withheld" in told
        assert withheld_feedback_lines(self.task) == ()
        assert DeferredQuestionAudit.objects.filter(question=row, action=FED_BACK_ACTION).count() == 1
