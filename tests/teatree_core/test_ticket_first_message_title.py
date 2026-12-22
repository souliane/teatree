import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connections

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import OperatorIdentity, SendAudit, Ticket
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions, NotifyOutcome, NotifyReason
from teatree.types import RawAPIDict

_ISSUE_URL = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/12"
_LINKED_TITLE = f"<{_ISSUE_URL}|example-group/tooling/example-factory#12> Weekly order report"


@dataclass(frozen=True)
class Post:
    channel: str
    text: str
    thread_ts: str
    ts: str
    blocks: list[RawAPIDict] | None = None


class Slack:
    def __init__(self, *, both_senders_arrive_first: threading.Barrier | None = None) -> None:
        self.posts: list[Post] = []
        self._lock = threading.Lock()
        self._barrier = both_senders_arrive_first
        self.backend = MagicMock(spec=MessagingBackend)
        self.backend.open_dm.side_effect = self._open_dm
        self.backend.post_message.side_effect = self._post_message
        self.backend.fetch_thread_replies.side_effect = lambda *, channel, thread_ts: [{"ts": thread_ts}]
        self.backend.get_permalink.return_value = ""

    def _open_dm(self, _user_id: str) -> str:
        if self._barrier is not None:
            self._barrier.wait(timeout=10)
        return "D-OWNER"

    def _post_message(
        self, *, channel: str, text: str, thread_ts: str = "", blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        with self._lock:
            ts = f"1700000000.{len(self.posts) + 1:06d}"
            self.posts.append(Post(channel, text, thread_ts, ts, blocks))
        return {"ok": True, "ts": ts}

    def roots(self) -> list[Post]:
        return [post for post in self.posts if not post.thread_ts]

    def replies(self) -> list[Post]:
        return [post for post in self.posts if post.thread_ts]


def _deliver(
    slack: Slack,
    ticket: Ticket,
    text: str,
    *,
    blocks: list[RawAPIDict] | None = None,
    user_id: str | None = "U_OWNER",
) -> NotifyOutcome:
    return notify_user_outcome(
        text,
        kind=NotifyKind.INFO,
        idempotency_key=f"first-title-{text}",
        audience=NotifyAudience.ADMIN_QUESTION,
        options=NotifyOptions(backend=slack.backend, user_id=user_id, ticket_id=ticket.pk, blocks=blocks),
    )


def _send(slack: Slack, ticket: Ticket, text: str, *, blocks: list[RawAPIDict] | None = None) -> bool:
    return _deliver(slack, ticket, text, blocks=blocks).sent


def _send_from_a_thread(slack: Slack, ticket: Ticket, text: str) -> bool:
    try:
        return _send(slack, ticket, text)
    finally:
        connections.close_all()


def _requested_by_the_owner(**fields: object) -> Ticket:
    owner, _ = get_user_model().objects.get_or_create(username="owner", defaults={"is_superuser": True})
    OperatorIdentity.objects.get_or_create(user=owner, platform="slack", handle="U_OWNER")
    return Ticket.objects.create(requested_by="slack:U_OWNER", **fields)


def _ticket() -> Ticket:
    return _requested_by_the_owner(issue_url=_ISSUE_URL, extra={"issue_title": "Weekly order report"})


@pytest.mark.django_db
class TestTheFirstMessageOfATicketCarriesItsLinkedTitle:
    def test_the_root_is_the_linked_title_above_the_callers_text_and_a_reply_adds_no_title(self) -> None:
        slack = Slack()
        ticket = _ticket()

        assert _send(slack, ticket, "Which branch should this target?")
        assert _send(slack, ticket, "Also the reviewer")

        (root,) = slack.roots()
        title_line, _, callers_text = root.text.partition("\n")
        assert title_line == _LINKED_TITLE
        assert "Which branch should this target?" in callers_text
        (reply,) = slack.replies()
        assert (reply.channel, reply.thread_ts) == (root.channel, root.ts)
        assert "Also the reviewer" in reply.text
        assert "Weekly order report" not in reply.text
        assert _ISSUE_URL not in reply.text

    def test_a_first_message_with_blocks_leads_with_the_title_in_the_blocks_too(self) -> None:
        slack = Slack()
        card = {"type": "section", "text": {"type": "mrkdwn", "text": "Pick one"}}

        assert _send(slack, _ticket(), "Pick one", blocks=[card])

        (root,) = slack.roots()
        assert root.blocks is not None
        title_block, card_block = root.blocks
        assert title_block == {"type": "section", "text": {"type": "mrkdwn", "text": _LINKED_TITLE}}
        assert "Pick one" in card_block["text"]["text"]

    def test_a_ticket_without_a_link_leads_with_its_title_alone(self) -> None:
        slack = Slack()
        ticket = _requested_by_the_owner(short_description="Local only")

        assert _send(slack, ticket, "note")

        (root,) = slack.roots()
        assert root.text.partition("\n")[0] == "Local only"


_POLICY_TERM = "Quillfeather"
_TITLE_WITH_POLICY_TERM = f"{_POLICY_TERM} rollout"
_LINKED_TITLE_WITH_POLICY_TERM = f"<{_ISSUE_URL}|example-group/tooling/example-factory#12> Quillfeather rollout"
_LINKED_ACCEPTED_TITLE = f"<{_ISSUE_URL}|example-group/tooling/example-factory#12> Nightly report"
_CARD: RawAPIDict = {"type": "section", "text": {"type": "mrkdwn", "text": "Pick one"}}


def _ticket_requested_by_an_operator(slack_handle: str, title: str) -> Ticket:
    operator = get_user_model().objects.create_superuser(username="alice", email="")
    OperatorIdentity.objects.create(user=operator, platform="github", handle="alice", external_id="123")
    OperatorIdentity.objects.create(user=operator, platform="slack", handle=slack_handle)
    return Ticket.objects.create(issue_url=_ISSUE_URL, requested_by="github:alice", extra={"issue_title": title})


@contextmanager
def _configured_owner(slack_id: str) -> Iterator[None]:
    with (
        patch("teatree.core.notify.resolve_user_id", return_value=slack_id),
        patch("teatree.core.notify_targets.resolve_user_id", return_value=slack_id),
    ):
        yield


@pytest.mark.django_db
class TestTheRecipientPolicyAppliesToTheFinalFirstMessage:
    @pytest.mark.parametrize("blocks", [pytest.param(None, id="text-only"), pytest.param([_CARD], id="with-blocks")])
    def test_a_policy_term_in_the_title_refuses_a_first_message_to_another_operator(
        self, blocks: list[RawAPIDict] | None
    ) -> None:
        slack = Slack()
        ticket = _ticket_requested_by_an_operator("U-OP", _TITLE_WITH_POLICY_TERM)

        with patch("teatree.core.send_proxy.overlay_privacy_rules", return_value=([_POLICY_TERM], [])):
            outcome = _deliver(slack, ticket, "Which branch should this target?", blocks=blocks)

        assert outcome.sent is False
        assert outcome.reason is NotifyReason.DELIVERY_FAILED
        assert "send-proxy redacted an operator DM" in outcome.error
        assert slack.posts == []

    def test_another_operator_receives_the_titled_first_message_when_the_policy_accepts_it(self) -> None:
        slack = Slack()
        ticket = _ticket_requested_by_an_operator("U-OP", "Nightly report")

        with patch("teatree.core.send_proxy.overlay_privacy_rules", return_value=([_POLICY_TERM], [])):
            assert _deliver(slack, ticket, "Which branch should this target?").sent

        (root,) = slack.roots()
        assert root.text.partition("\n")[0] == _LINKED_ACCEPTED_TITLE

    def test_the_owner_receives_the_same_title_unchanged(self) -> None:
        slack = Slack()
        ticket = _requested_by_the_owner(issue_url=_ISSUE_URL, extra={"issue_title": _TITLE_WITH_POLICY_TERM})

        with patch("teatree.core.send_proxy.overlay_privacy_rules", return_value=([_POLICY_TERM], [])):
            assert _send(slack, ticket, "Which branch should this target?")

        (root,) = slack.roots()
        assert root.text.partition("\n")[0] == _LINKED_TITLE_WITH_POLICY_TERM
        assert SendAudit.objects.count() == 1

    def test_the_owner_who_requested_the_ticket_receives_the_same_title_unchanged(self) -> None:
        slack = Slack()
        ticket = _ticket_requested_by_an_operator("U_OWNER", _TITLE_WITH_POLICY_TERM)

        with (
            _configured_owner("U_OWNER"),
            patch("teatree.core.send_proxy.overlay_privacy_rules", return_value=([_POLICY_TERM], [])),
        ):
            assert _deliver(slack, ticket, "Which branch should this target?", user_id=None).sent

        (root,) = slack.roots()
        assert root.text.partition("\n")[0] == _LINKED_TITLE_WITH_POLICY_TERM


@pytest.mark.django_db(transaction=True)
class TestTwoConcurrentFirstSendsOpenOneTitledRoot:
    def test_one_root_one_title_and_the_other_send_is_a_reply(self) -> None:
        slack = Slack(both_senders_arrive_first=threading.Barrier(2))
        ticket = _ticket()

        with ThreadPoolExecutor(max_workers=2) as pool:
            sent = list(pool.map(lambda text: _send_from_a_thread(slack, ticket, text), ["alpha", "beta"]))

        assert sent == [True, True]
        assert len(slack.posts) == 2
        (root,) = slack.roots()
        (reply,) = slack.replies()
        assert reply.thread_ts == root.ts
        assert sum(post.text.count(_LINKED_TITLE) for post in slack.posts) == 1
        assert _LINKED_TITLE in root.text
