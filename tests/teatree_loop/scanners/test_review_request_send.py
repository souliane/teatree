"""The followup flow sends the review request the triage ladder finds owed.

Driven through ``jobs_for_domain(Domain.FOLLOWUP, …)`` with the sanctioned
``review_request_post`` command running for real. Only the forge, the Slack
transport, the review channel's history and the review-channel configuration are
replaced, so every gate between the ladder and the post is the live one.
"""

import datetime as dt
import io
import os
import tempfile
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import DraftState
from teatree.core.gates.review_request_guard import GuardTarget
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import (
    DeferredQuestion,
    Loop,
    PullRequest,
    RedMrFixAttempt,
    ReviewRequestPost,
    ReviewVerdict,
    Ticket,
)
from teatree.core.overlay_loader import get_overlay
from teatree.core.pr_message import PrMessage
from teatree.core.review.mr_state_question import AWAITING_COLD_REVIEW, ask_mr_state, ask_owner_to_post, mr_state_marker
from teatree.core.review.mr_text import MrText
from teatree.core.review.mr_text_publish import MR_TEXT_WRITE, MrTextWriter
from teatree.core.review.own_review_hold import HEAD_MOVED, HEAD_UNREADABLE, OWN_REVIEW_HOLDS
from teatree.core.review.review_request_text import render_review_request
from teatree.core.review.self_review_note import MARKER_PREFIX
from teatree.deployment_mode import MODE_SETTING, SLACK_OWNER_DM_ONLY_SETTING
from teatree.loop import followup_dry_run
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.mr_triage_scan import MISSING_REVIEW_OPTIONS, MrTriageScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.review_ask_gate import HOLD_NOTE_TAKE_OVER, TEXT_REFUSED_KIND
from teatree.loop.scanners.review_request_send import (
    CallCommandReviewRequestPoster,
    ReviewRequestPoster,
    ReviewRequestSendScanner,
)
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.factory_branch import factory_branch_name
from teatree.types import RawAPIDict
from tests._card_options import check_offered_choices
from tests._declared_repos import declaring, entry
from tests._owner_aliases import register_owner_aliases
from tests._owner_channel import answer_on_slack, assert_a_plain_card, owner_card
from tests._send_gate import allow_forge_repos, allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import (
    seed_away_posture,
    seed_forbidding_posture,
    seed_permitting_posture,
)
from tests.teatree_loop.test_scanners import FakeCodeHost

_OVERLAY = "t3-teatree"
_SLUG = "group/repo"
_URL = f"https://gitlab.example.com/{_SLUG}/-/merge_requests/7"
_SCOPE = ("https://gitlab.example.com/group/",)
_HEAD = "7" * 40
_OLD_HEAD = "6" * 40
_NEW_HEAD = "8" * 40
_CHANNEL = "C_REVIEW"
_SENDER = "review_request_send"
_COMMAND = "teatree.core.management.commands.review_request_post"
_POST, _IN_PERSON, _NOT_READY = MISSING_REVIEW_OPTIONS
_ASKED_AT_HEAD = mr_state_marker(_URL, head_sha=_HEAD)


def _mr(iid: int = 7, *, sha: str = _HEAD, title: str = "") -> RawAPIDict:
    title = title or f"fix: thing {iid}"
    return {
        "iid": iid,
        "title": title,
        "description": f"{title}\n\n## What\nThe thing.\n\n## Why\nIt was broken.\n",
        "web_url": f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{iid}",
        "sha": sha,
        "head_pipeline": {"status": "success", "sha": sha},
        "created_at": (timezone.now() - dt.timedelta(days=1)).isoformat(),
    }


@dataclass
class _Forge(FakeCodeHost):
    author: str = ""
    author_error: Exception | None = None
    draft: DraftState = DraftState.NOT_DRAFT
    live_head: str | None = None
    #: Heads the forge answers in turn, the last one standing: a push landing between two reads.
    live_heads: list[str] = field(default_factory=list)
    #: Description writes the forge refuses before it takes one.
    body_write_refusals: int = 0
    #: A title another writer sets just after a description write lands: an edit racing the factory's repair.
    racing_title: str = ""
    idle_days: dict[int, int] = field(default_factory=dict)
    notes: list[RawAPIDict] = field(default_factory=list)

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime:
        _ = slug
        return timezone.now() - dt.timedelta(days=self.idle_days.get(pr_id, 1))

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return self.draft

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        if self.author_error is not None:
            raise self.author_error
        return self.author or self.user

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = slug
        if self.live_heads:
            return self.live_heads.pop(0) if len(self.live_heads) > 1 else self.live_heads[0]
        if self.live_head is not None:
            return self.live_head
        return next((str(pr["sha"]) for pr in self.my_prs if pr["iid"] == pr_id), "")

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return self.notes

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        _ = (repo, pr_iid)
        for note in self.notes:
            if note.get("id") == comment_id:
                note["body"] = body
        return {"id": comment_id}

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        _ = slug
        pr = next((pr for pr in self.my_prs if pr["iid"] == pr_id), None)
        if pr is None:
            return None
        return PrMessage(title=str(pr["title"]), body=str(pr["description"]), url=str(pr["web_url"]))

    def update_pr_title(self, *, pr_url: str, title: str) -> RawAPIDict:
        self._listed(pr_url)["title"] = title
        return {"id": 1}

    def update_pr_body(self, *, pr_url: str, body: str) -> RawAPIDict:
        if self.body_write_refusals:
            self.body_write_refusals -= 1
            return {"error": "the forge refused the edit"}
        self._listed(pr_url)["description"] = body
        if self.racing_title:
            self._listed(pr_url)["title"], self.racing_title = self.racing_title, ""
        return {"id": 1}

    def _listed(self, pr_url: str) -> RawAPIDict:
        return next(pr for pr in self.my_prs if pr["web_url"] == pr_url)


@dataclass(frozen=True)
class _Match:
    pr_url: str
    ts: str
    permalink: str = ""
    author: str = ""


