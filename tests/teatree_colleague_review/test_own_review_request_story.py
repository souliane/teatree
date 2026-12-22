# test-path: cross-cutting — drives the SHIP triage (loop.scanners.mr_triage_scan) through the factory's first
# review ask (colleague_review.first_review_request) into the review-request command (core.management); no single
# src/teatree/ mirror dir covers the join.
"""The owner's own merge request is asked for review once the factory's own review of its head is clean.

Driven through SHIP's triage pass under the built-in overlay, so each request goes through ``FirstReviewAsks`` and
the real ``review_request_post`` command; only the forge, the Slack transport and the review channel are replaced.
"""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConfigSetting, DeferredQuestion, RedMrFixAttempt, ReviewRequestPost, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.self_review_note import MARKER_PREFIX, is_hold_note
from teatree.loop.dispatch import dispatch
from teatree.loop.scanners.review_ask_gate import TEXT_REFUSED_KIND
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.factory_branch import factory_branch_name
from tests._declared_repos import declaring, entry
from tests._merge_chain_fixtures import record_plan
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests._owner_aliases import register_owner_aliases
from tests._publication_forge import publishing_to
from tests._send_gate import allow_forge_repos, allow_slack_channels
from tests.factories import clean_review_at
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture
from tests.teatree_core.models.test_ticket_start_record import ADMIN, _persist
from tests.teatree_loop.scanners.test_review_request_send import (
    _CHANNEL,
    _COMMAND,
    _HEAD,
    _OLD_HEAD,
    _SLUG,
    _URL,
    _Forge,
    _mr,
    _ready_ticket,
    _ship_triage_pass,
    _Slack,
    _world,
)

_ISSUE = "https://gitlab.example.com/group/repo/-/issues/42"
_HOLD_NOTE = f"{MARKER_PREFIX} sha={_OLD_HEAD} verdict=hold findings=ab12 -->\nThe code review holds this head."
_TITLE_REGEX = r"^(fix|feat): .+ \(https://\S+\)$"


class _OwnMergeRequestCase(TestCase):
    """The registered overlay of the built-in instance, with the built-in overlay's own first review request."""

    def setUp(self) -> None:
        super().setUp()
        self.overlay = get_overlay(FACTORY_OVERLAY)
        self.enterContext(patch.object(self.overlay, "first_review_requests", DefaultOverlay.first_review_requests))
        seed_permitting_posture()
        allow_slack_channels(_CHANNEL)
        register_owner_aliases("alice")
        self.forge = _Forge(user="alice", my_prs=[_mr()])
        self.enterContext(publishing_to(self.forge))
        self.slack = _Slack()
        self.signals: list[str] = []

    def _tick(self) -> None:
        with _world(self.slack, self.forge):
            self.signals = [signal.summary for signal in _ship_triage_pass(self.forge, self.slack)]

    def _asked(self) -> list[str]:
        marked = DeferredQuestion.objects.filter(dedupe_marker__startswith="mr-state:")
        return list(marked.values_list("question", flat=True))

    def _happened(self) -> tuple[list[str], list[str]]:
        return self.signals, self._asked()


