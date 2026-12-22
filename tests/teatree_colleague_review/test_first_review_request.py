import json
import logging
import os
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.box_probe import write_window_guard
from teatree.colleague_review.first_review_request import POST_ANSWER, FirstReviewAsks, _post_review_request
from teatree.core.answering.appliers import apply_answered
from teatree.core.management.commands.review_request_post import Command
from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.models import DeferredQuestion, PullRequest, ReviewEvidence, ReviewVerdict, Ticket
from teatree.core.review.mr_state_question import mr_state_marker
from teatree.core.review.mr_triage import TriageAction, TriageReason, TriageVerdict
from teatree.core.review.own_review_hold import OWN_REVIEW_HOLDS, OWN_TEXT_UNREPAIRED, TICKET_NOT_REVIEWED
from teatree.core.review.review_request_waits import OWN_WORK_WAITS
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner
from teatree.loop.scanners.review_ask_gate import TEXT_REFUSED_KIND
from teatree.types import RawAPIDict
from tests.factories import our_merge_request_at

_SLUG = "example-group/example-client"
_REVIEWED_HEAD = "c1" * 20
_MR = f"https://gitlab.com/{_SLUG}/-/merge_requests/{{}}"
_OWNER_ONLY = "on_behalf_not_approved"
_FORMERLY_CARDED = ("anti_vacuity_not_attested", "e2e_evidence_pending")
_A_PERSONS_OWN_HOLD = ((7904, "draft_mr"), (7905, "draft_state_unknown"), (7906, "work_group_not_ready"))


type _Answer = dict[str, str] | str | Exception


class _Command:
    def __init__(self, *answers: _Answer) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, object]] = []

    def __call__(self, name: str, *args: str, stdout: StringIO) -> None:
        assert name == "review_request_post"
        self.calls.append(dict(zip(args[::2], args[1::2], strict=True)))
        answer = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        stdout.write(answer if isinstance(answer, str) else json.dumps(answer))
        raise SystemExit(0)


def _ask(asks: FirstReviewAsks, number: int, head: str = "", title: str = "") -> None:
    asks.request(
        url=_MR.format(number), pr={"title": title or f"feat: change {number}", "sha": head or f"head{number}"}
    )


def _questions() -> list[str]:
    return list(DeferredQuestion.objects.order_by("pk").values_list("question", flat=True))


def _answered_at_head(number: int, head: str, answer: str) -> DeferredQuestion:
    """An owner card about the merge request at *head*, as cards were raised answered in Slack."""
    url = _MR.format(number)
    return DeferredQuestion.objects.create(
        question=f"How should I treat <{url}|this pull request>?",
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        dedupe_marker=mr_state_marker(url, head_sha=head),
        evidence={"decision": "public_post", "checked": ["The first review request was refused."], "why": "x"},
        answered_at=timezone.now(),
        answer_text=answer,
        resolved_via=DeferredQuestion.ResolvedVia.SLACK,
    )


def _ticket_of(number: int) -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED)
    PullRequest.objects.create(
        ticket=ticket,
        url=_MR.format(number),
        repo="example-group/example-client",
        iid=str(number),
        overlay="t3-teatree",
    )
    return ticket


def _cold_reviewed(ticket: Ticket) -> None:
    ReviewEvidence.record(
        ticket=ticket,
        kind=ReviewEvidence.Kind.COLD_REVIEW,
        reviewer_identity="reviewer-bob",
        verdict="merge_safe",
        head_sha="c" * 40,
    )


def _scan_ready(overlay: str, merge_requests: dict[str, RawAPIDict]) -> list[ScanSignal]:
    scanner = MrTriageScanner(
        host=MagicMock(),
        overlay_name=overlay,
        identities=("the-owner",),
        allowed_url_prefixes=("https://gitlab.com/example-group/",),
    )
    verdict = TriageVerdict(action=TriageAction.REQUEST_REVIEW, reason=next(iter(TriageReason)))
    with (
        patch.object(MrTriageScanner, "_survey", return_value=SimpleNamespace(merge_requests=merge_requests)),
        patch.object(MrTriageScanner, "_facts"),
        patch("teatree.loop.scanners.mr_triage_scan.triage", return_value=verdict),
    ):
        return scanner.scan()