@dataclass(frozen=True)
class _Read:
    ok: bool
    matches: list[_Match]


@dataclass
class _Slack:
    """The review channel: what was posted to it is what a later history read finds."""

    posts: list[tuple[str, str, str]] = field(default_factory=list)
    fail_next: Exception | None = None
    refusal: RawAPIDict | None = None

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = thread_ts
        if self.fail_next is not None:
            failure, self.fail_next = self.fail_next, None
            raise failure
        if self.refusal is not None:
            return self.refusal
        ts = f"{time.time():.6f}"
        self.posts.append((channel, text, ts))
        return {"ok": True, "ts": ts}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example/archives/{channel}/p{ts.replace('.', '')}"

    def read_recent_review_matches(self, spec: object) -> _Read:
        urls = getattr(spec, "pr_urls", [])
        return _Read(
            ok=True,
            matches=[_Match(pr_url=url, ts=ts) for url in urls for _channel, text, ts in self.posts if url in text],
        )


def _ready_ticket(
    *, iid: int = 7, verdict_at: str = _HEAD, verdict: str = "merge_safe", attested: bool = True
) -> Ticket:
    ticket = Ticket.objects.create(overlay=_OVERLAY, state=Ticket.State.PR_OPENED)
    PullRequest.objects.create(ticket=ticket, url=_mr(iid)["web_url"], repo=_SLUG, iid=str(iid))
    if attested:
        ticket.record_anti_vacuity_attestation(_HEAD, "ACs checked against diff", [], no_new_tests=True)
    ReviewVerdict.record(
        pr_id=iid,
        slug=_SLUG,
        reviewed_sha=verdict_at,
        verdict=verdict,
        reviewer_identity="cold-reviewer",
        ticket=ticket,
    )
    return ticket


@contextmanager
def _world(slack: _Slack, forge: _Forge, *, messaging: SlackBotBackend | None = None) -> Generator[Path]:
    """The four replaced edges; everything between them is the live code.

    A real *messaging* backend also keeps the live choice of the token the post and its dedup read use.
    """
    target = GuardTarget(channel_id=_CHANNEL, channel_name="reviews", token="xoxb-bot")
    provider = type("P", (), {"read_recent_review_matches": staticmethod(slack.read_recent_review_matches)})
    with tempfile.TemporaryDirectory() as data_dir, ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"T3_DATA_DIR": data_dir}))
        stack.enter_context(patch("teatree.loop.scanner_factories._allowed_url_prefixes_for_host", return_value=_SCOPE))
        stack.enter_context(patch("teatree.loop.scanners.mr_triage_scan.resolve_guard_target", return_value=target))
        if messaging is None:
            stack.enter_context(patch(f"{_COMMAND}.resolve_guard_target", return_value=target))
        else:
            stack.enter_context(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=messaging))
        stack.enter_context(patch(f"{_COMMAND}.messaging_from_overlay", return_value=messaging or slack))
        stack.enter_context(patch("teatree.core.backend_factory.code_host_from_overlay", return_value=forge))
        stack.enter_context(patch("teatree.core.backend_registry.get_backend_provider", return_value=provider))
        yield Path(data_dir)


def _backend(forge: _Forge, slack: _Slack | None) -> OverlayBackends:
    return OverlayBackends(name=_OVERLAY, hosts=(forge,), messaging=slack, identities=("alice",))


def _followup_pass(forge: _Forge, slack: _Slack) -> list[ScanSignal]:
    """One FOLLOWUP pass, running the review-request sender the domain selected."""
    jobs = jobs_for_domain(Domain.FOLLOWUP, _backend(forge, slack))
    senders = [job.scanner for job in jobs if job.scanner.name == _SENDER]
    assert len(senders) == 1, [job.scanner.name for job in jobs]
    return senders[0].scan()


def _ship_triage_pass(forge: _Forge, slack: _Slack | None) -> list[ScanSignal]:
    """One SHIP pass of the triage surveyor the domain selected."""
    backend = _backend(forge, slack)
    jobs = jobs_for_domain(Domain.SHIP, backend, all_backends=(backend,))
    (triage,) = [job.scanner for job in jobs if job.scanner.name == "mr_triage"]
    return triage.scan()


def _kinds(signals: list[ScanSignal]) -> list[str]:
    return [signal.kind for signal in signals]


def _verdicts(signals: list[ScanSignal]) -> list[tuple[str, str]]:
    return [(signal.kind, signal.payload["reason"]) for signal in signals]


def _mr_state_questions() -> list[str]:
    return list(
        DeferredQuestion.pending().filter(dedupe_marker__startswith="mr-state:").values_list("dedupe_marker", flat=True)
    )


def _pending_question(url: str = _URL) -> DeferredQuestion:
    return DeferredQuestion.pending().get(dedupe_marker__startswith=mr_state_marker(url))


def _answer(text: str) -> None:
    answer_on_slack(_pending_question(), text)


def _admit_followup(*, runs: bool) -> None:
    Loop.objects.set_manual_override(Domain.FOLLOWUP.value, runs=runs, reason="the review-request sender under test")


class _SenderCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        seed_permitting_posture()
        allow_slack_channels(_CHANNEL)
        register_owner_aliases(*["alice"])
        self.forge = _Forge(user="alice", my_prs=[_mr()])
        self.slack = _Slack()

    def _scanner(self, poster: ReviewRequestPoster | None = None) -> ReviewRequestSendScanner:
        triage = MrTriageScanner(host=self.forge, overlay_name=_OVERLAY, allowed_url_prefixes=_SCOPE)
        if poster is None:
            return ReviewRequestSendScanner(triage=triage)
        return ReviewRequestSendScanner(triage=triage, poster=poster)


