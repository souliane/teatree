"""The scanning-news envelope is recorded AND delivered as a press review on the dashboard, mirrored to a chat."""

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.coordinator_answer_contract import check
from teatree.agents.reactive_envelope_recorders import deliver_answer, record_reactive_envelopes
from teatree.core.answering.coordinator_actions import run_coordinator_actions
from teatree.core.escalation.raise_card import EscalationFacts, SituationKind, raise_card
from teatree.core.modelkit import gate_registry
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import (
    BotPing,
    DeferredQuestion,
    Directive,
    EscalationRequest,
    OutboundClaim,
    PendingArticleSuggestion,
    PendingTriageRecommendation,
    Session,
    SessionTodo,
    Task,
    TaskAttempt,
    ThreadBinding,
    Ticket,
)
from teatree.core.models.asker import asker_stamp
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.provenance import Provenance
from teatree.core.news_digest import digest_key
from teatree.core.news_sources import NEWS_SOURCES
from teatree.core.notify import NotifyKind
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.types import AskerLevel, RawAPIDict
from teatree.utils.url_slug import slack_conversation_anchor
from teatree.verification.url_check import UrlCheckResult, UrlCheckStatus
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._intake_kit import owner_transport
from tests._owner_aliases import register_owner_aliases
from tests._owner_channel import assert_a_plain_card
from tests.factories import TicketFactory
from tests.teatree_dash.signed_in import signed_in

_SUGGESTIONS = [
    {
        "title": "An agent eval harness",
        "url": "https://example.com/eval",
        "rationale": "mirrors src/teatree/eval/backends.py",
    },
    {"title": "Loop scheduling", "url": "https://example.com/loop", "rationale": "relevant to the tick cadence"},
]


_READ_ONE = {"source_reads": [{"url": NEWS_SOURCES[0].url, "read": True}]}


def _news_task() -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, overlay="t3-teatree")
    session = Session.objects.create(ticket=ticket, agent_id="scanning-news")
    return Task.objects.create(ticket=ticket, session=session, phase="scanning_news")


class TestScanningNewsDigestDelivery(TestCase):
    def setUp(self) -> None:
        """Every cited URL resolves — this suite tests delivery, not URL verification."""
        resolving_urls = mock.patch(
            "teatree.core.models.pending_article_suggestion.check_url",
            side_effect=lambda url: UrlCheckResult(url=url, status=UrlCheckStatus.OK, http_status=200),
        )
        resolving_urls.start()
        self.addCleanup(resolving_urls.stop)

    def test_the_digest_is_formatted_for_owner_delivery(self) -> None:
        task = _news_task()

        with mock.patch("teatree.agents.reactive_envelope_recorders.notify_user", return_value=True) as notify:
            record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")

        assert notify.call_count == 1
        text = notify.call_args.args[0]
        assert "<https://example.com/eval|An agent eval harness>" in text
        assert "`src/teatree/eval/backends.py`" in text
        assert notify.call_args.kwargs["audience"] is NotifyAudience.ADMIN_DELIVERY
        assert notify.call_args.kwargs["kind"] is NotifyKind.INFO
        assert notify.call_args.kwargs["linkify"] is False

    def test_the_digest_is_idempotent_per_task(self) -> None:
        task = _news_task()

        with mock.patch("teatree.agents.reactive_envelope_recorders.notify_user", return_value=True) as notify:
            record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")

        assert notify.call_args.kwargs["idempotency_key"] == f"news-digest:{task.pk}"

    def test_a_failed_slack_post_never_loses_the_recorded_candidates(self) -> None:
        task = _news_task()

        with mock.patch(
            "teatree.agents.reactive_envelope_recorders.notify_user",
            side_effect=RuntimeError("slack down"),
        ):
            record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")

        assert PendingArticleSuggestion.objects.count() == 2

    def test_a_scan_with_nothing_new_says_so_with_the_sources_it_read(self) -> None:
        task = _news_task()

        with mock.patch("teatree.agents.reactive_envelope_recorders.notify_user") as notify:
            record_reactive_envelopes(task, {**_READ_ONE, "article_suggestions": []}, phase="scanning_news")

        assert "nothing new in the 1 source(s) read" in notify.call_args.args[0]

    def test_an_empty_rendered_digest_posts_nothing_but_keeps_the_candidates(self) -> None:
        # An empty digest leaves the settled article decisions intact.
        task = _news_task()

        with (
            mock.patch("teatree.agents.reactive_envelope_recorders.render_digest", return_value=""),
            mock.patch("teatree.agents.reactive_envelope_recorders.notify_user") as notify,
        ):
            record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")

        notify.assert_not_called()
        assert PendingArticleSuggestion.objects.count() == 2