class TestTheFirstReviewRequestIsPostedByTheFactory(TestCase):
    def setUp(self) -> None:
        settings = SimpleNamespace(user_identity_aliases=["the-owner"])
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.get_effective_settings", return_value=settings)
        )

    def _with(self, *answers: _Answer, voice: bool = True) -> _Command:
        command = _Command(*answers)
        self.enterContext(patch("teatree.colleague_review.first_review_request.call_command", command))
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.colleague_action_allowed", return_value=voice)
        )
        return command

    def test_a_permitted_posture_posts_once_with_the_head_and_asks_nobody(self) -> None:
        command = self._with({"action": "post", "permalink": "https://slack/p1"})

        _ask(FirstReviewAsks("t3-teatree"), 1)

        assert command.calls == [{"--mr-url": _MR.format(1), "--approver": "the-owner", "--head-sha": "head1"}]
        assert _questions() == []

    def test_a_forbidding_posture_posts_nothing_and_asks_nobody(self) -> None:
        command = self._with({"action": "post"}, voice=False)

        _ask(FirstReviewAsks("t3-teatree"), 1)

        assert command.calls == []
        assert _questions() == []

    def test_a_persons_own_hold_raises_no_card_and_posts_on_the_first_tick_it_lifts(self) -> None:
        for number, reason in _A_PERSONS_OWN_HOLD:
            with self.subTest(merge_request=number, reason=reason):
                command = self._with({"action": "refused", "reason": reason}, {"action": "post"})
                asks = FirstReviewAsks("t3-teatree")

                with self.assertNoLogs("teatree.colleague_review.first_review_request", level=logging.WARNING):
                    _ask(asks, number, head="aaaa1111bbbb2222")
                _ask(asks, number, head="aaaa1111bbbb2222")

                assert [call["--head-sha"] for call in command.calls] == ["aaaa1111bbbb2222"] * 2
                assert asks.posted == 1
                assert _questions() == []

    def test_no_refusal_of_the_review_request_raises_a_card(self) -> None:
        for reason in (OWN_REVIEW_HOLDS, TICKET_NOT_REVIEWED, *_FORMERLY_CARDED):
            with self.subTest(reason=reason):
                command = self._with({"action": "refused", "reason": reason})

                for _tick in range(2):
                    _ask(FirstReviewAsks("t3-teatree"), 8788, head="aaaa1111bbbb2222")

                assert len(command.calls) == 2
                assert _questions() == []

    def test_an_unrepaired_text_goes_to_the_fix_agent_with_the_merge_requests_listing(self) -> None:
        self._with({"action": "refused", "reason": OWN_TEXT_UNREPAIRED, "detail": "the title fails the check"})
        listing = {"title": "feat: change 1", "sha": "head1", "author": {"username": "the-owner"}}

        signal = FirstReviewAsks("t3-teatree").request(url=_MR.format(1), pr=listing)

        assert signal is not None
        assert (signal.kind, signal.payload["raw"]) == (TEXT_REFUSED_KIND, listing)

    def test_the_factorys_own_work_waits_quietly(self) -> None:
        for reason in sorted(OWN_WORK_WAITS):
            with self.subTest(reason=reason):
                command = self._with({"action": "refused", "reason": reason})

                with self.assertNoLogs("teatree.colleague_review.first_review_request", level="WARNING"):
                    _ask(FirstReviewAsks("t3-teatree"), 1, head="aaaa1111bbbb2222")

                assert len(command.calls) == 1
                assert _questions() == []

    def test_any_other_refusal_raises_no_card_and_is_warned_for_operators(self) -> None:
        for reason in (_OWNER_ONLY, "head 0123abcd4567 of src/app/x.py failed: why? check ./run.sh! not ready"):
            with self.subTest(reason=reason):
                command = self._with({"action": "refused", "reason": reason})

                with self.assertLogs("teatree.colleague_review.first_review_request", level="WARNING") as logs:
                    for _ in range(2):
                        _ask(FirstReviewAsks("t3-teatree"), 1, head="aaaa1111bbbb2222")

                assert len(command.calls) == 2
                assert _questions() == []
                assert _MR.format(1) in logs.output[0]

    def test_a_declining_owner_answer_at_the_head_holds_the_post_at_that_head_only(self) -> None:
        command = self._with({"action": "post"})
        _answered_at_head(1, "aaaa1111bbbb2222", "It is not ready yet")

        _ask(FirstReviewAsks("t3-teatree"), 1, head="aaaa1111bbbb2222")
        assert command.calls == []
        _ask(FirstReviewAsks("t3-teatree"), 1, head="cccc3333dddd4444")

        assert [call["--head-sha"] for call in command.calls] == ["cccc3333dddd4444"]

    def test_a_post_answer_carrying_the_owners_words_still_posts(self) -> None:
        command = self._with({"action": "post"})
        _answered_at_head(1, "aaaa1111bbbb2222", qualified_answer(POST_ANSWER, "yes please post the review request"))

        _ask(FirstReviewAsks("t3-teatree"), 1, head="aaaa1111bbbb2222")

        assert [call["--head-sha"] for call in command.calls] == ["aaaa1111bbbb2222"]

    def test_a_request_refused_for_a_missing_gate_is_posted_by_the_next_tick_once_the_gate_passes(self) -> None:
        command = self._with(
            {"action": "refused", "reason": TICKET_NOT_REVIEWED},
            {"action": "refused", "reason": OWN_REVIEW_HOLDS},
            {"action": "post", "permalink": "https://slack/p1"},
        )
        ready = {_MR.format(1): {"title": "feat: change 1", "sha": "head1"}}

        for _tick in range(3):
            _scan_ready("t3-teatree", ready)
            assert _questions() == []

        assert [call["--head-sha"] for call in command.calls] == ["head1", "head1", "head1"]

    def test_an_unreadable_answer_warns_and_asks_nobody(self) -> None:
        for case, answer in {
            "no output": "",
            "not json": "Traceback (most recent call last):",
            "no action": "[]",
        }.items():
            with self.subTest(case=case):
                self._with(answer)

                with self.assertLogs("teatree.colleague_review.first_review_request", level="WARNING") as logs:
                    _ask(FirstReviewAsks("t3-teatree"), 1, head="eeee5555ffff6666")

                assert _questions() == []
                assert "no readable answer" in logs.output[0]
                assert _MR.format(1) in logs.output[0]

    def test_at_most_three_are_posted_per_tick_and_a_refusal_does_not_count(self) -> None:
        command = self._with(
            {"action": "refused", "reason": TICKET_NOT_REVIEWED},
            *({"action": "post"} for _ in range(4)),
        )
        asks = FirstReviewAsks("t3-teatree")

        for number in range(1, 6):
            _ask(asks, number)

        assert [call["--mr-url"] for call in command.calls] == [_MR.format(n) for n in (1, 2, 3, 4)]

    def test_a_raising_request_is_warned_with_its_merge_request_and_the_next_one_is_still_asked(self) -> None:
        command = self._with(RuntimeError("the forge read failed"), {"action": "post"})
        ready = {_MR.format(n): {"title": f"feat: change {n}", "sha": f"head{n}"} for n in (1, 2)}

        with self.assertLogs("teatree.colleague_review.first_review_request", level="WARNING") as logs:
            signals = _scan_ready("t3-teatree", ready)

        assert [call["--mr-url"] for call in command.calls] == [_MR.format(1), _MR.format(2)]
        assert len(signals) == 2
        [warning] = [record for record in logs.records if record.levelno == logging.WARNING]
        assert _MR.format(1) in warning.getMessage()
        assert warning.exc_info is not None
        assert _questions() == []