class TestAnEligibleMrGetsExactlyOneRequest(_SenderCase):
    def test_one_pass_posts_one_request_and_records_it(self) -> None:
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert [(channel, _URL in text) for channel, text, _ts in self.slack.posts] == [(_CHANNEL, True)]
        rows = list(ReviewRequestPost.objects.filter(mr_url=_URL))
        assert [(row.slack_thread_ts, row.overlay) for row in rows] == [(self.slack.posts[0][2], _OVERLAY)]
        assert _kinds(signals) == ["review_request.sent"]

    def test_a_second_pass_recognises_the_request_and_posts_nothing(self) -> None:
        _ready_ticket()
        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)
            before = list(ReviewRequestPost.objects.filter(mr_url=_URL).values())

            signals = _followup_pass(self.forge, self.slack)

        assert len(self.slack.posts) == 1
        assert list(ReviewRequestPost.objects.filter(mr_url=_URL).values()) == before
        assert "review_request.sent" not in _kinds(signals)


class TestABotPinnedToItsOwnerAsksInTheOwnersName(_SenderCase):
    def test_a_personal_instance_asks_for_a_backlog_one_in_the_owners_name_with_no_card(self) -> None:
        self._asks_in_the_owners_name({MODE_SETTING: "personal"})

    def test_a_company_instance_whose_bot_is_pinned_to_its_owner_asks_the_same_way(self) -> None:
        self._asks_in_the_owners_name({MODE_SETTING: "company", SLACK_OWNER_DM_ONLY_SETTING: "on"})

    def _asks_in_the_owners_name(self, deployment: dict[str, str]) -> None:
        seed_away_posture("review_request_post")
        env = {**deployment, PERSONAL_ACTIONS_SETTING: "review_request_post"}
        self.forge.idle_days = {7: 40}
        self.forge.my_prs = [_mr()]
        _ready_ticket()
        owners_slack = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-owner", user_id="U_OWNER", dm_channel_id="D_BOT", owner_dm_only=True
        )

        with (
            patch.dict(os.environ, env),
            patch.object(owners_slack._http, "post", return_value={"ok": True, "ts": "1.0"}) as wire,
            patch.object(owners_slack._http, "get", return_value={"ok": True}),
            _world(self.slack, self.forge, messaging=owners_slack),
        ):
            signals = _followup_pass(self.forge, self.slack)

        assert [(c.kwargs["token"], c.kwargs["json"]["channel"]) for c in wire.call_args_list] == [
            ("xoxp-owner", _CHANNEL)
        ]
        assert _URL in wire.call_args.kwargs["json"]["text"]
        assert _verdicts(signals) == [("review_request.sent", "")]
        assert _mr_state_questions() == []


class TestOnlyACurrentColdReviewReleasesTheRequest(_SenderCase):
    def test_a_verdict_at_an_older_head_waits_for_the_review_and_asks_nobody(self) -> None:
        _ready_ticket(verdict_at=_OLD_HEAD)

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert not ReviewRequestPost.objects.filter(mr_url=_URL).exists()
        assert _verdicts(signals) == [("review_request.send_deferred", AWAITING_COLD_REVIEW)]
        assert _mr_state_questions() == []

    def test_a_hold_at_the_head_sends_nothing(self) -> None:
        _ready_ticket(verdict="hold")

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert not ReviewRequestPost.objects.filter(mr_url=_URL).exists()
        assert _verdicts(signals) == [("review_request.send_deferred", OWN_REVIEW_HOLDS)]
        assert signals[0].payload["head_sha"] == _HEAD

    def test_a_hold_landing_retires_the_owner_question_at_that_head(self) -> None:
        self.forge.author = "mallory"
        ticket = _ready_ticket()

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)
            asked_before_the_hold = _mr_state_questions()
            self.forge.author = ""
            ReviewVerdict.record(
                pr_id=7, slug=_SLUG, reviewed_sha=_HEAD, verdict="hold", reviewer_identity="cold", ticket=ticket
            )
            signals = _followup_pass(self.forge, self.slack)

        assert asked_before_the_hold == [_ASKED_AT_HEAD]
        assert _verdicts(signals) == [("review_request.send_deferred", OWN_REVIEW_HOLDS)]
        assert _mr_state_questions() == []

    def test_a_hold_leaves_another_callers_question_open(self) -> None:
        ask_mr_state(mr_url=_URL, reason="its work group is not ready.")
        _ready_ticket(verdict="hold")

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        assert _mr_state_questions() == [mr_state_marker(_URL)]

    def test_a_hold_beside_a_later_pass_from_another_reviewer_is_not_sent(self) -> None:
        ticket = _ready_ticket(verdict="hold")
        ReviewVerdict.objects.filter(ticket=ticket).update(recorded_at=timezone.now() - dt.timedelta(hours=1))
        ReviewVerdict.record(
            pr_id=7,
            slug=_SLUG,
            reviewed_sha=_HEAD,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer-b",
            ticket=ticket,
        )

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", OWN_REVIEW_HOLDS)]
        assert _HEAD[:12] in signals[0].payload["detail"]
        assert _mr_state_questions() == []


class TestAMergeRequestNoTicketOwnsIsSentWithoutOne(_SenderCase):
    """A hook-opened pull request has no ledger row; the owner still gets it reviewed."""

    def setUp(self) -> None:
        super().setUp()
        ReviewVerdict.record(pr_id=7, slug=_SLUG, reviewed_sha=_HEAD, verdict="merge_safe", reviewer_identity="cold")

    def test_it_is_sent_once_and_the_owner_is_not_asked(self) -> None:
        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert [(channel, _URL in text) for channel, text, _ts in self.slack.posts] == [(_CHANNEL, True)]
        assert _kinds(signals) == ["review_request.sent"]
        assert ReviewRequestPost.objects.filter(mr_url=_URL).exists()
        assert _mr_state_questions() == []

    def test_a_refusal_of_the_command_asks_once_per_head_and_names_its_reason(self) -> None:
        self.forge.author = "mallory"

        with _world(self.slack, self.forge):
            first = _followup_pass(self.forge, self.slack)
            _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(first) == [("review_request.send_refused", "foreign_author")]
        assert _mr_state_questions() == [_ASKED_AT_HEAD]

        assert assert_a_plain_card(_pending_question()).splitlines()[1] == f"<{_URL}|fix: thing 7>"

    def test_the_poster_gets_no_ticket_id_for_it_and_the_ticket_pk_for_an_owned_one(self) -> None:
        self.forge.my_prs = [_mr(7), _mr(8)]
        ReviewVerdict.record(pr_id=8, slug=_SLUG, reviewed_sha=_HEAD, verdict="merge_safe", reviewer_identity="cold")
        owner = _ready_ticket(iid=8)
        poster = _AnsweringPoster({"action": "post", "permalink": ""})

        with _world(self.slack, self.forge):
            signals = self._scanner(poster).scan()

        assert _kinds(signals) == ["review_request.sent", "review_request.sent"]
        assert poster.ticket_ids == {_mr(7)["web_url"]: "", _mr(8)["web_url"]: str(owner.pk)}