class TestThePressReviewIsAlwaysShownOnTheDashboard(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            mock.patch(
                "teatree.core.models.pending_article_suggestion.check_url",
                side_effect=lambda url: UrlCheckResult(url=url, status=UrlCheckStatus.OK, http_status=200),
            )
        )
        self.admin = signed_in("amy", DashRole.ADMIN)

    def _scan(self, suggestions: list[dict[str, str]]) -> Task:
        task = _news_task()
        task.claim(claimed_by="loop-slot")
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(task, {**_READ_ONE, "summary": "scanned", "article_suggestions": suggestions})
        return task

    def test_the_digest_is_a_dashboard_message_and_never_ends_as_a_pull_only_notice(self) -> None:
        task = self._scan(_SUGGESTIONS)

        assert BotPing.objects.get(idempotency_key=digest_key(task.pk)).status == BotPing.Status.SENT
        assert "An agent eval harness" in self.admin.get(reverse("dash:conversations")).text

    def test_a_scan_with_nothing_new_posts_one_line_naming_the_sources_it_read(self) -> None:
        self._scan(_SUGGESTIONS)
        task = self._scan(_SUGGESTIONS)

        assert BotPing.objects.get(idempotency_key=digest_key(task.pk)).status == BotPing.Status.SENT
        assert "nothing new in the 1 source(s) read" in self.admin.get(reverse("dash:conversations")).text


class TestTheDigestIsDeliveredToTheOwnerAlone(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            mock.patch(
                "teatree.core.models.pending_article_suggestion.check_url",
                side_effect=lambda url: UrlCheckResult(url=url, status=UrlCheckStatus.OK, http_status=200),
            )
        )
        self.slack = owner_transport(self)

    def test_a_scan_its_retry_and_a_rescan_reach_only_the_owners_chat_and_only_once(self) -> None:
        task = _news_task()
        record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")
        record_reactive_envelopes(task, {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")
        record_reactive_envelopes(_news_task(), {"article_suggestions": _SUGGESTIONS}, phase="scanning_news")

        assert {call.args for call in self.slack.open_dm.call_args_list} == {("U0OWNER",)}
        posts = [str(call) for call in self.slack.post_message.call_args_list]
        [digest] = [post for post in posts if "<https://example.com/eval|An agent eval harness>" in post]
        assert "D0OWNER" in digest


def _task_in(phase: str) -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, overlay="acme", short_description="Slack conversations")
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
    )


def _draft(text: str) -> dict[str, object]:
    return {"answer": {"text": text, "thread_ref": "C0DEMOCHAN1/1700000000.000100"}}


class TestAnAnswerDraftIsAskedAsACard(TestCase):
    def test_a_clean_draft_is_quoted_on_a_card_that_recommends_posting_it(self) -> None:
        task = _task_in("answering")

        record_reactive_envelopes(task, _draft("Thanks, alice. The fix ships on Monday."), phase="answering")

        row = DeferredQuestion.objects.get()
        text = assert_a_plain_card(row, "C0DEMOCHAN1", "1700000000")
        assert row.parked_task_id == task.pk
        assert row.evidence["decision"] == "public_post"
        assert "> Thanks, alice. The fix ships on Monday." in text
        assert text.index("*Post it* (recommended)") < text.index("*Do not post*")

    def test_a_draft_that_fails_the_checks_is_withheld_on_its_task(self) -> None:
        task = _task_in("answering")

        record_reactive_envelopes(task, _draft("See #42 and acme_nightly for details."), phase="answering")

        assert not DeferredQuestion.owner_pending().exists()
        row = DeferredQuestion.objects.get()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.parked_task_id == task.pk
        assert row.dedupe_marker == f"answer-draft:{task.pk}"
        audit = DeferredQuestionAudit.objects.get(question=row, action="withheld")
        assert "#42" in audit.note
        assert "acme_nightly" in audit.note

    def test_a_200_word_draft_is_withheld_not_cut_short(self) -> None:
        task = _task_in("answering")

        record_reactive_envelopes(task, _draft(" ".join(["word"] * 200)), phase="answering")

        assert not DeferredQuestion.owner_pending().exists()
        assert "words; at most 120" in DeferredQuestionAudit.objects.get(action="withheld").note

    def test_a_second_pass_over_the_same_task_withholds_once(self) -> None:
        task = _task_in("answering")

        record_reactive_envelopes(task, _draft("See #42."), phase="answering")
        record_reactive_envelopes(task, _draft("See #42."), phase="answering")

        assert DeferredQuestion.objects.count() == 1
        assert DeferredQuestionAudit.objects.filter(action="withheld").count() == 1