class TestARecordedPostAnswerIsApplied(TestCase):
    """An answered card, Post the review request, on merge request 12: sent once its gates pass, never dropped."""

    def setUp(self) -> None:
        settings = SimpleNamespace(user_identity_aliases=["the-owner"])
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.get_effective_settings", return_value=settings)
        )
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.colleague_action_allowed", return_value=True)
        )
        self.forge = MagicMock()
        self.forge.detail.return_value = {"state": "opened", "sha": "live12head00", "title": "Show the delivery date"}
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.GitLabMergeRequest.for_url", return_value=self.forge)
        )

    def _answered(self, answer: str = "Post the review request") -> DeferredQuestion:
        return _answered_at_head(12, "old12head000", answer)

    def _apply(self, row: DeferredQuestion, *answers: _Answer) -> _Command:
        command = _Command(*answers)
        with patch("teatree.colleague_review.first_review_request.call_command", command):
            apply_answered(question_ids=(row.pk,))
        row.refresh_from_db()
        return command

    def test_the_post_is_sent_at_the_live_head_and_the_answer_marked_applied(self) -> None:
        row = self._answered()

        command = self._apply(row, {"action": "post", "permalink": "https://slack/p1"})

        assert command.calls == [
            {
                "--mr-url": _MR.format(12),
                "--approver": "the-owner",
                "--head-sha": "live12head00",
            }
        ]
        assert row.applied_at is not None

    def test_the_forge_is_read_and_the_request_sent_with_no_write_window_open(self) -> None:
        row = self._answered()
        command = _Command({"action": "post"})

        def read_the_forge() -> dict[str, str]:
            write_window_guard.check("httpx")
            return {"state": "opened", "sha": "live12head00", "title": "Show the delivery date"}

        def post(name: str, *args: str, stdout: StringIO) -> None:
            write_window_guard.check("httpx")
            command(name, *args, stdout=stdout)

        self.forge.detail.side_effect = read_the_forge
        with (
            patch.dict(os.environ, {"FACTORY_WRITE_GUARD": "raise"}),
            patch("teatree.colleague_review.first_review_request.call_command", post),
        ):
            apply_answered(question_ids=(row.pk,))

        row.refresh_from_db()
        assert len(command.calls) == 1
        assert row.applied_at is not None

    def test_a_post_answer_carrying_the_owners_words_sends_the_post(self) -> None:
        row = self._answered(qualified_answer(POST_ANSWER, "yes please post the review request"))

        command = self._apply(row, {"action": "post"})

        assert len(command.calls) == 1
        assert row.applied_at is not None

    def test_a_gate_refusal_leaves_it_unapplied_and_the_next_pass_sends_it(self) -> None:
        row = self._answered()

        refused = self._apply(row, {"action": "refused", "reason": TICKET_NOT_REVIEWED})
        assert row.applied_at is None
        posted = self._apply(row, {"action": "post"})

        assert len(refused.calls) == len(posted.calls) == 1
        assert row.applied_at is not None

    def test_an_answer_without_a_merge_request_link_stays_unapplied(self) -> None:
        row = self._answered()
        row.question = "Which change should I send for review?"
        row.save(update_fields=["question"])

        command = self._apply(row, {"action": "post"})

        assert command.calls == []
        assert row.applied_at is None

    def test_an_unreadable_merge_request_state_stays_unapplied(self) -> None:
        for detail in ({}, {"state": "opened"}):
            with self.subTest(detail=detail):
                row = self._answered()
                self.forge.detail.return_value = detail

                command = self._apply(row, {"action": "post"})

                assert command.calls == []
                assert row.applied_at is None

    def test_a_settled_request_is_marked_applied_and_never_sent_again(self) -> None:
        for reason in ("already_posted", "factory_reviewed_repo", "foreign_author"):
            with self.subTest(reason=reason):
                row = self._answered()

                command = self._apply(row, {"action": "refused", "reason": reason})

                assert len(command.calls) == 1
                assert row.applied_at is not None
                assert self._apply(row, RuntimeError("the settled answer ran twice")).calls == []

    def test_a_non_owner_answer_cannot_send_the_post(self) -> None:
        row = self._answered()
        row.resolved_via = DeferredQuestion.ResolvedVia.AGENT
        row.save(update_fields=["resolved_via"])

        command = self._apply(row, {"action": "post"})

        assert command.calls == []
        assert row.applied_at is None

    def test_a_declining_answer_or_a_finished_merge_request_sends_nothing_and_is_applied(self) -> None:
        declined = self._answered("I will ask in person")
        assert self._apply(declined, {"action": "post"}).calls == []
        assert declined.applied_at is not None

        self.forge.detail.return_value = {"state": "merged", "sha": "live12head00", "title": "Show the delivery date"}
        merged = self._answered()
        assert self._apply(merged, {"action": "post"}).calls == []
        assert merged.applied_at is not None


