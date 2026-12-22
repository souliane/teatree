"""The Slack listener turns the verified owner's words into grants; nothing else writes one."""

from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.cli.slack import listen
from teatree.core.models import (
    DeferredQuestion,
    OwnerGrant,
    OwnerGrantUse,
    PendingChatInjection,
    Session,
    Ticket,
    Worktree,
)
from teatree.core.models.thread_binding import ThreadBinding
from teatree.loops import slack_inbound
from teatree.types import RawAPIDict
from tests._owner_grant_kit import CARD, hook_call, hook_module, install_in_process_t3, pre_tool_use

pytestmark = pytest.mark.django_db

OWNER = "U0OWNER"
COLLEAGUE = "U0COLLEAGUE"
DM = "D0OWNER"
CARD_TS = "1730926000.000100"
REPLY_TS = "1730926100.000200"
ISSUE = "https://forge.invalid/example-group/tooling/example-factory/-/work_items/694"
COLLEAGUES_ISSUE = "https://forge.invalid/example-group/example-client/-/issues/73"


@dataclass
class OwnerBackend:
    user_id: str = OWNER

    @staticmethod
    def auth_test() -> RawAPIDict:
        return {"ok": True, "user_id": "U0BOT", "bot_id": "B0BOT"}

    @staticmethod
    def open_dm(_user: str) -> str:
        return DM


@pytest.fixture(autouse=True)
def _a_listener_for_the_demo_overlay() -> object:
    slack_inbound.reset_dm_recorders()
    with patch.object(slack_inbound, "messaging_from_overlay", return_value=OwnerBackend()):
        yield
    slack_inbound.reset_dm_recorders()


def _card_on_a_ticket(tmp_path: Path) -> DeferredQuestion:
    ticket = Ticket.objects.create(issue_url=ISSUE, overlay="demo")
    Worktree.objects.create(
        ticket=ticket, repo_path="example-factory", branch="factory/694", extra={"worktree_path": str(tmp_path)}
    )
    return DeferredQuestion.record(
        "Can I ship the rollout?",
        card=CARD,
        composed=True,
        task_session=Session.objects.create(ticket=ticket),
        slack_channel=DM,
        slack_ts=CARD_TS,
    )


def _reply(user: str, text: str = "yes, ship it and merge it", *, thread_ts: str = CARD_TS) -> RawAPIDict:
    return {
        "type": "message",
        "channel_type": "im",
        "channel": DM,
        "ts": REPLY_TS,
        "thread_ts": thread_ts,
        "user": user,
        "text": text,
    }


class TestTheListenerRecordsTheOwnersWords:
    def test_a_message_of_the_owner_in_a_card_thread_writes_a_found_grant_scoped_to_the_threads_subject(
        self, tmp_path: Path
    ) -> None:
        _card_on_a_ticket(tmp_path)

        slack_inbound.record_slack_dm("demo", _reply(OWNER))

        grant = OwnerGrant.objects.get()
        assert (grant.quote, grant.source, grant.quote_found, grant.gates, grant.subject) == (
            "yes, ship it and merge it",
            f"slack:{DM}:{REPLY_TS}",
            True,
            ["*"],
            ISSUE,
        )
        assert grant.recorded_by == f"slack-listener:{OWNER}"

    def test_a_message_in_the_thread_of_a_permission_card_records_nothing_of_its_own(self, tmp_path: Path) -> None:
        card = _card_on_a_ticket(tmp_path)
        about = {"kind": "issue", "title": "Stale responses in decision loading", "url": COLLEAGUES_ISSUE}
        evidence = {**card.evidence, "about": about, "allows_gate": "raw_issue_write"}
        DeferredQuestion.objects.filter(pk=card.pk).update(evidence=evidence)

        slack_inbound.record_slack_dm("demo", _reply(OWNER))

        assert OwnerGrant.objects.count() == 0

    @pytest.mark.parametrize(
        "text", ["no", "No, do not ship it", "don't merge that", "yes but not now", "hold off", "what does it change?"]
    )
    def test_a_refusal_or_a_question_of_the_owner_writes_no_grant(self, tmp_path: Path, text: str) -> None:
        _card_on_a_ticket(tmp_path)

        slack_inbound.record_slack_dm("demo", _reply(OWNER, text))

        assert OwnerGrant.objects.count() == 0

    def test_a_message_from_any_other_user_writes_no_grant(self, tmp_path: Path) -> None:
        _card_on_a_ticket(tmp_path)

        slack_inbound.record_slack_dm("demo", _reply(COLLEAGUE))

        assert OwnerGrant.objects.count() == 0
        assert list(PendingChatInjection.objects.values_list("user_id", flat=True)) == [COLLEAGUE]

    def test_a_message_in_no_thread_writes_no_grant_because_it_has_no_subject(self) -> None:
        slack_inbound.record_slack_dm("demo", _reply(OWNER, thread_ts=""))

        assert (OwnerGrant.objects.count(), PendingChatInjection.objects.count()) == (0, 1)

    def test_a_message_in_a_ticket_thread_is_scoped_to_that_ticket(self) -> None:
        ticket = Ticket.objects.create(issue_url=ISSUE, overlay="demo")
        ThreadBinding.bind(ticket=ticket, channel=DM, thread_ts="1730925000.000100")

        slack_inbound.record_slack_dm("demo", _reply(OWNER, thread_ts="1730925000.000100"))

        assert OwnerGrant.objects.get().subject == ISSUE

    def test_the_same_message_delivered_twice_writes_one_grant(self, tmp_path: Path) -> None:
        _card_on_a_ticket(tmp_path)

        slack_inbound.record_slack_dm("demo", _reply(OWNER))
        slack_inbound.record_slack_dm("demo", _reply(OWNER))

        assert OwnerGrant.objects.count() == 1