class TestTheRequestFollowsTheFactorysOwnCleanReview(_OwnMergeRequestCase):
    def test_a_clean_review_at_the_head_and_no_hold_posts_it(self) -> None:
        _ready_ticket()

        self._tick()

        assert [_URL in text for _channel, text, _ts in self.slack.posts] == [True], self._happened()
        assert ReviewRequestPost.objects.filter(mr_url=_URL).exists()
        assert self._asked() == []

    def test_a_merge_request_no_ticket_owns_posts_on_its_clean_review(self) -> None:
        clean_review_at(_URL, _HEAD)

        self._tick()

        assert len(self.slack.posts) == 1, self._happened()

    def test_with_no_review_at_the_head_it_waits_queues_one_review_and_asks_nobody(self) -> None:
        _ready_ticket(verdict_at=_OLD_HEAD)

        self._tick()
        self._tick()

        assert self.slack.posts == []
        assert self._asked() == [], self._happened()
        assert AutoReviewDispatch.objects.filter(slug=_SLUG, pr_id=7, head_sha=_HEAD).count() == 1

    def test_a_hold_at_the_head_posts_nothing_and_asks_nobody(self) -> None:
        _ready_ticket(verdict="hold")

        self._tick()

        assert self.slack.posts == []
        assert self._asked() == [], self._happened()

    def test_an_earlier_heads_hold_note_with_no_hold_recorded_is_taken_over_and_the_request_posts(self) -> None:
        allow_forge_repos("*")
        _ready_ticket()
        self.forge.notes = [{"id": 11, "body": _HOLD_NOTE}]

        for _tick in range(3):
            if self.slack.posts:
                break
            self._tick()

        assert [is_hold_note(str(note["body"])) for note in self.forge.notes] == [False], self._happened()
        assert len(self.slack.posts) == 1, self._happened()
        assert self._asked() == []

    def test_a_hold_note_that_cannot_be_taken_over_holds_the_post_and_asks_nobody(self) -> None:
        _ready_ticket()
        self.forge.notes = [{"id": 11, "body": _HOLD_NOTE}]

        with patch("teatree.loop.scanners.review_ask_gate.supersede_hold_note"):
            self._tick()

        assert self.slack.posts == []
        assert self._asked() == [], self._happened()

    def test_an_own_merge_request_open_past_the_age_window_is_still_asked_for_review(self) -> None:
        stale = _mr()
        stale["created_at"] = (timezone.now() - dt.timedelta(days=10)).isoformat()
        self.forge.my_prs = [stale]
        _ready_ticket()

        self._tick()

        assert len(self.slack.posts) == 1, self._happened()