class TestARealRefusalOfAnUnworkedTicketIsPutToTheOwnerOnce(TestCase):
    def setUp(self) -> None:
        settings = SimpleNamespace(user_identity_aliases=["the-owner"])
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.get_effective_settings", return_value=settings)
        )
        self.enterContext(
            patch("teatree.colleague_review.first_review_request.colleague_action_allowed", return_value=True)
        )

    def test_an_unreviewed_ticket_raises_no_card_and_once_reviewed_its_missing_attestation_holds_nothing(
        self,
    ) -> None:
        ticket = _ticket_of(47)

        with (
            self.assertLogs("teatree.colleague_review.first_review_request", level="INFO") as logs,
            our_merge_request_at(_REVIEWED_HEAD, _MR.format(47)),
            patch("teatree.core.management.commands.review_request_post.resolve_guard_target", return_value=None),
            patch.object(Command, "_draft_dm_fallback", return_value=False),
        ):
            _ask(FirstReviewAsks("t3-teatree"), 47, head=_REVIEWED_HEAD)
            asked_before_the_review = _questions()
            _cold_reviewed(ticket)
            ReviewVerdict.record(
                pr_id=47,
                slug=_SLUG,
                reviewed_sha=_REVIEWED_HEAD,
                verdict="merge_safe",
                reviewer_identity="reviewer-bob",
            )
            _ask(FirstReviewAsks("t3-teatree"), 47, head=_REVIEWED_HEAD)

        refusals = [record.getMessage() for record in logs.records if record.levelno == logging.INFO]
        assert TICKET_NOT_REVIEWED in refusals[0]
        assert "no_review_channel_or_token" in refusals[1]
        assert asked_before_the_review == _questions() == []
        assert ticket.tasks.filter(phase="reviewing", execution_reason__contains=_REVIEWED_HEAD).count() == 1

    def test_an_admins_post_answer_waives_no_review_gate(self) -> None:
        url = _MR.format(8104)
        _ticket_of(8104)
        _answered_at_head(8104, "head1", POST_ANSWER)

        with (
            our_merge_request_at("head1", url),
            patch("teatree.core.management.commands.review_request_post.resolve_guard_target", return_value=None),
            patch.object(Command, "_draft_dm_fallback", return_value=False),
        ):
            outcome = _post_review_request("t3-teatree", url, head="head1")

        assert outcome is not None
        assert (outcome["action"], outcome["reason"]) == ("refused", TICKET_NOT_REVIEWED)


class TestTheTriageScannerHandsAReadyMergeRequestToTheFirstAsk(TestCase):
    def _scan(self, overlay: str) -> tuple[MagicMock, MagicMock]:
        with (
            patch("teatree.loop.scanners.mr_triage_scan.ask_mr_state") as owner_question,
            patch.object(FirstReviewAsks, "request") as first_ask,
        ):
            _scan_ready(overlay, {_MR.format(1): {"title": "feat: one", "sha": "head1"}})
        return owner_question, first_ask

    def test_request_review_goes_to_the_first_ask_not_to_an_owner_question(self) -> None:
        owner_question, first_ask = self._scan("t3-teatree")

        first_ask.assert_called_once_with(url=_MR.format(1), pr={"title": "feat: one", "sha": "head1"})
        owner_question.assert_not_called()

    def test_another_overlay_keeps_the_core_owner_question(self) -> None:
        owner_question, first_ask = self._scan("t3-another")

        owner_question.assert_called_once()
        assert owner_question.call_args.kwargs["mr_url"] == _MR.format(1)
        first_ask.assert_not_called()