def _dispatched_escalation_request(marker: str) -> tuple[Task, EscalationRequest]:
    """A real ``raise_card`` dispatch — the request and its composing Task, past the self-resolve step."""
    ticket = TicketFactory(short_description="Ship the delivery date change")
    facts = EscalationFacts(
        situation_kind=SituationKind.PENDING_PR_STUCK,
        dedupe_marker=marker,
        checked=("The pull request is still owed after 3 attempts.",),
        blocker="Only you can stop reminders while a pull request is still owed.",
        subject="pending-pr:777",
        ticket=ticket,
    )
    raise_card(facts, decision=AdminDecision.IRREVERSIBLE, private_context={"quoted_text": "feat: the thing"})
    request = EscalationRequest.objects.get(dedupe_marker=marker)
    task = request.task
    assert task is not None
    return task, request


class TestAnEscalationCardIsRecordedFromTheComposedText(TestCase):
    """(a): the composer's returned sentinel text appears verbatim in the recorded owner card."""

    def test_the_sentinel_composed_text_appears_verbatim_in_the_recorded_row(self) -> None:
        task, request = _dispatched_escalation_request("pending-pr-stuck:777")

        record_reactive_envelopes(
            task,
            {
                "escalation_card": {
                    "question": "Is it fine to keep retrying this one?",
                    "why": "A sentinel reason for this test.",
                }
            },
            phase="escalation_composing",
        )

        row = DeferredQuestion.objects.get(dedupe_marker=request.dedupe_marker)
        assert row.question == "Is it fine to keep retrying this one?"
        assert row.evidence["why"] == "A sentinel reason for this test."
        assert row.evidence["decision"] == "irreversible"
        assert row.evidence["quoted"] == "feat: the thing"
        request.refresh_from_db()
        assert request.status == EscalationRequest.Status.RECORDED

    def test_a_rejected_composition_bumps_attempts_and_records_no_card(self) -> None:
        task, request = _dispatched_escalation_request("pending-pr-stuck:778")

        record_reactive_envelopes(
            task,
            {
                "escalation_card": {
                    "question": "Is this about src/teatree/core/escalation/raise_card.py?",
                    "why": "A reason the owner can read.",
                }
            },
            phase="escalation_composing",
        )

        assert not DeferredQuestion.objects.filter(dedupe_marker=request.dedupe_marker).exists()
        request.refresh_from_db()
        assert request.attempts == 1
        assert request.last_error
        assert request.status == EscalationRequest.Status.PENDING

    def test_a_composer_that_returns_no_question_counts_as_an_attempt(self) -> None:
        task, request = _dispatched_escalation_request("pending-pr-stuck:780")

        record_reactive_envelopes(
            task, {"escalation_card": {"question": "  ", "why": "W."}}, phase="escalation_composing"
        )

        request.refresh_from_db()
        assert request.attempts == 1
        assert request.last_error == "the composer returned no question"
        assert request.last_attempt_at is not None
        assert not DeferredQuestion.objects.filter(dedupe_marker=request.dedupe_marker).exists()

    def _assert_unreadable_stored_data_is_counted(self, marker: str, **stored: str) -> None:
        task, request = _dispatched_escalation_request(marker)
        EscalationRequest.objects.filter(pk=request.pk).update(**stored)

        record_reactive_envelopes(
            task,
            {"escalation_card": {"question": "Is it fine to keep retrying this one?", "why": "W."}},
            phase="escalation_composing",
        )

        request.refresh_from_db()
        assert request.attempts == 1
        assert request.last_error
        assert request.status == EscalationRequest.Status.PENDING
        assert not DeferredQuestion.objects.filter(dedupe_marker=request.dedupe_marker).exists()

    def test_a_stored_situation_this_build_does_not_know_counts_an_attempt(self) -> None:
        self._assert_unreadable_stored_data_is_counted("pending-pr-stuck:781", situation_kind="a-kind-never-built")

    def test_a_stored_decision_this_build_does_not_know_counts_an_attempt(self) -> None:
        self._assert_unreadable_stored_data_is_counted("pending-pr-stuck:782", decision="a-decision-never-built")

    def test_a_non_escalation_phase_records_no_card(self) -> None:
        task, request = _dispatched_escalation_request("pending-pr-stuck:779")
        task.phase = "answering"
        task.save(update_fields=["phase"])

        record_reactive_envelopes(task, {"escalation_card": {"question": "Q?", "why": "W."}}, phase="answering")

        assert not DeferredQuestion.objects.filter(dedupe_marker=request.dedupe_marker).exists()