class TestARefusalTheOwnerCanFixReachesTheOwner(_SenderCase):
    def setUp(self) -> None:
        super().setUp()
        # The repository's own CI checks titles, so the declared title rule grades its merge requests.
        self.enterContext(declaring([entry("review-request-repo", _SLUG, enforces_mr_metadata=True)]))

    def test_a_missing_anti_vacuity_attestation_holds_nothing_and_queues_the_attesting_review(self) -> None:
        ticket = _ready_ticket(attested=False)

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _kinds(signals) == ["review_request.sent"]
        assert len(self.slack.posts) == 1
        assert _mr_state_questions() == []
        assert ticket.tasks.filter(phase="reviewing", execution_reason__contains=_HEAD).count() == 1

    def test_a_refusal_put_to_the_owner_is_a_public_post_card_that_names_no_internal_state(self) -> None:
        self.forge.author = "a-colleague"
        _ready_ticket()

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        question = _pending_question()
        assert question.evidence["decision"] == "public_post"
        text = assert_a_plain_card(question, "foreign_author", _HEAD[:12], "request_review", "[head")
        assert f"<{_URL}|this pull request>" in text
        assert text.index(f"*{_POST}* (recommended)") < text.index(f"*{_IN_PERSON}*") < text.index(f"*{_NOT_READY}*")

    def test_a_send_retires_the_owner_question_it_answers(self) -> None:
        ask_mr_state(mr_url=_URL, reason="it was not sendable before.")
        _ready_ticket()

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        assert len(self.slack.posts) == 1
        assert _mr_state_questions() == []
        assert DeferredQuestion.objects.get(dedupe_marker=mr_state_marker(_URL)).dismissed_at is not None

    def test_an_invalid_title_the_factory_cannot_rewrite_goes_to_the_fix_agent_and_asks_nobody(self) -> None:
        self.forge.my_prs = [_mr(title="thing without a type")]
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert [(signal.kind, signal.payload["fix_kind"], signal.payload["head_sha"]) for signal in signals] == [
            (TEXT_REFUSED_KIND, RedMrFixAttempt.Kind.TEXT_CHECK, _HEAD)
        ]
        assert _mr_state_questions() == []
        assert self.forge.my_prs[0]["title"] == "thing without a type"

    def test_a_title_the_owner_can_read_is_quoted_on_the_card(self) -> None:
        self.forge.my_prs = [_mr(title="thing without a type")]
        self.forge.author = "mallory"
        _ready_ticket()

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        assert "> thing without a type" in assert_a_plain_card(_pending_question())

    def test_a_title_carrying_an_issue_number_is_named_and_quoted_as_written(self) -> None:
        self.forge.my_prs = [_mr(title="thing without a type (#42)")]
        self.forge.author = "mallory"
        _ready_ticket()

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        text = assert_a_plain_card(_pending_question())
        assert text.splitlines()[1] == f"<{_URL}|thing without a type (#42)>"
        assert "> thing without a type (#42)" in text

    def test_a_refusal_the_cap_keeps_from_the_owner_says_it_did_not_ask(self) -> None:
        for other in (1, 2):
            ask_mr_state(
                mr_url=_mr(other)["web_url"],
                reason="another merge request waits on the owner.",
                owner=owner_card(AdminDecision.PUBLIC_POST, "The review request was refused."),
            )
        self.forge.author = "a-colleague"
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _verdicts(signals) == [("review_request.send_refused", "foreign_author")]
        assert signals[0].payload["asked"] is False
        assert "not asked" in signals[0].summary


class TestTheRequestScreensTheWordsItPosts(_SenderCase):
    def test_a_description_naming_the_merge_request_it_follows_still_gets_its_request_with_none_of_it(self) -> None:
        mr = _mr()
        note = "Follow-up of !6, for the points of its review."
        mr["description"] = f"{mr['title']}\n\n## What\n{note}\n\n## Why\nIt was broken.\n"
        self.forge.my_prs = [mr]
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _kinds(signals) == ["review_request.sent"]
        assert [text for _channel, text, _ts in self.slack.posts] == [
            render_review_request(str(mr["title"]), _URL, overlay=_OVERLAY)
        ]
        assert self.forge.my_prs[0]["description"] == mr["description"]

    def test_a_title_that_defers_work_is_still_refused_and_goes_to_the_fix_agent(self) -> None:
        self.forge.my_prs = [_mr(title="fix: thing 7, the rest comes later")]
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert [(signal.kind, "defers work" in signal.payload["refusal"]) for signal in signals] == [
            (TEXT_REFUSED_KIND, True)
        ]