class TestAfterTheOwnersReplyAGatedActionPasses:
    def test_the_gate_refuses_before_the_reply_and_passes_after_it_with_the_grant_in_the_use_row(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _card_on_a_ticket(tmp_path)
        install_in_process_t3(monkeypatch)
        guard = hook_module(monkeypatch, "gate_bypass_guard")

        def attempt(call_id: str) -> bool:
            data = hook_call(tmp_path, "t3 teatree gate disable", call_id=call_id)
            pre_tool_use(monkeypatch, data)
            return guard.handle_block_gate_bypass(data)

        before = attempt("call-1")
        slack_inbound.record_slack_dm("demo", _reply(OWNER))
        after = attempt("call-2")

        grant = OwnerGrant.objects.get()
        use = OwnerGrantUse.objects.get()
        assert (before, after, use.grant_id, use.subject) == (True, False, grant.pk, ISSUE)  # ty: ignore[unresolved-attribute]
        assert f"owner grant {grant.pk}" in capsys.readouterr().err

    def test_a_reply_about_one_ticket_does_not_pass_a_gate_in_another_tickets_checkout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        other_checkout = tmp_path / "other"
        other_checkout.mkdir()
        first_checkout = tmp_path / "first"
        first_checkout.mkdir()
        _card_on_a_ticket(first_checkout)
        Worktree.objects.create(
            ticket=Ticket.objects.create(issue_url=f"{ISSUE}9", overlay="demo"),
            repo_path="example-factory",
            branch="factory/695",
            extra={"worktree_path": str(other_checkout)},
        )
        install_in_process_t3(monkeypatch)
        slack_inbound.record_slack_dm("demo", _reply(OWNER))
        data = hook_call(other_checkout, "t3 teatree gate disable")
        pre_tool_use(monkeypatch, data)

        assert hook_module(monkeypatch, "gate_bypass_guard").handle_block_gate_bypass(data) is True


def _tap(user: str, *, number: int = 1, label: str = "Yes") -> dict[str, object]:
    return {
        "user": {"id": user},
        "channel": {"id": DM},
        "message": {"ts": CARD_TS},
        "actions": [
            {
                "action_id": f"owner-question-option-{number}",
                "value": str(number),
                "text": {"type": "plain_text", "text": label},
            }
        ],
    }


class TestTheListenerRecordsTheOwnersCardAnswer:
    def test_the_owners_tap_on_a_card_writes_a_found_grant_with_the_card_as_its_source(self, tmp_path: Path) -> None:
        card = _card_on_a_ticket(tmp_path)

        with patch.object(listen, "messaging_from_overlay", return_value=OwnerBackend()):
            listen._answer_click("demo", _tap(OWNER))

        grant = OwnerGrant.objects.get()
        card.refresh_from_db()
        assert (card.is_pending, grant.quote, grant.source, grant.quote_found, grant.subject) == (
            False,
            "Yes",
            f"slack:{DM}:{CARD_TS}",
            True,
            ISSUE,
        )

    def test_a_declining_tap_answers_the_card_and_writes_no_grant(self, tmp_path: Path) -> None:
        card = _card_on_a_ticket(tmp_path)

        with patch.object(listen, "messaging_from_overlay", return_value=OwnerBackend()):
            listen._answer_click("demo", _tap(OWNER, number=2, label="No"))

        card.refresh_from_db()
        assert (card.is_pending, card.answer_text, OwnerGrant.objects.count()) == (False, "No", 0)

    def test_a_tap_by_anyone_else_writes_no_grant(self, tmp_path: Path) -> None:
        _card_on_a_ticket(tmp_path)

        with patch.object(listen, "messaging_from_overlay", return_value=OwnerBackend()):
            listen._answer_click("demo", _tap(COLLEAGUE))

        assert OwnerGrant.objects.count() == 0