class TestATriageBatchIsRecordedForChecking(TestCase):
    def test_each_suggestion_is_pending_without_an_owner_card(self) -> None:
        task = _task_in("triage_assessing")
        recommendations = [
            {"issue_url": "https://git.acme.example/widgets/issues/1", "verdict": "close", "rationale": "dupe"},
            {"issue_url": "https://git.acme.example/widgets/issues/2", "verdict": "keep", "rationale": "valid"},
        ]

        record_reactive_envelopes(task, {"triage_recommendations": recommendations}, phase="triage_assessing")

        assert not DeferredQuestion.owner_pending().exists()
        assert set(
            PendingTriageRecommendation.objects.filter(status=PendingTriageRecommendation.Status.PENDING).values_list(
                "issue_url", flat=True
            )
        ) == {
            "https://git.acme.example/widgets/issues/1",
            "https://git.acme.example/widgets/issues/2",
        }


class TestTheDecisionModelReadsEachTriagedIssueAsTheBriefListedIt(TestCase):
    def test_his_own_issues_are_read_beside_the_runs_verdict_and_a_colleagues_never_is(self) -> None:
        register_owner_aliases("acme")
        login, export = "https://gitlab.com/acme/widgets/-/issues/1", "https://gitlab.com/acme/widgets/-/issues/3"
        colleague = "https://gitlab.com/company/widgets/-/issues/2"
        task = _task_in("triage_assessing")
        task.execution_reason = (
            f"ASK-GATE\nISSUES:\n- {login} | Flaky login | bug\n- {colleague} | Old page | \n- {export} | Export | perf"
        )
        task.save(update_fields=["execution_reason"])
        recommendations = [
            {"issue_url": login, "verdict": "keep", "rationale": "still broken on main"},
            {"issue_url": colleague, "verdict": "close", "rationale": "the page is gone"},
            {"issue_url": export, "verdict": "needs_info", "rationale": "which export is slow"},
        ]

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            record_reactive_envelopes(task, {"triage_recommendations": recommendations}, phase="triage_assessing")

        assert [body["state"] for body in model.bodies] == [
            f"A backlog ticket and what is known about it:\n{login} | Flaky login | bug",
            f"A backlog ticket and what is known about it:\n{export} | Export | perf",
        ]
        assert [(row["kind"], row["llm_choice"], row["used"]) for row in recorded_rows()] == [
            ("backlog_triage", 1, "llm"),
            ("backlog_triage", 3, "llm"),
        ]


_CHANNEL = "D-owner"
_ADMIN = "U1"
_WORK_URL = "https://github.com/souliane/teatree/issues/4084"
_NINE_LINES = "\n".join(f"line {number}" for number in range(1, 10))


def _read_as(rule: int) -> str:
    return f"Read as: standing rule {rule}, asked on its card: always or just this once. Nothing is done before."


@dataclass
class _Backend:
    replies: list[tuple[str, str, str]] = field(default_factory=list)
    ok: bool = True

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        self.replies.append((channel, ts, text))
        return {"ok": self.ok, "ts": "9.9"}


def _reading(kind: str, *, sure: bool = True) -> dict[str, object]:
    return {"kind": kind, "horizon": "now", "why": "they said so", "sure": sure}