class TestAnOutcomeTheSenderCannotRetryReachesTheOwner(_SenderCase):
    """A permanent refusal asks the owner; only the known transient outcomes retry quietly."""

    def _one_pass(self, extra: AbstractContextManager[object] | None = None) -> list[ScanSignal]:
        _ready_ticket()
        with _world(self.slack, self.forge), extra or nullcontext():
            return _followup_pass(self.forge, self.slack)

    def _assert_asked(self, signals: list[ScanSignal], reason: str) -> None:
        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_refused", reason)]
        assert signals[0].payload["asked"] is True
        assert _pending_question().dedupe_marker.endswith(f"@{_HEAD[:12]}")

    def test_a_post_the_transport_did_not_land_asks_the_owner(self) -> None:
        self.slack.refusal = {"ok": False, "error": "channel_not_found"}

        self._assert_asked(self._one_pass(), "post_failed")

    def test_a_refusal_of_another_kind_asks_the_generic_question_without_naming_it(self) -> None:
        self.slack.refusal = {"ok": False, "error": "channel_not_found"}

        self._one_pass()

        text = assert_a_plain_card(_pending_question(), "post_failed", "channel_not_found")
        assert f"How should I treat <{_URL}|this pull request>?" in text

    def test_a_colleagues_merge_request_asks_the_owner(self) -> None:
        self.forge.author = "mallory"

        self._assert_asked(self._one_pass(), "foreign_author")

    def test_no_messaging_backend_asks_the_owner(self) -> None:
        signals = self._one_pass(patch(f"{_COMMAND}.messaging_from_overlay", return_value=None))

        self._assert_asked(signals, "no_messaging_backend")

    def test_a_claim_another_pass_holds_is_retried_quietly(self) -> None:
        ReviewRequestPost.objects.create(mr_url=_URL, overlay=_OVERLAY, slack_channel_id=_CHANNEL, slack_thread_ts="")

        signals = self._one_pass()

        assert _verdicts(signals) == [("review_request.send_deferred", "suppress:already_claimed")]
        assert _mr_state_questions() == []

    def test_an_unreadable_channel_is_retried_quietly(self) -> None:
        self._assert_a_guard_suppression_is_quiet("read_failed_failsafe")

    def test_a_request_the_guard_finds_already_posted_is_retried_quietly(self) -> None:
        self._assert_a_guard_suppression_is_quiet("already_posted")

    def _assert_a_guard_suppression_is_quiet(self, reason: str) -> None:
        _ready_ticket()
        poster = _AnsweringPoster({"action": "suppress", "reason": reason})

        with _world(self.slack, self.forge):
            signals = self._scanner(poster).scan()

        assert _verdicts(signals) == [("review_request.send_deferred", f"suppress:{reason}")]
        assert _mr_state_questions() == []

    def test_an_unreadable_author_is_retried_quietly(self) -> None:
        self.forge.author_error = RuntimeError("forge unreachable")

        signals = self._one_pass()

        assert _verdicts(signals) == [("review_request.send_deferred", "refused:authorship_unreadable")]
        assert _mr_state_questions() == []

    def test_an_unreadable_draft_state_is_retried_quietly(self) -> None:
        self.forge.draft = DraftState.UNKNOWN

        signals = self._one_pass()

        assert _verdicts(signals) == [("review_request.send_deferred", "refused:draft_state_unknown")]
        assert _mr_state_questions() == []


@dataclass
class _AnsweringPoster:
    verdict: RawAPIDict
    ticket_ids: dict[str, str] = field(default_factory=dict)

    def post(self, *, mr_url: str, ticket_id: str, head_sha: str) -> RawAPIDict:
        _ = head_sha
        self.ticket_ids[mr_url] = ticket_id
        return self.verdict


@dataclass
class _FailingFirstPoster:
    failing_url: str
    real: CallCommandReviewRequestPoster = field(default_factory=CallCommandReviewRequestPoster)

    def post(self, *, mr_url: str, ticket_id: str, head_sha: str) -> RawAPIDict:
        if mr_url == self.failing_url:
            msg = "the poster broke"
            raise RuntimeError(msg)
        return self.real.post(mr_url=mr_url, ticket_id=ticket_id, head_sha=head_sha)


class TestAFailedSendNeverStrandsTheMr(_SenderCase):
    def test_a_transport_error_is_deferred_and_the_next_pass_sends(self) -> None:
        _ready_ticket()
        self.slack.fail_next = httpx.ConnectError("connection refused")

        with _world(self.slack, self.forge):
            first = _followup_pass(self.forge, self.slack)
            rows_after_failure = ReviewRequestPost.objects.count()
            second = _followup_pass(self.forge, self.slack)

        assert _verdicts(first) == [("review_request.send_deferred", "error:ConnectError")]
        assert rows_after_failure == 0
        assert _kinds(second) == ["review_request.sent"]
        assert list(ReviewRequestPost.objects.values_list("slack_thread_ts", flat=True)) == [self.slack.posts[0][2]]

    def test_an_unposted_claim_is_not_a_request_and_gets_sent(self) -> None:
        _ready_ticket()
        ReviewRequestPost.objects.create(
            mr_url=_URL,
            overlay=_OVERLAY,
            slack_channel_id=_CHANNEL,
            slack_thread_ts="",
            created_at=timezone.now() - dt.timedelta(days=2),
        )

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _kinds(signals) == ["review_request.sent"]
        assert list(ReviewRequestPost.objects.values_list("slack_thread_ts", flat=True)) == [self.slack.posts[0][2]]

    def test_one_merge_request_raising_does_not_stop_the_next(self) -> None:
        self.forge.my_prs = [_mr(1), _mr(2)]
        for iid in (1, 2):
            _ready_ticket(iid=iid)

        with _world(self.slack, self.forge):
            signals = self._scanner(_FailingFirstPoster(_mr(1)["web_url"])).scan()

        assert _verdicts(signals)[0] == ("review_request.send_deferred", "error:RuntimeError")
        assert _kinds(signals)[1] == "review_request.sent"
        assert [_mr(2)["web_url"] in text for _channel, text, _ts in self.slack.posts] == [True]


