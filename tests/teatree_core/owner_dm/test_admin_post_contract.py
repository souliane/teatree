"""Every message bound for an admin passes one contract right before it leaves the Slack egress.

Driven through the real ``SlackBotBackend`` with only Slack's HTTP faked: a refused message never reaches the wire
and leaves one health signal naming its producer.
"""

import dataclasses
from typing import TYPE_CHECKING, ClassVar, cast

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.modelkit.reask_cadence import REMINDER_HEAD
from teatree.core.models import DeferredQuestion, Session, Task, ThreadBinding, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.owner_dm.admin_post_contract import REPLY_CHECK, AdminMessage, AdminPostRefusedError, Rule, problems
from teatree.core.owner_question_message import bump_text, render_blocks, render_text
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD

if TYPE_CHECKING:
    from teatree.backends.slack.http import SlackHttpClient

_ISSUE = "https://gitlab.com/acme/factory/-/issues/825"


class _SlackWire:
    """Slack's Web API as the backend sees it: every call recorded, every post answered with a fresh ts."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def post(self, method: str, *, token: str, json: dict[str, object], idempotent: bool = True) -> dict[str, object]:
        self.calls.append((method, json))
        return {"ok": True, "ts": f"1795000000.{len(self.calls):06d}", "channel": json.get("channel")}

    def get(self, method: str, *, token: str, params: dict[str, str | int]) -> dict[str, object]:
        return {"ok": True, "channel": {"id": params.get("channel"), "is_ext_shared": False}}

    def texts(self) -> list[object]:
        return [payload.get("text") for method, payload in self.calls if method in {"chat.postMessage", "chat.update"}]


def _bot() -> tuple[SlackBotBackend, _SlackWire]:
    backend = SlackBotBackend(bot_token="xoxb-test")
    wire = _SlackWire()
    backend._http = cast("SlackHttpClient", wire)
    return backend, wire


def _refused(backend: SlackBotBackend, **message: str) -> AdminPostRefusedError:
    with pytest.raises(AdminPostRefusedError) as refused:
        backend.post_message(**message)
    return refused.value


def _announce(backend: SlackBotBackend, text: str) -> None:
    backend.post_message(channel=ADMIN_CHANNEL, text=text)


#: A stall notice posted in a card thread.
STALL_NOTICE = (
    "I can't answer right now: it has not started: no worker has picked up your message. Your message is saved "
    "and I'll answer it as soon as that is fixed."
)
#: A coordinator reply with counts and a task id, wrapped by width.
CHATTER_REPLY = (
    "Whether the export fix is already on main is not checked; a start lease may add up to an\n"
    "hour. 2 live, 3 queued, task 34 waits."
)


class TestTheContractRefusesChatter(TestCase):
    def test_the_stall_notice_is_refused_as_chatter_and_never_posted(self) -> None:
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=STALL_NOTICE, thread_ts="1794996000.000100")

        assert Rule.NO_CHATTER in {problem.rule for problem in refused.problems}
        assert wire.texts() == []

    def test_a_rule_broken_only_inside_the_blocks_is_refused_and_never_posted(self) -> None:
        backend, wire = _bot()
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": STALL_NOTICE}}]

        with pytest.raises(AdminPostRefusedError) as refused:
            backend.post_message(channel=ADMIN_CHANNEL, text="Checklist.", thread_ts="1794996035.1", blocks=blocks)

        assert Rule.NO_CHATTER in {problem.rule for problem in refused.value.problems}
        assert wire.texts() == []

    def test_the_wrapped_reply_with_bare_counts_is_refused_with_both_rules(self) -> None:
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=CHATTER_REPLY, thread_ts="1794996000.000100")

        assert {Rule.NO_HARD_BREAKS, Rule.PLAIN_WORDS} <= {problem.rule for problem in refused.problems}
        assert wire.texts() == []

    def test_a_dream_card_whose_why_ends_in_an_ellipsis_is_refused(self) -> None:
        card = dataclasses.replace(
            OWNER_CARD,
            why="The lesson repeats a rule already applied, so the factory cannot settle this...",
            about=CardSubject.issue(_ISSUE, "Dream lessons waiting for an admin"),
        )
        row = DeferredQuestion.record("Apply this lesson?", card=card, composed=True)
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=render_text(row))

        assert Rule.NOTHING_CUT in {problem.rule for problem in refused.problems}
        assert wire.texts() == []

    def test_a_self_improve_card_named_by_its_detector_is_refused(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.factory("Self-improve: loop_health"))
        row = DeferredQuestion.objects.create(
            question="Start the ticket its own monitor opened?",
            evidence=card.to_evidence(),
            options_json=card.options_json(),
            composed_at=timezone.now(),
        )
        backend, _wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=render_text(row))

        assert Rule.CARD in {problem.rule for problem in refused.problems}
        assert "loop_health" in str(refused)

    def test_a_question_in_prose_is_refused_as_not_a_card(self) -> None:
        backend, _wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=f"Shall I close <{_ISSUE}|the dream umbrella>?")

        assert [problem.rule for problem in refused.problems] == [Rule.QUESTION_IS_A_CARD]

    def test_a_notice_naming_a_ticket_by_number_only_is_refused(self) -> None:
        backend, _wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text="The ticket 43 is merged.")

        assert Rule.SUBJECT in {problem.rule for problem in refused.problems}

    def test_a_notice_ending_in_a_ticket_number_still_needs_a_subject_link(self) -> None:
        ticket = Ticket.objects.create(extra={"issue_title": "Rotate the backup key"})
        backend, wire = _bot()

        refused = _refused(
            backend, channel=ADMIN_CHANNEL, text=f"<{_ISSUE}|Rotate the backup key (ticket {ticket.pk})>"
        )

        assert Rule.SUBJECT in {problem.rule for problem in refused.problems}
        assert wire.texts() == []

    def test_the_same_reply_twice_in_one_thread_is_refused_the_second_time(self) -> None:
        backend, wire = _bot()
        reply = "Done: the nightly fetch is removed."
        backend.post_message(channel=ADMIN_CHANNEL, text=reply, thread_ts="1794996000.000100")

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=reply, thread_ts="1794996000.000100")

        assert [problem.rule for problem in refused.problems] == [Rule.NOT_TWICE]
        assert wire.texts() == [reply]

    def test_a_refusal_is_recorded_on_the_health_signals_with_its_producer(self) -> None:
        backend, _wire = _bot()

        _refused(backend, channel=ADMIN_CHANNEL, text="widget#12 is merged.")

        issue = KnownIssue.objects.open().get(kind="admin_post_refused")
        assert __name__ in issue.summary
        assert issue.fingerprint.endswith(":subject")

    def test_a_refusal_finding_closes_once_its_producer_delivers_and_another_producers_stays(self) -> None:
        backend, wire = _bot()
        _refused(backend, channel=ADMIN_CHANNEL, text="widget#13 is merged.")
        with pytest.raises(AdminPostRefusedError):
            _announce(backend, "widget#12 is merged.")

        _announce(backend, "Done: the nightly fetch is removed.")

        assert wire.texts() == ["Done: the nightly fetch is removed."]
        [still_open] = KnownIssue.objects.open().filter(kind="admin_post_refused")
        assert f"{__name__}._refused" in still_open.fingerprint


class TestACardOrReminderMentionsExactlyOnePerson(TestCase):
    def test_a_post_to_an_admin_that_mentions_a_group_is_refused(self) -> None:
        backend, _wire = _bot()

        for group in ("<!channel>", "<!here>", "<!subteam^S0TEAM|@devs>"):
            refused = _refused(backend, channel=ADMIN_CHANNEL, text=f"{group} the deploy is done.")

            assert [problem.rule for problem in refused.problems] == [Rule.ONE_MENTION]

    def test_a_card_with_no_mention_or_with_two_people_is_refused_and_one_person_passes(self) -> None:
        card = f"ref: question 41\nMay I remove <{_ISSUE}|the nightly fetch>?"

        assert [p.rule for p in problems(AdminMessage(channel=ADMIN_CHANNEL, text=card))].count(Rule.ONE_MENTION) == 1
        two = f"<@U0ONE> {card} cc <@U0TWO>"
        assert Rule.ONE_MENTION in [p.rule for p in problems(AdminMessage(channel=ADMIN_CHANNEL, text=two))]
        one = f"<@U0ONE> {card}"
        assert Rule.ONE_MENTION not in [p.rule for p in problems(AdminMessage(channel=ADMIN_CHANNEL, text=one))]

    def test_the_daily_reminder_needs_its_mention_too(self) -> None:
        bare = AdminMessage(
            channel=ADMIN_CHANNEL, text=f"{REMINDER_HEAD}\n- <{_ISSUE}|the nightly fetch>, asked 2 days ago."
        )
        mentioned = dataclasses.replace(bare, text=f"<@U0ONE> {bare.text}")

        assert Rule.ONE_MENTION in [p.rule for p in problems(bare)]
        assert Rule.ONE_MENTION not in [p.rule for p in problems(mentioned)]


class TestTheContractPassesWhatIsRight(TestCase):
    def test_a_card_that_keeps_the_card_rules_and_links_its_subject_is_posted(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.issue(_ISSUE, "Remove the nightly fetch"))
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=card, composed=True)
        backend, wire = _bot()

        sent = f"<@U0ADMIN> {render_text(row)}"
        backend.post_message(channel=ADMIN_CHANNEL, text=sent, blocks=render_blocks(row))

        assert wire.texts() == [sent]

    def test_a_card_answered_before_the_post_is_never_posted(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.issue(_ISSUE, "Remove the nightly fetch"))
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=card, composed=True)
        text = f"<@U0ADMIN> {render_text(row)}"
        DeferredQuestion.objects.filter(pk=row.pk).update(answered_at=timezone.now(), answer_text="Yes")
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=text)

        assert [problem.rule for problem in refused.problems] == [Rule.CARD_STILL_WAITS]
        assert wire.texts() == []

    def test_closing_an_answered_card_in_place_is_allowed(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.issue(_ISSUE, "Remove the nightly fetch"))
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=card, composed=True)
        DeferredQuestion.objects.filter(pk=row.pk).update(answered_at=timezone.now(), answer_text="Yes")
        backend, wire = _bot()

        backend.update_message(
            channel=ADMIN_CHANNEL,
            ts="1.1",
            text=render_text(row),
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "You chose: Yes"}}],
        )

        assert len(wire.texts()) == 1

    def test_a_short_coordinator_reply_with_a_list_is_posted(self) -> None:
        backend, wire = _bot()
        reply = (
            f"Two things are running for <{_ISSUE}|the nightly fetch removal>:\n"
            "- the tests of the change\n"
            "- the review of its merge request"
        )

        backend.post_message(channel=ADMIN_CHANNEL, text=reply, thread_ts="1794996000.000100")

        assert wire.texts() == [reply]

    def test_a_message_to_a_colleague_channel_is_not_the_contract_s_business(self) -> None:
        backend, wire = _bot()

        backend.post_message(channel="C0COLLEAGUES", text="status chatter... with no link?")

        assert len(wire.texts()) == 1


class TestTheCoordinatorAnswerContractIsAPart(TestCase):
    registered: ClassVar[str] = REPLY_CHECK

    def test_the_agents_layer_registers_its_answer_check_at_startup(self) -> None:
        assert get_resolver(self.registered)("one short line") == []

    def test_an_overlong_reply_in_a_coordinator_conversation_is_refused_by_that_part(self) -> None:
        conversation = Ticket.objects.create()
        Task.objects.create(
            ticket=conversation, session=Session.objects.create(ticket=conversation), phase=COORDINATING_PHASE
        )
        ThreadBinding.objects.create(channel=ADMIN_CHANNEL, thread_ts="1794996000.000100", ticket=conversation)
        backend, _wire = _bot()
        reply = "\n".join(f"Line {n} of the answer, with <{_ISSUE}|its ticket>." for n in range(12))

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=reply, thread_ts="1794996000.000100")

        assert [problem.rule for problem in refused.problems] == [Rule.REPLY]


class TestACoordinatorAnswerIsNotHeldToTheCardWordingRules(TestCase):
    def _conversation(self) -> None:
        conversation = Ticket.objects.create()
        Task.objects.create(
            ticket=conversation, session=Session.objects.create(ticket=conversation), phase=COORDINATING_PHASE
        )
        ThreadBinding.objects.create(channel=ADMIN_CHANNEL, thread_ts="1794996000.000100", ticket=conversation)

    def test_a_reply_in_a_coordinator_conversation_with_a_page_hash_is_not_refused_as_shorthand(self) -> None:
        self._conversation()
        backend, wire = _bot()

        backend.post_message(
            channel=ADMIN_CHANNEL,
            text=f"The rows are on page 0fed75750f67, see <{_ISSUE}|the status ticket>.",
            thread_ts="1794996000.000100",
        )

        assert len(wire.texts()) == 1

    def test_the_same_words_in_a_post_outside_a_conversation_are_still_refused(self) -> None:
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text="The rows are on page 0fed75750f67 for review.")

        assert Rule.PLAIN_WORDS in {problem.rule for problem in refused.problems}
        assert wire.texts() == []


#: An idle-factory post: unfilled placeholders, reason codes, no ticket link.
IDLE_FACTORY_POST = (
    "7 tasks have waited over 15 minutes while the worker is mostly idle. Why they wait: 4x no refusal recorded: "
    "held before a claim (an admission cap or the queue drain); 1x limit_parked: weekly window spent; "
    "1x checkout_parked: Checkout <path> is already occupied by task:34, held since <time>, lease expires <time>. "
    "Wait for it, or hand it back with `t3 <overlay> worktree release-occupancy <path> Nothing is evicted or deleted "
    "on your behalf.; 1x review_held: the checkout and the forge disagree on the head"
)


class TestTheIdleFactoryPost(TestCase):
    def test_it_is_refused_for_its_placeholders_and_its_reason_codes(self) -> None:
        backend, wire = _bot()

        refused = _refused(backend, channel=ADMIN_CHANNEL, text=IDLE_FACTORY_POST)

        rules = {problem.rule for problem in refused.problems}
        assert {Rule.UNFILLED, Rule.PLAIN_WORDS, Rule.SUBJECT} <= rules
        assert "<path>" in str(refused)
        assert {"limit_parked", "checkout_parked", "review_held", "task:34", "4x"} <= set(
            str(refused).replace(",", " ").split()
        )
        assert wire.texts() == []


#: Info posts as a producer may word them.
SCORECARD_POST = (
    "Scorecard ticket #43: factory 10.0 h scored (own infra 1.0 h), external 0.0 h, unclassified 0.5 h, "
    "elapsed 12.0 h; 5 tasks, 1 failed; 1 back, 1 repeated moves; 1 stranded (1.0 h); 1 human touches."
)
PRESET_POST = "Loop preset \u2192 present (manual override - admin ordered the switch to present (typed))."
UNAUDITED_MERGE_POST = (
    "widget#12 was merged by someone else with no review at its head, and no merge audit row exists for this commit."
)


class TestAPostSaysWhatMattersInProportion(TestCase):
    def test_the_scorecard_post_naming_its_ticket_by_number_is_refused(self) -> None:
        refused = _refused(_bot()[0], channel=ADMIN_CHANNEL, text=SCORECARD_POST)

        assert Rule.SUBJECT in {problem.rule for problem in refused.problems}

    def test_the_preset_post_explaining_who_ordered_what_is_refused(self) -> None:
        refused = _refused(_bot()[0], channel=ADMIN_CHANNEL, text=PRESET_POST)

        assert Rule.PROPORTION in {problem.rule for problem in refused.problems}

    def test_the_merge_alert_naming_its_merge_request_by_number_is_refused(self) -> None:
        refused = _refused(_bot()[0], channel=ADMIN_CHANNEL, text=UNAUDITED_MERGE_POST)

        assert Rule.SUBJECT in {problem.rule for problem in refused.problems}

    def test_nothing_to_do_filler_is_refused(self) -> None:
        refused = _refused(_bot()[0], channel=ADMIN_CHANNEL, text="The nightly check ran; nothing to do.")

        assert [problem.rule for problem in refused.problems] == [Rule.PROPORTION]

    def test_a_short_line_about_no_ticket_needs_no_link(self) -> None:
        backend, wire = _bot()

        backend.post_message(channel=ADMIN_CHANNEL, text="Loops now follow the present preset.")

        assert wire.texts() == ["Loops now follow the present preset."]

    def test_a_post_about_a_ticket_with_its_title_link_and_one_line_of_context_passes(self) -> None:
        backend, wire = _bot()
        text = f"<{_ISSUE}|Remove the nightly fetch> is merged after 4.2 hours. Nothing needed."

        backend.post_message(channel=ADMIN_CHANNEL, text=text)

        assert wire.texts() == [text]


class TestWhatTheProducersSendTodayPasses(TestCase):
    def test_the_bump_in_a_cards_own_thread_passes(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.issue(_ISSUE, "Remove the nightly fetch"))
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=card, composed=True)
        DeferredQuestion.objects.filter(pk=row.pk).update(slack_ts="1794996000.000100", slack_channel=ADMIN_CHANNEL)
        row.refresh_from_db()

        text = bump_text(row, now=timezone.now())

        assert problems(AdminMessage(channel=ADMIN_CHANNEL, text=text, thread_ts=row.slack_ts)) == []

    def test_a_ticket_named_by_number_and_title_in_its_link_passes(self) -> None:
        text = f"<{_ISSUE}|#825 (One contract check for admin posts)> is merged. Nothing needed."

        assert problems(AdminMessage(channel=ADMIN_CHANNEL, text=text)) == []

    def test_a_reply_outside_a_coordinator_conversation_is_not_held_to_the_answer_contract(self) -> None:
        text = "Is this still wanted? The ticket thread asks again tomorrow."

        found = problems(AdminMessage(channel=ADMIN_CHANNEL, text=text, thread_ts="1794996000.000100"))

        assert Rule.REPLY not in {problem.rule for problem in found}