class _CoordinatorReplyCase(TestCase):
    phase = "coordinating"

    def setUp(self) -> None:
        self.backend = _Backend()
        patcher = mock.patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend)
        patcher.start()
        self.addCleanup(patcher.stop)
        data = tempfile.TemporaryDirectory(prefix="t3-reply-", dir="/tmp")
        self.addCleanup(data.cleanup)
        data_dir = mock.patch("teatree.paths.DATA_DIR", Path(data.name))
        data_dir.start()
        self.addCleanup(data_dir.stop)
        self.work = Ticket.objects.create(overlay="t3-teatree", issue_url=_WORK_URL, short_description="Fix rounding")

    def task_for(self, question: str) -> Task:
        ticket = Ticket.objects.create(
            issue_url=slack_conversation_anchor(channel=_CHANNEL, slack_ts="1.0"),
            overlay="t3-teatree",
            short_description="the thread",
            extra={
                "slack_answer": {"channel": _CHANNEL, "slack_ts": "1.0", "question": question, "asker_level": "admin"}
            },
        )
        ThreadBinding.bind(ticket=ticket, channel=_CHANNEL, thread_ts="1.0")
        session = Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id=self.phase)
        return Task.objects.create(
            ticket=ticket, session=session, phase=self.phase, slack_origin=asker_stamp(AskerLevel.ADMIN, _ADMIN)
        )

    def reply(self, task: Task, **envelope: object) -> str:
        text = str(envelope.pop("text", "Done."))
        result = {"answer": {"text": text, **envelope}}
        record_reactive_envelopes(task, result, phase=self.phase)
        return self.backend.replies[-1][2]


class TestACoordinatorReplyKeepsTheLengthContract(_CoordinatorReplyCase):
    def test_a_nine_line_answer_is_posted_as_its_first_lines_and_a_pointer_that_keep_the_contract(self) -> None:
        posted = self.reply(self.task_for("status?"), text=_NINE_LINES)
        lines = posted.splitlines()

        assert lines[:7] == _NINE_LINES.splitlines()[:7]
        assert len(lines) == 8
        assert lines[7].startswith("Full text: ")
        assert Path(lines[7].removeprefix("Full text: ")).read_text(encoding="utf-8") == _NINE_LINES
        assert check(posted) == []

    def test_an_answer_that_keeps_the_contract_is_posted_as_written(self) -> None:
        assert self.reply(self.task_for("status?"), text="line 1\nline 2") == "line 1\nline 2"

    def test_an_answering_phase_reply_is_never_cut(self) -> None:
        self.phase = "answering"

        assert self.reply(self.task_for("status?"), text=_NINE_LINES) == _NINE_LINES


class TestAStandingRuleReadingCapturesOneDirective(_CoordinatorReplyCase):
    WORDS = "factory: from now on never merge on Fridays"

    def test_it_captures_exactly_one_never_admitted_directive_and_says_so_in_one_line(self) -> None:
        task = self.task_for(self.WORDS)

        posted = self.reply(task, reading=_reading("standing_rule"))
        self.reply(task, reading=_reading("standing_rule"))

        directive = Directive.objects.get()
        assert directive.raw_text == self.WORDS
        assert directive.state == Directive.State.CAPTURED
        assert directive.taint != Provenance.OWNER
        assert posted.splitlines()[-1] == _read_as(directive.pk)

    def test_a_standing_reading_of_words_without_the_factory_marker_captures_nothing(self) -> None:
        posted = self.reply(self.task_for("remove the autonomy setting now"), reading=_reading("standing_rule"))

        assert not Directive.objects.exists()
        assert "standing rule" not in posted

    def test_the_drop_the_reading_line_offers_is_one_code_performs_on_the_rule_it_numbers(self) -> None:
        task = self.task_for(self.WORDS)
        line = self.reply(task, reading=_reading("standing_rule")).splitlines()[-1]
        rule = Directive.objects.get()
        # The answering phase keeps the whole action table; a coordinating task runs message_peer alone.
        later = Task.objects.create(ticket=task.ticket, session=task.session, phase="answering")

        receipts = run_coordinator_actions(later, [{"kind": "drop_pending_rule", "rule": str(rule.pk)}])

        assert line == _read_as(rule.pk)
        assert receipts == [f"Dropped rule {rule.pk}; it was never admitted."]
        rule.refresh_from_db()
        assert rule.state == Directive.State.REJECTED

    def test_the_reading_line_is_kept_after_the_cut_and_the_whole_post_keeps_the_contract(self) -> None:
        posted = self.reply(self.task_for(self.WORDS), text=_NINE_LINES, reading=_reading("standing_rule"))
        lines = posted.splitlines()

        assert lines[-2].startswith("Full text: ")
        assert lines[-1] == _read_as(Directive.objects.get().pk)
        assert check(posted) == []

    def test_eight_lines_and_the_reading_line_are_cut_so_the_post_keeps_the_contract(self) -> None:
        eight = "\n".join(_NINE_LINES.splitlines()[:8])

        posted = self.reply(self.task_for(self.WORDS), text=eight, reading=_reading("standing_rule"))

        assert posted.splitlines()[-1] == _read_as(Directive.objects.get().pk)
        assert check(posted) == []

    def test_a_plain_question_posts_no_reading_line_and_captures_nothing(self) -> None:
        posted = self.reply(self.task_for("what is running?"), reading=_reading("question"))

        assert posted == "Done."
        assert not Directive.objects.exists()

    def test_a_one_off_order_captures_nothing(self) -> None:
        self.reply(self.task_for("for now, wait"), reading=_reading("one_off"))

        assert not Directive.objects.exists()