class TestTheRequestBindsToTheLiveHead(_SenderCase):
    def test_a_stale_listing_is_judged_at_the_live_head_and_waits_for_its_review(self) -> None:
        _ready_ticket()
        self.forge.live_head = _NEW_HEAD

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", AWAITING_COLD_REVIEW)]

    def test_an_unreviewed_stale_listing_arms_the_review_of_the_live_head_only(self) -> None:
        _ready_ticket(verdict_at=_OLD_HEAD)
        self.forge.live_head = _NEW_HEAD
        armed: list[str] = []

        def arm(_dispatcher: AutoReviewTaskDispatcher, **where: object) -> bool:
            armed.append(str(where["head_sha"]))
            return True

        with (
            _world(self.slack, self.forge),
            patch.object(AutoReviewTaskDispatcher, "enqueue", autospec=True, side_effect=arm),
        ):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", AWAITING_COLD_REVIEW)]
        assert armed == [_NEW_HEAD]

    def test_a_direct_request_naming_an_earlier_head_posts_only_once_the_live_head_is_reviewed(self) -> None:
        ticket = _ready_ticket()
        self.forge.live_head = _NEW_HEAD
        direct = CallCommandReviewRequestPoster()

        with _world(self.slack, self.forge):
            waits = direct.post(mr_url=_URL, ticket_id=str(ticket.pk), head_sha=_HEAD)
            ReviewVerdict.record(
                pr_id=7, slug=_SLUG, reviewed_sha=_NEW_HEAD, verdict="merge_safe", reviewer_identity="cold"
            )
            posts = direct.post(mr_url=_URL, ticket_id=str(ticket.pk), head_sha=_HEAD)

        assert (waits["action"], waits["reason"]) == ("refused", AWAITING_COLD_REVIEW)
        assert posts["action"] == "post"
        assert len(self.slack.posts) == 1

    def test_a_push_between_the_judgement_and_the_post_posts_nothing_and_is_retried_at_the_new_head(self) -> None:
        _ready_ticket()
        self.forge.live_heads = [_HEAD, _NEW_HEAD]

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", f"refused:{HEAD_MOVED}")]
        assert not ReviewRequestPost.objects.filter(mr_url=_URL).exists()

        with _world(self.slack, self.forge):
            waiting = _followup_pass(self.forge, self.slack)
            ReviewVerdict.record(
                pr_id=7, slug=_SLUG, reviewed_sha=_NEW_HEAD, verdict="merge_safe", reviewer_identity="cold-reviewer"
            )
            sent = _followup_pass(self.forge, self.slack)

        assert _verdicts(waiting) == [("review_request.send_deferred", AWAITING_COLD_REVIEW)]
        assert _kinds(sent) == ["review_request.sent"]
        assert len(self.slack.posts) == 1

    def test_a_head_that_cannot_be_read_right_before_the_post_posts_nothing_as_head_unreadable(self) -> None:
        _ready_ticket()
        self.forge.live_heads = [_HEAD, HEAD_SHA_UNREADABLE]

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", f"refused:{HEAD_UNREADABLE}")]
        assert not ReviewRequestPost.objects.filter(mr_url=_URL).exists()

    def test_an_unreadable_live_head_is_deferred(self) -> None:
        _ready_ticket()
        self.forge.live_head = HEAD_SHA_UNREADABLE

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", f"refused:{HEAD_UNREADABLE}")]


class TestTheOwnersAnswerBindsToTheHead(_SenderCase):
    def _ask_at_head(self) -> Ticket:
        """A reviewed merge request refused once to the owner at its head: by another author, then by its own."""
        ticket = _ready_ticket()
        author, self.forge.author = self.forge.author, "mallory"
        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)
        self.forge.author = author
        return ticket

    def test_a_refusal_after_the_owner_said_post_asks_nothing_more_at_that_head(self) -> None:
        self.forge.author = "mallory"
        self._ask_at_head()
        _answer(_POST)

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _verdicts(signals) == [("review_request.send_refused", "foreign_author")]
        assert signals[0].payload["asked"] is False
        assert DeferredQuestion.objects.filter(dedupe_marker=_ASKED_AT_HEAD).count() == 1

    def test_each_emitted_review_request_choice_controls_the_send_at_its_head(self) -> None:
        self._ask_at_head()
        card = DeferredQuestion.objects.get(dedupe_marker=_ASKED_AT_HEAD)

        def check(label: str) -> None:
            _answer(label)
            self.slack.posts.clear()
            with _world(self.slack, self.forge):
                signals = _followup_pass(self.forge, self.slack)

            if label == _POST:
                assert _kinds(signals) == ["review_request.sent"]
                assert len(self.slack.posts) == 1
            elif label in {_NOT_READY, _IN_PERSON}:
                assert self.slack.posts == []
                assert _verdicts(signals) == [("review_request.send_deferred", "owner_declined")]
            else:
                pytest.fail(f"No review request outcome for {label}")
            assert not _mr_state_questions()

        check_offered_choices(card, check)

    def test_a_new_head_reopens_the_decision(self) -> None:
        ticket = self._ask_at_head()
        _answer(_IN_PERSON)
        self.forge.my_prs = [_mr(sha=_NEW_HEAD)]
        ticket.record_anti_vacuity_attestation(_NEW_HEAD, "ACs checked against diff", [], no_new_tests=True)
        ReviewVerdict.record(
            pr_id=7, slug=_SLUG, reviewed_sha=_NEW_HEAD, verdict="merge_safe", reviewer_identity="cold", ticket=ticket
        )

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _kinds(signals) == ["review_request.sent"]
        assert len(self.slack.posts) == 1

    def test_a_post_answer_never_waives_the_missing_cold_review(self) -> None:
        _ready_ticket(verdict_at=_OLD_HEAD)
        with _world(self.slack, self.forge):
            card = ask_owner_to_post(mr_url=_URL, title="fix: thing 7", head_sha=_HEAD, reason=AWAITING_COLD_REVIEW)
        assert card is not None
        _answer(_POST)

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", AWAITING_COLD_REVIEW)]
        assert _mr_state_questions() == []

    def test_a_post_answer_never_overrides_a_hold(self) -> None:
        ticket = self._ask_at_head()
        _answer(_POST)
        ReviewVerdict.record(
            pr_id=7, slug=_SLUG, reviewed_sha=_HEAD, verdict="hold", reviewer_identity="cold", ticket=ticket
        )

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_deferred", OWN_REVIEW_HOLDS)]

    def test_a_question_about_an_old_head_is_replaced_by_one_about_the_new_head(self) -> None:
        self.forge.author = "mallory"
        ticket = self._ask_at_head()
        old = _pending_question()
        self.forge.my_prs = [_mr(sha=_NEW_HEAD)]
        ReviewVerdict.record(
            pr_id=7, slug=_SLUG, reviewed_sha=_NEW_HEAD, verdict="merge_safe", reviewer_identity="cold", ticket=ticket
        )

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        old.refresh_from_db()
        assert old.dismissed_at is not None
        assert _pending_question().dedupe_marker.endswith(f"@{_NEW_HEAD[:12]}")

    def test_another_callers_internal_question_gives_way_to_the_owner_ask(self) -> None:
        """The batch gate's question is the factory's own now, so it can no longer stand in for the owner's."""
        batch_gate_row = ask_mr_state(mr_url=_URL, reason="its work group is not ready.")
        assert batch_gate_row is not None
        self.forge.author = "mallory"
        _ready_ticket()

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert signals[0].payload["asked"] is True
        (owner_row,) = DeferredQuestion.owner_pending()
        assert owner_row.pk != batch_gate_row.pk
        assert owner_row.dedupe_marker == _ASKED_AT_HEAD
        assert owner_row.evidence["decision"] == "public_post"