class TestItsOwnTitleIsPutRightByTheFactory(_OwnMergeRequestCase):
    """The instance's title must end with its ticket's reference; an open merge request missing it is retitled."""

    def setUp(self) -> None:
        super().setUp()
        allow_forge_repos("*")
        self.enterContext(declaring([entry("review-request-repo", "group/repo", enforces_mr_metadata=True)]))
        self.enterContext(patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False))
        ConfigSetting.objects.set_value("mr_description_first_line_check", value=True)
        shape = {
            "mr_title_regex": _TITLE_REGEX,
            "mr_title_template": "{type}: {description} ({issue_url})",
            "mr_title_types": {"fix": "fix", "feat": "feat"},
        }
        built_in = DefaultOverlay()
        registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: shape}})
        with patch("teatree.config.load_config", return_value=registry):
            built_in.config = DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY)
        self.enterContext(patch.object(self.overlay, "build_pr_title", built_in.build_pr_title))
        self.enterContext(patch.object(self.overlay, "title_regex", lambda: _TITLE_REGEX))

    def _stale_title(self) -> str:
        ticket = _ready_ticket()
        branch = factory_branch_name(ticket_number="42", description="fix: thing 7")
        Ticket.objects.filter(pk=ticket.pk).update(
            issue_url=_ISSUE, extra={**(ticket.extra or {}), "pr_url_by_branch": {branch: _URL}}
        )
        return f"fix: thing 7 ({_ISSUE})"

    def test_a_title_missing_its_ticket_reference_is_rewritten_then_the_request_posts_with_it(self) -> None:
        retitled = self._stale_title()

        self._tick()

        [listed] = self.forge.my_prs
        assert (listed["title"], str(listed["description"]).splitlines()[0]) == (retitled, retitled), self._happened()
        [(_channel, text, _ts)] = self.slack.posts
        assert retitled in text
        assert self._asked() == []

    def test_a_rejected_description_write_posts_nothing_and_the_next_pass_repairs_the_pair_and_posts(self) -> None:
        retitled = self._stale_title()
        self.forge.body_write_refusals = 1

        self._tick()
        assert (self.slack.posts, self._asked()) == ([], []), self._happened()

        self._tick()
        [listed] = self.forge.my_prs
        assert listed["title"] == retitled
        assert str(listed["description"]).splitlines()[0] == retitled
        assert [retitled in text for _channel, text, _ts in self.slack.posts] == [True], self._happened()

    def test_a_merge_request_no_ticket_owns_with_a_refused_title_is_sent_to_the_fix_agent_and_asks_nobody(self) -> None:
        clean_review_at(_URL, _HEAD)
        self.forge.my_prs = [{**_mr(), **owners_listing(branch="fix-thing-7", head=_HEAD)}]

        with _world(self.slack, self.forge):
            signals = _ship_triage_pass(self.forge, self.slack)
        with owners_merge_requests_in_scope(_SLUG):
            repairs = [task for action in dispatch(signals) for task in _persist(action)]

        assert (self.slack.posts, self._asked()) == ([], [])
        assert [signal.kind for signal in signals if signal.kind == TEXT_REFUSED_KIND] == [TEXT_REFUSED_KIND]
        assert [task.ticket.issue_url for task in repairs] == [_URL]
        kinds = RedMrFixAttempt.objects.filter(pr_url=_URL, head_sha=_HEAD).values_list("kind", flat=True)
        assert list(kinds) == [RedMrFixAttempt.Kind.TEXT_CHECK]

    def test_a_description_missing_a_section_the_change_must_write_reaches_the_fix_agent_named(self) -> None:
        retitled = self._stale_title()
        started = Ticket.objects.get(issue_url=_ISSUE)
        record_plan(started)
        approve_start(started, by=ADMIN, source=StartSource.CARD)
        ConfigSetting.objects.set_value("mr_description_sections", {"Release note": ""})
        [listed] = self.forge.my_prs
        listed["title"] = retitled
        listed["description"] = f"{retitled}\n\n## What\nThe thing.\n\n## Why\nIt was broken.\n"

        with _world(self.slack, self.forge):
            signals = _ship_triage_pass(self.forge, self.slack)
        refused = [signal for signal in signals if signal.kind == TEXT_REFUSED_KIND]
        assert ["'## Release note'" in str(signal.payload["refusal"]) for signal in refused] == [True], signals
        [repair] = [task for action in dispatch(signals) for task in _persist(action)]

        assert (self.slack.posts, self._asked()) == ([], [])
        assert "'## Release note'" in repair.execution_reason
        assert "ticket pr-description" in repair.execution_reason
        assert listed["description"].count("Release note") == 0

    def test_an_edit_racing_the_repair_posts_nothing_and_the_next_pass_posts_the_edit_put_right(self) -> None:
        self._stale_title()
        self.forge.racing_title = "fix: an edit of someone else"

        self._tick()
        assert (self.slack.posts, self._asked()) == ([], []), self._happened()

        self._tick()
        [listed] = self.forge.my_prs
        edited = f"fix: an edit of someone else ({_ISSUE})"
        assert (listed["title"], str(listed["description"]).splitlines()[0]) == (edited, edited)
        assert [edited in text for _channel, text, _ts in self.slack.posts] == [True], self._happened()

    def test_a_draft_for_a_channel_that_cannot_take_the_post_carries_the_rewritten_title(self) -> None:
        retitled = self._stale_title()
        drafts: list[str] = []

        def draft(text: str, **_how: object) -> bool:
            drafts.append(text)
            return True

        with (
            _world(self.slack, self.forge),
            patch(f"{_COMMAND}.resolve_guard_target", return_value=None),
            patch("teatree.core.notify.notify_user", side_effect=draft),
        ):
            _ship_triage_pass(self.forge, self.slack)

        assert self.forge.my_prs[0]["title"] == retitled
        assert [retitled in text for text in drafts] == [True]
        assert (self.slack.posts, self._asked()) == ([], [])