class TestTheAdminOverrulesAReading(_CoordinatorReplyCase):
    WORDS = "factory: from now on never merge on Fridays"

    def answered(self, question: str, reading: dict[str, object]) -> Task:
        task = self.task_for(question)
        result = {"answer": {"text": "Done.", "reading": reading}}
        TaskAttempt.objects.create(task=task, exit_code=0, result=result)
        record_reactive_envelopes(task, result, phase=self.phase)
        return task

    def then(
        self, earlier: Task, words: str, reading: dict[str, object], thread: str = "1.0", sender: str = _ADMIN
    ) -> tuple[Task, str]:
        later = Task.objects.create(
            ticket=earlier.ticket,
            session=earlier.session,
            phase=self.phase,
            slack_origin={
                "channel": _CHANNEL,
                "slack_ts": thread,
                "question": words,
                **asker_stamp(AskerLevel.ADMIN, sender),
            },
            owns_phase_slot=False,
        )
        return later, self.reply(later, reading=reading)

    def overrules(self, task: Task) -> list[object]:
        task.ticket.refresh_from_db()
        return task.ticket.extra.get("reading_overrules", [])

    def test_standing_turns_the_earlier_order_into_one_captured_rule_of_his_earlier_words(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))

        later, posted = self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True})

        rule = Directive.objects.get()
        assert rule.raw_text == self.WORDS
        assert rule.state == Directive.State.CAPTURED
        assert posted.splitlines()[-1] == _read_as(rule.pk)
        assert self.overrules(earlier) == [{"turn": earlier.pk, "overruled_by": later.pk, **_reading("standing_rule")}]

    def test_the_earlier_attempt_keeps_the_reading_it_recorded(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))

        self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True})

        assert TaskAttempt.objects.get(task=earlier).result["answer"]["reading"] == _reading("one_off")

    def test_one_off_drops_the_rule_the_earlier_reading_captured_and_says_so(self) -> None:
        earlier = self.answered(self.WORDS, _reading("standing_rule"))
        rule = Directive.objects.get()

        later, posted = self.then(earlier, "one-off", {**_reading("one_off"), "overrules": True})

        rule.refresh_from_db()
        assert rule.state == Directive.State.REJECTED
        assert (
            posted.splitlines()[-1] == f"Read again as a one-off order: dropped rule {rule.pk}, it was never admitted."
        )
        assert self.overrules(earlier) == [{"turn": earlier.pk, "overruled_by": later.pk, **_reading("one_off")}]
        assert Directive.objects.count() == 1

    def test_an_overrule_that_is_not_sure_changes_nothing(self) -> None:
        earlier = self.answered(self.WORDS, _reading("standing_rule"))

        self.then(earlier, "one-off?", {**_reading("one_off", sure=False), "overrules": True})
        self.then(earlier, "one-off", {"kind": "one_off", "overrules": True})

        assert Directive.objects.get().state == Directive.State.CAPTURED
        assert self.overrules(earlier) == []

    def test_an_overrule_to_any_other_kind_changes_nothing(self) -> None:
        earlier = self.answered(self.WORDS, _reading("standing_rule"))

        for kind in ("question", "batch", "unclear"):
            self.then(earlier, "hmm", {**_reading(kind), "overrules": True})

        assert Directive.objects.get().state == Directive.State.CAPTURED
        assert self.overrules(earlier) == []

    def test_a_standing_reading_that_is_not_sure_captures_nothing(self) -> None:
        posted = self.reply(self.task_for(self.WORDS), reading=_reading("standing_rule", sure=False))

        assert posted == "Done."
        assert not Directive.objects.exists()

    def test_an_overrule_reads_again_only_the_message_of_its_own_thread(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))
        self.then(earlier, "merge the docs fix", _reading("one_off"), thread="2.0")

        self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True})

        assert Directive.objects.get().raw_text == self.WORDS

    def test_an_overrule_reads_the_earlier_turn_only_when_it_answered_the_same_admin(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))

        _later, posted = self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True}, sender="U2")

        assert posted == "Done."
        assert not Directive.objects.exists()
        assert self.overrules(earlier) == []

    def test_an_overrule_never_reads_a_turn_that_recorded_no_asker(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))
        Task.objects.filter(pk=earlier.pk).update(slack_origin=asker_stamp(AskerLevel.ADMIN))

        _later, posted = self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True})

        assert posted == "Done."
        assert self.overrules(earlier) == []

    def test_a_reading_that_overrules_nothing_reads_its_own_message(self) -> None:
        _later, posted = self.then(self.task_for("hello"), self.WORDS, _reading("standing_rule"))

        assert Directive.objects.get().raw_text == self.WORDS
        assert posted.splitlines()[-1] == _read_as(Directive.objects.get().pk)

    def test_an_overrule_with_no_earlier_turn_changes_nothing(self) -> None:
        posted = self.reply(self.task_for("standing"), reading={**_reading("standing_rule"), "overrules": True})

        assert posted == "Done."
        assert not Directive.objects.exists()

    def test_a_colleagues_turn_in_the_admins_thread_neither_drops_his_rule_nor_audits_an_overrule(self) -> None:
        earlier = self.answered(self.WORDS, _reading("standing_rule"))
        colleague = Task.objects.create(
            ticket=earlier.ticket,
            session=earlier.session,
            phase=self.phase,
            slack_origin={"channel": _CHANNEL, "slack_ts": "1.0", "question": "one-off", "asker_level": "colleague"},
            owns_phase_slot=False,
        )

        deliver_answer(
            colleague, {"answer": {"text": "Done.", "reading": {**_reading("one_off"), "overrules": True}}}, phase=""
        )

        assert Directive.objects.get().state == Directive.State.CAPTURED
        assert self.overrules(earlier) == []

    def test_an_overrule_never_reads_a_colleagues_earlier_turn_as_his_words(self) -> None:
        seed = self.task_for("hello")
        colleague = Task.objects.create(
            ticket=seed.ticket,
            session=seed.session,
            phase=self.phase,
            slack_origin={"channel": _CHANNEL, "slack_ts": "1.0", "question": self.WORDS, "asker_level": "colleague"},
            owns_phase_slot=False,
        )

        _later, posted = self.then(colleague, "standing", {**_reading("standing_rule"), "overrules": True})

        assert posted == "Done."
        assert not Directive.objects.exists()
        assert self.overrules(colleague) == []

    def test_a_colleagues_standing_reading_captures_no_rule(self) -> None:
        colleague = self.task_for(self.WORDS)
        colleague.merge_slack_origin(asker_level="colleague")

        deliver_answer(colleague, {"answer": {"text": "Done.", "reading": _reading("standing_rule")}}, phase="")

        assert not Directive.objects.exists()

    def test_the_turn_end_and_the_final_record_audit_one_overrule(self) -> None:
        earlier = self.answered(self.WORDS, _reading("one_off"))
        later, _posted = self.then(earlier, "standing", {**_reading("standing_rule"), "overrules": True})

        deliver_answer(
            later, {"answer": {"text": "Done.", "reading": {**_reading("standing_rule"), "overrules": True}}}, phase=""
        )

        assert len(self.overrules(earlier)) == 1