class TestAnAnswerToTheSurveyorBindsNoSend(_SenderCase):
    """The surveyor's question is internal, so only the owner's answer to the sender's own question binds."""

    def _surveyor_asks_and_it_is_answered(self, answer: str) -> None:
        seed_forbidding_posture()
        with _world(self.slack, self.forge):
            _ship_triage_pass(self.forge, self.slack)
        _answer(answer)
        seed_permitting_posture()

    def test_a_decline_to_the_surveyor_does_not_hold_a_reviewed_send(self) -> None:
        _ready_ticket()
        self._surveyor_asks_and_it_is_answered(_NOT_READY)

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert _kinds(signals) == ["review_request.sent"]

    def test_a_post_answer_to_the_surveyor_asks_the_owner_instead_of_sending(self) -> None:
        _ready_ticket()
        self._surveyor_asks_and_it_is_answered(_POST)
        self.forge.author = "a-colleague"

        with _world(self.slack, self.forge):
            signals = _followup_pass(self.forge, self.slack)

        assert self.slack.posts == []
        assert _verdicts(signals) == [("review_request.send_refused", "foreign_author")]
        assert _pending_question().audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_the_surveyor_asks_nothing_more_at_an_answered_head(self) -> None:
        seed_forbidding_posture()
        with _world(self.slack, self.forge):
            _ship_triage_pass(self.forge, self.slack)
            _answer(_IN_PERSON)
            _ship_triage_pass(self.forge, self.slack)

        assert _mr_state_questions() == []


class TestTheOwnerQuestionLivesWhereTheSenderIsAbsent(_SenderCase):
    """The triage surveyor still asks when no sender can act on its verdict."""

    def _ship_triage_scan(self) -> list[ScanSignal]:
        return _ship_triage_pass(self.forge, self.slack)

    def test_a_permitting_posture_with_followup_running_leaves_the_ask_to_the_sender(self) -> None:
        _admit_followup(runs=True)

        with _world(self.slack, self.forge):
            self._ship_triage_scan()

        assert _mr_state_questions() == []

    def test_a_followup_loop_that_will_not_run_still_asks_the_owner(self) -> None:
        _admit_followup(runs=False)

        with _world(self.slack, self.forge):
            self._ship_triage_scan()

        assert _mr_state_questions() == [_ASKED_AT_HEAD]

    def test_a_forbidding_posture_still_asks_the_owner(self) -> None:
        _admit_followup(runs=True)
        seed_forbidding_posture()

        with _world(self.slack, self.forge):
            self._ship_triage_scan()

        assert _mr_state_questions() == [_ASKED_AT_HEAD]

    def test_no_messaging_backend_still_asks_the_owner(self) -> None:
        _admit_followup(runs=True)

        with _world(self.slack, self.forge):
            _ship_triage_pass(self.forge, None)

        assert _mr_state_questions() == [_ASKED_AT_HEAD]


class TestTheSenderFollowsThePosture(_SenderCase):
    def test_a_forbidding_posture_selects_no_sender(self) -> None:
        seed_forbidding_posture()

        names = {job.scanner.name for job in jobs_for_domain(Domain.FOLLOWUP, _backend(self.forge, self.slack))}

        assert _SENDER not in names


class TestABurstIsBoundedButNeverStranded(_SenderCase):
    def test_three_go_out_a_pass_and_the_fourth_goes_out_next(self) -> None:
        self.forge.my_prs = [_mr(iid) for iid in (1, 2, 3, 4)]
        for iid in (1, 2, 3, 4):
            _ready_ticket(iid=iid)

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)
            first = len(self.slack.posts)
            _followup_pass(self.forge, self.slack)
            second = len(self.slack.posts)
            _followup_pass(self.forge, self.slack)

        assert (first, second, len(self.slack.posts)) == (3, 4, 4)
        assert ReviewRequestPost.objects.count() == 4

    def test_mrs_awaiting_review_do_not_use_up_the_pass(self) -> None:
        self.forge.my_prs = [_mr(iid) for iid in (1, 2, 3, 4)]
        for iid in (1, 2, 3):
            _ready_ticket(iid=iid, verdict_at=_OLD_HEAD)
        _ready_ticket(iid=4)

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        assert [_mr(4)["web_url"] in text for _channel, text, _ts in self.slack.posts] == [True]

    def test_refused_invocations_do_not_use_up_the_pass(self) -> None:
        self.forge.my_prs = [_mr(iid) for iid in (1, 2, 3, 4)]
        for iid in (1, 2, 3):
            _ready_ticket(iid=iid, verdict="hold")
        _ready_ticket(iid=4)

        with _world(self.slack, self.forge):
            _followup_pass(self.forge, self.slack)

        assert [_mr(4)["web_url"] in text for _channel, text, _ts in self.slack.posts] == [True]