class TestANoReplyTurnPostsNothing(_CoordinatorReplyCase):
    def test_no_reply_posts_nothing_and_captures_no_rule(self) -> None:
        task = self.task_for("from now on never merge on Fridays")
        answer = {"no_reply": "a colleague's aside; nothing to add", "reading": _reading("standing_rule")}

        record_reactive_envelopes(task, {"answer": answer}, phase=self.phase)

        assert self.backend.replies == []
        assert not Directive.objects.exists()


class TestADoubtfulReadingRunsNoAction(_CoordinatorReplyCase):
    phase = "answering"

    def run_bind(self, task: Task, reading: dict[str, object] | None) -> None:
        answer: dict[str, object] = {"text": "Done."}
        if reading is not None:
            answer["reading"] = reading
        record_reactive_envelopes(
            task, {"answer": answer, "actions": [{"kind": "bind_thread", "ticket": _WORK_URL}]}, phase="answering"
        )

    def bound_to(self) -> int:
        return ThreadBinding.objects.get(channel=_CHANNEL, thread_ts="1.0").ticket_id

    def test_an_unclear_reading_runs_zero_actions(self) -> None:
        task = self.task_for(f"please move this thread to {_WORK_URL}")

        self.run_bind(task, _reading("unclear"))

        assert self.bound_to() == task.ticket_id

    def test_an_unsure_reading_runs_zero_actions(self) -> None:
        task = self.task_for(f"please move this thread to {_WORK_URL}")

        self.run_bind(task, _reading("one_off", sure=False))

        assert self.bound_to() == task.ticket_id

    def test_a_sure_reading_still_runs_the_action(self) -> None:
        task = self.task_for(f"please move this thread to {_WORK_URL}")

        self.run_bind(task, _reading("one_off"))

        assert self.bound_to() == self.work.pk

    def test_a_reading_left_out_still_runs_the_action(self) -> None:
        task = self.task_for(f"please move this thread to {_WORK_URL}")

        self.run_bind(task, None)

        assert self.bound_to() == self.work.pk


class TestAConfirmedCoordinatorReplyIsClaimed(_CoordinatorReplyCase):
    def test_one_slack_dm_claim_is_recorded_for_the_posted_reply(self) -> None:
        self.reply(self.task_for("status?"))

        claim = OutboundClaim.objects.get(idempotency_key=f"coordinator-reply:{_CHANNEL}:9.9")
        assert claim.kind == OutboundClaim.Kind.SLACK_DM
        assert claim.extra["channel"] == _CHANNEL
        assert claim.extra["ts"] == "9.9"

    def test_a_post_slack_did_not_confirm_records_no_claim(self) -> None:
        self.backend.ok = False

        self.reply(self.task_for("status?"))

        assert not OutboundClaim.objects.exists()

    def test_an_answering_phase_reply_is_not_a_coordinator_reply(self) -> None:
        self.phase = "answering"

        self.reply(self.task_for("status?"))

        assert not OutboundClaim.objects.filter(idempotency_key__startswith="coordinator-reply:").exists()


class TestAnOpenItemWithoutARowIsFiledOnTheLedger(TestCase):
    def _task(self) -> Task:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket, agent_id="coordinating")
        return Task.objects.create(ticket=ticket, session=session, phase="coordinating")

    def test_the_ledger_names_the_row_and_the_session_todo_list_is_left_alone(self) -> None:
        task = self._task()
        result = {"summary": "x", "open_items": [{"what": "chase the review"}, {"what": "file it", "id": "TODO-7"}]}
        raised: list[str] = []

        def raise_item(of: Task, what: str) -> str:
            raised.append(what)
            return f"ask:{len(raised)}"

        with mock.patch.dict(gate_registry._REGISTRY):
            gate_registry.register_resolver(gate_registry.RAISE_OPEN_ITEM, raise_item)
            record_reactive_envelopes(task, result, phase="coordinating")

        assert raised == ["chase the review"]
        assert result["open_items"] == [
            {"what": "chase the review", "id": "ask:1"},
            {"what": "file it", "id": "TODO-7"},
        ]
        assert not SessionTodo.objects.exists()

    def test_with_no_ledger_installed_the_item_stays_unowned_and_no_session_todo_is_written(self) -> None:
        task = self._task()
        result = {"summary": "x", "open_items": [{"what": "chase the review"}]}

        with mock.patch.dict(gate_registry._REGISTRY):
            gate_registry._REGISTRY.pop((gate_registry.RESOLVER, gate_registry.RAISE_OPEN_ITEM), None)
            record_reactive_envelopes(task, result, phase="coordinating")

        assert result["open_items"] == [{"what": "chase the review"}]
        assert not SessionTodo.objects.exists()