class TestAnUnreadableAnswerIsNeverTrusted(_SenderCase):
    def test_a_command_that_prints_no_verdict_is_refused_to_the_owner(self) -> None:
        _ready_ticket()

        def _prose_only(*_args: object, stream: io.StringIO) -> None:
            stream.write("Usage: review_request_post [OPTIONS]\n")
            raise SystemExit(2)

        with (
            _world(self.slack, self.forge),
            patch("teatree.core.machine_output.call_command_streamed", _prose_only),
        ):
            signals = self._scanner().scan()

        assert _verdicts(signals) == [("review_request.send_refused", "unreadable_result")]
        assert self.slack.posts == []

    def test_a_payload_with_no_head_sha_is_deferred(self) -> None:
        _ready_ticket()
        self.forge.my_prs = [_mr(sha="")]

        with _world(self.slack, self.forge):
            signals = self._scanner().scan()

        assert _verdicts(signals) == [("review_request.send_deferred", "head_unreadable")]
        assert self.slack.posts == []


_TITLE_ISSUE = "https://gitlab.example.com/group/repo/-/issues/42"
_TITLE_WITH_ITS_ISSUE = r"^(fix|feat): .+ \(https://\S+\)$"


def _preview(forge: _Forge, slack: _Slack) -> followup_dry_run.FollowupDryRunReport:
    with _world(slack, forge):
        return followup_dry_run.run_followup_dry_run(lambda: jobs_for_domain(Domain.FOLLOWUP, _backend(forge, slack)))


def _would_write(report: followup_dry_run.FollowupDryRunReport) -> list[tuple[str, str, str]]:
    writes = {MR_TEXT_WRITE, HOLD_NOTE_TAKE_OVER}
    return [
        (row.suppressed_action, row.target, row.outcome) for row in report.candidates if row.suppressed_action in writes
    ]


class TestTheFollowupPreviewWritesNothingToTheForge(TransactionTestCase):
    """The preview reports the forge writes the review request would make, and makes none of them."""

    def setUp(self) -> None:
        super().setUp()
        seed_permitting_posture()
        allow_slack_channels(_CHANNEL)
        allow_forge_repos("*")
        register_owner_aliases("alice")
        self.forge = _Forge(user="alice", my_prs=[_mr()])
        self.slack = _Slack()

    def test_a_hold_note_the_clean_review_would_take_over_is_reported_and_left_on_the_forge(self) -> None:
        _ready_ticket()
        held = f"{MARKER_PREFIX} sha={_OLD_HEAD} verdict=hold findings=ab12 -->\nThe code review holds this head."
        self.forge.notes = [{"id": 11, "body": held}]

        report = _preview(self.forge, self.slack)

        assert self.forge.notes == [{"id": 11, "body": held}]
        assert _would_write(report) == [(HOLD_NOTE_TAKE_OVER, _URL, "posted")], report.candidates
        assert (self.slack.posts, report.breach_count) == ([], 0)

    def test_a_title_the_composer_would_rewrite_is_reported_and_left_on_the_forge(self) -> None:
        overlay = get_overlay(_OVERLAY)
        ticket = _ready_ticket()
        branch = factory_branch_name(ticket_number="42", description="fix: thing 7")
        Ticket.objects.filter(pk=ticket.pk).update(
            issue_url=_TITLE_ISSUE, extra={**(ticket.extra or {}), "pr_url_by_branch": {branch: _URL}}
        )
        shape = {
            "mr_title_regex": _TITLE_WITH_ITS_ISSUE,
            "mr_title_template": "{type}: {description} ({issue_url})",
            "mr_title_types": {"fix": "fix", "feat": "feat"},
        }
        built_in = DefaultOverlay()
        with patch("teatree.config.load_config", return_value=SimpleNamespace(raw={"overlays": {_OVERLAY: shape}})):
            built_in.config = DefaultOverlayConfig(overlay_name=_OVERLAY)
        listed = dict(self.forge.my_prs[0])
        would_write: list[object] = []
        publish = MrTextWriter.publish

        def recorded(writer: MrTextWriter, text: MrText, *, retitle: bool, closes: tuple[str, ...] = ()) -> str:
            would_write.append(publish(writer, text, retitle=retitle, closes=closes))
            return str(would_write[-1])

        with (
            declaring([entry("review-request-repo", _SLUG, enforces_mr_metadata=True)]),
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
            patch.object(overlay, "build_pr_title", built_in.build_pr_title),
            patch.object(overlay, "title_regex", lambda: _TITLE_WITH_ITS_ISSUE),
            patch.object(MrTextWriter, "publish", recorded),
        ):
            report = _preview(self.forge, self.slack)

        assert self.forge.my_prs == [listed]
        retitled = f"fix: thing 7 ({_TITLE_ISSUE})"
        assert [isinstance(text, str) and text.startswith(retitled) for text in would_write] == [True], would_write
        assert _would_write(report) == [(MR_TEXT_WRITE, _URL, "posted")], report.candidates
        assert (self.slack.posts, report.breach_count) == ([], 0)


class TestTheFollowupPreviewSendsNothing(TransactionTestCase):
    def test_the_preview_reports_the_owed_request_and_makes_none_of_it(self) -> None:
        seed_permitting_posture()
        allow_slack_channels(_CHANNEL)
        register_owner_aliases(*["alice"])
        forge = _Forge(user="alice", my_prs=[_mr()])
        slack = _Slack()
        _ready_ticket()

        with _world(slack, forge) as data_dir:
            report = followup_dry_run.run_followup_dry_run(
                lambda: jobs_for_domain(Domain.FOLLOWUP, _backend(forge, slack))
            )
            persisted = list(data_dir.rglob("mr_review_messages.json"))

        actions = [(entry.suppressed_action, entry.outcome) for entry in report.candidates if entry.event == "action"]
        assert actions.count(("review_request_post", "posted")) == 1, report.candidates
        assert _SENDER in report.selected_scanners
        assert report.breach_count == 0
        assert report.errors == {}
        assert slack.posts == []
        assert persisted == []
        assert not ReviewRequestPost.objects.exists()
