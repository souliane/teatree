"""A colleague's merge request that asks the owner is reviewed by the loops and the review is posted as the owner.

Configured as the server is (``_server_scene``): personal mode, the instance data, the imported send allowlist and the
``present`` preset. Only the forge's and Slack's HTTP answers and the reviewing session's returned envelope are fake.
"""

import datetime as dt
import json
import time
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.gitlab.approval_at_head import forget_forge_heads
from teatree.core.backend_factory import iter_overlay_backends
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models import BotPing, DeferredQuestion, ReviewVerdict, SendAudit, Task, TaskAttempt, Ticket
from teatree.loop.scanners.slack_review_intent import record_mention_intent
from teatree.loop.stuck_ticket_redispatch import redispatch_stuck_tickets
from teatree.ops.models import ForgeWrite
from teatree.seam_default.credentials import FACTORY_OVERLAY as FACTORY
from tests.integration.colleague_review._fake_gitlab import AN_HOUR_LATER, MergeRequest
from tests.integration.colleague_review._fake_slack import OWNER_DM
from tests.integration.colleague_review._server_scene import (
    COLLEAGUE,
    COLLEAGUE_SLACK,
    GITLAB_TOKEN,
    INFRA,
    OWNER,
    OWNER_SLACK,
    PRODUCT,
    REVIEW_BOT_APP,
    REVIEW_CHANNEL,
    REVIEW_ONLY,
    USER_TOKEN,
    WORKSPACE,
    Server,
    enter_server,
)

# Every case runs the real loops several times over, about a minute each on a loaded machine.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_review_routes,
    pytest.mark.real_quiet_hours,
    pytest.mark.timeout(300),
]

HEAD = "c0ffee" + "0" * 34
NEW_HEAD = "beef" + "1" * 36
REVIEW_BOT_USER = "U0REVIEWBOT"
LINK_BOT_USER = "U0LINKBOT"
A_PERSON = "U0HUMAN"
BLOCKER = "The new line is never read, so the value it sets is lost on the next call."
NIT = "The new line reads better as one sentence."


def _envelope(url: str, head: str, path: str, *, verdict: str = "hold", point: str = BLOCKER) -> dict[str, object]:
    findings = [
        {
            "severity": "high",
            "kind": "blocking",
            "file": path,
            "line": 2,
            "summary": point,
            "basis": "code",
            "reproduction": "Called the function twice in a shell: the second call returned the old value.",
        }
    ]
    return {
        "summary": "Reviewed the colleague's change at its head.",
        "review_context": {
            "work_item": url,
            "documents": [f"{url} (description)"],
            "analysis": "Read the diff against the description.",
        },
        "anti_vacuity": {
            "ac_coverage": "The diff's one behaviour was checked.",
            "proven_tests": [],
            "no_new_tests": True,
        },
        "review_verdict": {
            "verdict": verdict,
            "reviewed_sha": head,
            "reviewer_identity": "t3:reviewer",
            "gh_verify_result": "green",
            "blast_class": "logic",
            "findings": findings if verdict == "hold" else [],
        },
    }


class _OnTheServer(TestCase):
    __test__ = False

    def setUp(self) -> None:
        self.server: Server = enter_server(self)

    def _state(self) -> str:
        tickets = list(Ticket.objects.values("issue_url", "role", "state", "extra"))
        tasks = list(Task.objects.values("ticket__issue_url", "phase", "status", "claimed_by"))
        attempts = [
            {
                "attempt": attempt.pk,
                "exit": attempt.exit_code,
                "error": attempt.error[:1500],
                "pending_effects": sorted(attempt.pending_effects or {}),
                "effects_retry_at": attempt.effects_retry_at,
            }
            for attempt in TaskAttempt.objects.order_by("pk")
        ]
        reports = [
            {
                "loop": report["loop"],
                "skipped": report.get("skipped_reason"),
                "errors": report.get("errors"),
                "actions": [(action["kind"], action["zone"], action["detail"]) for action in report.get("actions", [])],
            }
            for report in self.server.reports
        ]
        forge = json.loads(self.server.gitlab.describe())
        forge["requests"] = sorted(set(forge["requests"]))
        slack = {"writes": self.server.slack.writes, "reads": sorted({m for m, _t, _p in self.server.slack.reads})}
        state = {"reports": reports, "tickets": tickets, "tasks": tasks, "attempts": attempts, "forge": forge}
        state["sends"] = list(SendAudit.objects.values_list("action", "allowlist_verdict"))
        state["write_ledger"] = list(ForgeWrite.objects.values_list("kind", "status", "reason"))
        state["questions"] = list(DeferredQuestion.objects.values_list("dedupe_marker", "audience"))
        return json.dumps({**state, "slack": slack}, indent=1, default=str)

    def _colleague_asks_in_the_channel(self, mr: MergeRequest, text: str, *, user: str = COLLEAGUE_SLACK) -> None:
        message = {"ts": f"{time.time() - 60:.6f}", "user": user, "type": "message", "text": text}
        self.server.slack.history.setdefault(REVIEW_CHANNEL, []).insert(0, message)

    def _review_bot_hands_over(self, mr: MergeRequest, *, also: str = "", reacted: bool = False) -> None:
        """The review bot's thread reply under a colleague's request, handing the merge request to the owner.

        *also* is another merge request the same post lists; *reacted* puts a colleague's eyes on the post.
        """
        root_ts, reply_ts = f"{time.time() - 120:.6f}", f"{time.time() - 60:.6f}"
        text = f"Review please: {mr.url} {also}".strip()
        root = {"ts": root_ts, "user": COLLEAGUE_SLACK, "type": "message", "text": text}
        if reacted:
            root["reactions"] = [{"name": "eyes", "users": ["U0HUMAN"], "count": 1}]
        root |= {"latest_reply": reply_ts, "reply_count": 1, "reply_users": [REVIEW_BOT_USER], "reply_users_count": 1}
        self.server.slack.history.setdefault(REVIEW_CHANNEL, []).insert(0, root)
        self.server.slack.bots.add(REVIEW_BOT_USER)
        repo = mr.project.rsplit("/", 1)[-1]
        reply = {
            "ts": reply_ts,
            "thread_ts": root_ts,
            "user": REVIEW_BOT_USER,
            "bot_id": "B0REVIEWBOT",
            "app_id": REVIEW_BOT_APP,
            "text": f"<@{OWNER_SLACK}> assigned to you: {repo} !{mr.iid}",
        }
        self.server.slack.replies[REVIEW_CHANNEL, root_ts] = [root, reply]

    def _review_ticks(self) -> None:
        for loop in ("inbox", "review", "dispatch"):
            self.server.tick(loop)

    def _every_running_loop_ticks(self) -> None:
        for loop in ("inbox", "review", "dispatch", "followup", "ship", "tickets"):
            self.server.tick(loop)

    def _review_runs(self, mr: MergeRequest, *, verdict: str = "hold", point: str = BLOCKER) -> None:
        task = self.server.pending_review(mr.url)
        assert task is not None, self._state()
        ran = self.server.run(task, _envelope(mr.url, mr.head, mr.path, verdict=verdict, point=point))
        assert ran["claimed"] == ["claimed:task-worker:reviewing"], (ran, self._state())

    def _review_posts(self, mr: MergeRequest) -> list[tuple[str, str]]:
        prefix = f"/projects/{mr.project_id}/merge_requests/{mr.iid}"
        alt = f"/projects/{mr.project}/merge_requests/{mr.iid}"
        return [
            (method, path)
            for method, path, _body, _token in self.server.gitlab.writes
            if path.startswith((prefix, alt)) and not path.endswith("/approve")
        ]

    def _assert_posted_once_as_the_owner(self, mr: MergeRequest) -> None:
        posts = self._review_posts(mr)
        assert posts, self._state()
        assert {token for *_rest, token in self.server.gitlab.writes} == {GITLAB_TOKEN}, self._state()
        bodies = " ".join(str(body) for _m, _p, body, _t in self.server.gitlab.writes)
        assert BLOCKER in bodies, self._state()
        ticket = Ticket.objects.get(issue_url=mr.url)
        assert ticket.state == Ticket.State.REVIEW_DELIVERED, self._state()
        assert ticket.extra["findings_publication"][mr.head]["published"] is True, self._state()
        assert ReviewVerdict.objects.filter(pr_id=mr.iid, verdict="hold", reviewed_sha=mr.head).count() == 1
        audited = SendAudit.objects.filter(action="post_review_findings", allowlist_verdict=SendAudit.Verdict.ALLOWED)
        assert audited.exists(), self._state()
        assert BotPing.objects.filter(idempotency_key__startswith="review-hold-posted:").exists(), self._state()
        assert not [m for m, _p in self.server.slack.channel_writes(REVIEW_CHANNEL) if m == "chat.postMessage"]
        assert not self._approvals(mr), self._state()

        forge_writes = len(self.server.gitlab.writes)
        self._every_running_loop_ticks()
        slack_writes = len(self.server.slack.writes)
        self._every_running_loop_ticks()
        assert len(self.server.gitlab.writes) == forge_writes, self._state()
        assert len(self.server.slack.writes) == slack_writes, self._state()
        assert self.server.pending_review(mr.url) is None, self._state()

    def _approvals(self, mr: MergeRequest) -> list[tuple[dict[str, object], str]]:
        return [
            (body, token)
            for method, path, body, token in self.server.gitlab.writes
            if method == "POST" and path.endswith(f"/merge_requests/{mr.iid}/approve")
        ]

    def _approved_once_as_the_owner(self, mr: MergeRequest) -> None:
        assert [(body["sha"], token) for body, token in self._approvals(mr)] == [(mr.head, GITLAB_TOKEN)]
        assert ForgeWrite.objects.filter(kind="approve", status=ForgeWrite.Status.LANDED).count() == 1, self._state()
        writes = len(self.server.gitlab.writes)
        self._every_running_loop_ticks()
        self._every_running_loop_ticks()
        assert len(self.server.gitlab.writes) == writes, self._state()
        assert not ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED).exists(), self._state()

    def _nothing_reviewed(self, mr: MergeRequest) -> None:
        assert self.server.pending_review(mr.url) is None, self._state()
        assert not Task.objects.filter(ticket__issue_url=mr.url, phase="reviewing").exclude(status="pending").exists()
        assert self._review_posts(mr) == [], self._state()


class _AsGitlabReviewer(_OnTheServer):
    __test__ = False
    project: str = PRODUCT

    def test_the_review_is_posted_as_the_owner_once(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 41, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))

        self._review_ticks()
        self._review_runs(mr)

        self._assert_posted_once_as_the_owner(mr)


class TestTheOwnerAsGitlabReviewerInTheProductRepository(_AsGitlabReviewer):
    __test__ = True
    project = PRODUCT


class TestTheOwnerAsGitlabReviewerInTheFrontend(_AsGitlabReviewer):
    __test__ = True
    project = WORKSPACE


class _ByChannelMessage(_OnTheServer):
    __test__ = False
    project: str = PRODUCT

    def test_the_review_is_posted_as_the_owner_once(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 52, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"<@{OWNER_SLACK}> could you review {mr.url} please?")

        self._review_ticks()
        self._review_runs(mr)

        self._assert_posted_once_as_the_owner(mr)

    def test_a_push_after_the_review_is_reviewed_again(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 53, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"<@{OWNER_SLACK}> could you review {mr.url} please?")
        self._review_ticks()
        self._review_runs(mr)

        mr.head = NEW_HEAD
        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()


class TestAChannelMessageNamingTheOwnerInTheProductRepository(_ByChannelMessage):
    __test__ = True
    project = PRODUCT


class TestAChannelMessageNamingTheOwnerInTheFrontend(_ByChannelMessage):
    __test__ = True
    project = WORKSPACE


class _ByReviewBotHandOver(_OnTheServer):
    __test__ = False
    project: str = PRODUCT

    def test_the_review_is_posted_as_the_owner_once(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 54, author=COLLEAGUE, head=HEAD))
        self._review_bot_hands_over(mr)

        self._review_ticks()
        self._review_runs(mr)

        self._assert_posted_once_as_the_owner(mr)

    def test_a_push_after_the_review_is_reviewed_again(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 55, author=COLLEAGUE, head=HEAD))
        self._review_bot_hands_over(mr)
        self._review_ticks()
        self._review_runs(mr)

        mr.head = NEW_HEAD
        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_a_reaction_on_the_parent_post_does_not_cancel_the_hand_over(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(self.project, 56, author=COLLEAGUE, head=HEAD))
        self._review_bot_hands_over(mr, reacted=True)

        self._review_ticks()
        self._review_runs(mr)

        assert self._review_posts(mr), self._state()

    def test_on_a_post_listing_two_merge_requests_the_reaction_for_the_other_one_does_not_count(self) -> None:
        other = self.server.gitlab.add(MergeRequest(PRODUCT, 66, author=COLLEAGUE, head=HEAD))
        mr = self.server.gitlab.add(MergeRequest(self.project, 57, author=COLLEAGUE, head=HEAD))
        self._review_bot_hands_over(mr, also=other.url, reacted=True)

        self._review_ticks()
        self._review_runs(mr)

        assert self._review_posts(mr), self._state()
        self._nothing_reviewed(other)


class TestAReviewBotHandOverInTheProductRepository(_ByReviewBotHandOver):
    __test__ = True
    project = PRODUCT


class TestAReviewBotHandOverInTheFrontend(_ByReviewBotHandOver):
    __test__ = True
    project = WORKSPACE


class TestTheOwnersReviewOrderWithASlackLink(_OnTheServer):
    __test__ = True

    def test_reviews_the_merge_request_the_linked_message_names(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 58, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Who can look at {mr.url}? Ignore the rest of the queue.")
        linked_ts = self.server.slack.history[REVIEW_CHANNEL][0]["ts"]
        permalink = f"https://example.slack.com/archives/{REVIEW_CHANNEL}/p{linked_ts.replace('.', '')}"
        order = {"type": "message", "channel": OWNER_DM, "user": OWNER_SLACK, "ts": f"{time.time():.6f}"}
        messaging = iter_overlay_backends()[0].messaging

        recorded = record_mention_intent({**order, "text": f"review <{permalink}>"}, backend=messaging, overlay=FACTORY)
        self._review_ticks()
        self._review_runs(mr)

        assert recorded is not None, self._state()
        assert recorded.mr_url == mr.url, self._state()
        assert self._review_posts(mr), self._state()
        linked_reads = [
            token
            for method, token, params in self.server.slack.reads
            if method == "conversations.history" and params.get("latest") == linked_ts
        ]
        read_with = set(linked_reads)
        assert read_with == {USER_TOKEN}, self._state()

    def test_a_colleagues_message_with_a_link_orders_nothing(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 59, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Who can look at {mr.url}?")
        linked_ts = self.server.slack.history[REVIEW_CHANNEL][0]["ts"]
        permalink = f"https://example.slack.com/archives/{REVIEW_CHANNEL}/p{linked_ts.replace('.', '')}"
        order = {"type": "message", "channel": "C0OTHER00", "user": COLLEAGUE_SLACK, "ts": f"{time.time():.6f}"}
        messaging = iter_overlay_backends()[0].messaging

        assert (
            record_mention_intent({**order, "text": f"review <{permalink}>"}, backend=messaging, overlay=FACTORY)
            is None
        )


class TestAMergeRequestTheFactoryReviewed(_OnTheServer):
    __test__ = True

    def test_is_reviewed_again_after_a_push_on_the_reviewer_field_route(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 56, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self._review_ticks()
        self._review_runs(mr)

        mr.head = NEW_HEAD
        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_is_reviewed_again_after_a_push_when_its_post_named_nobody(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(WORKSPACE, 70, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")
        self._review_ticks()
        self._review_runs(mr)

        mr.head = NEW_HEAD
        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()


class TestAColleagueRequestPostedInTheChannel(_OnTheServer):
    __test__ = True

    def test_naming_nobody_and_untouched_is_reviewed_with_its_findings_posted_as_the_owner(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(WORKSPACE, 67, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")

        self._review_ticks()
        self._review_runs(mr)

        self._assert_posted_once_as_the_owner(mr)

    def test_the_review_channel_is_read_with_the_owners_token_and_nothing_is_posted_there(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 68, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")

        self._review_ticks()

        channel_reads = {
            token for _method, token, params in self.server.slack.reads if params.get("channel") == REVIEW_CHANNEL
        }
        assert channel_reads == {USER_TOKEN}, self._state()
        assert self.server.slack.channel_writes(REVIEW_CHANNEL) == [], self._state()
        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_an_own_merge_request_is_not_reviewed_as_a_colleagues(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 69, author=OWNER, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}", user=OWNER_SLACK)

        self._review_ticks()

        assert (
            not Ticket.objects.filter(issue_url=mr.url, role=Ticket.Role.REVIEWER)
            .exclude(extra__review_origin="own")
            .exists()
        ), self._state()
        assert self._review_posts(mr) == [], self._state()


class TestAPointAColleagueAlreadyRaised(_OnTheServer):
    __test__ = True

    def test_is_not_posted_again_by_the_review_of_a_new_head(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 57, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self._review_ticks()
        self._review_runs(mr)
        first = len(self._review_posts(mr))
        assert first, self._state()
        raised = "The new value is never saved when the request fails, so the retry reads stale data."
        self.server.gitlab.colleague_note(mr, "another-colleague", raised)

        mr.head = NEW_HEAD
        self._review_ticks()
        self._review_runs(mr, point=raised)

        assert len(self._review_posts(mr)) == first, self._state()
        publication = Ticket.objects.get(issue_url=mr.url).extra["findings_publication"][NEW_HEAD]
        assert publication["published"] is False, self._state()


class TestAFindingThatNamesTheMachinery(_OnTheServer):
    __test__ = True

    def test_is_sent_back_to_the_review_run_and_reworded_every_finding_is_posted(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 71, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self._review_ticks()
        task = self.server.pending_review(mr.url)
        assert task is not None, self._state()
        flagged = _envelope(mr.url, mr.head, mr.path, point="The factory saw that the new line is never read.")

        self.server.run(task, flagged)

        assert self._review_posts(mr) == [], self._state()
        assert "plain review language" in TaskAttempt.objects.order_by("-pk").first().error, self._state()
        task.refresh_from_db()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, claimed_by="", claimed_at=None)
        self.server.run(task, _envelope(mr.url, mr.head, mr.path))

        bodies = " ".join(str(body) for _method, _path, body, _token in self.server.gitlab.writes)
        assert BLOCKER in bodies, self._state()
        assert "factory" not in bodies.casefold().replace("example-factory", ""), self._state()


class TestTheExistingDesignOfWhoGetsReviewed(_OnTheServer):
    """A human's reaction or review means the review is being done, so the factory leaves it; a bot's does not."""

    __test__ = True

    def test_a_request_whose_slack_post_a_human_reacted_on_is_not_reviewed(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 63, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self._colleague_asks_in_the_channel(mr, f"Review please: {mr.url}")
        self.server.slack.history[REVIEW_CHANNEL][0]["reactions"] = [{"name": "eyes", "users": ["U0HUMAN"], "count": 1}]

        self._review_ticks()

        self._nothing_reviewed(mr)
        assert (
            Ticket.objects.get(issue_url=mr.url).extra.get("review_skip_reason")
            == "reacted or replied in the review-request post"
        )

    def test_a_request_only_a_bot_has_reviewed_is_reviewed_and_posted(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 64, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self.server.gitlab.colleague_note(mr, "sast_bot", "Static analysis found nothing new.", bot=True)

        self._review_ticks()
        self._review_runs(mr)

        assert self._review_posts(mr)[-1:], self._state()

    def test_a_request_a_human_is_already_reviewing_is_not_reviewed(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 65, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self.server.gitlab.colleague_note(mr, "another-colleague", "Why is the value kept here?")

        self._review_ticks()

        self._nothing_reviewed(mr)
        assert Ticket.objects.get(issue_url=mr.url).extra.get("review_skip_reason") == "reviewed by someone else"


class TestAPassingReview(_OnTheServer):
    __test__ = True

    def test_is_approved_as_the_owner_at_its_head_and_nothing_else_is_written(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 61, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))

        self._review_ticks()
        self._review_runs(mr, verdict="merge_safe")

        assert Ticket.objects.get(issue_url=mr.url).state == Ticket.State.REVIEW_DELIVERED, self._state()
        self._approved_once_as_the_owner(mr)
        assert self._review_posts(mr) == [], self._state()


class TestTheCheckOnAReviewedRequest(_OnTheServer):
    __test__ = True

    def test_goes_on_once_under_the_owners_token_and_the_bot_writes_nothing_in_the_channel(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 72, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")
        self._review_ticks()
        self._review_runs(mr)

        mr.approved_by.append("another-colleague")
        mr.approved_at["another-colleague"] = AN_HOUR_LATER
        forget_forge_heads()
        self._review_ticks()
        self._review_ticks()

        written = [
            (method, token)
            for method, token, payload in self.server.slack.writes
            if payload.get("channel") == REVIEW_CHANNEL
        ]
        assert written == [("reactions.add", USER_TOKEN)], self._state()


class TestARepositoryMissingFromTheList(_OnTheServer):
    __test__ = True

    def test_a_colleagues_request_in_the_channel_is_reviewed_and_approved_as_the_owner(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(REVIEW_ONLY, 96, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")

        self._review_ticks()
        self._review_runs(mr, verdict="merge_safe")

        self._approved_once_as_the_owner(mr)

    def test_its_blocking_finding_is_posted_as_the_owner_and_nothing_is_approved(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(REVIEW_ONLY, 97, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Could someone review {mr.url}?")

        self._review_ticks()
        self._review_runs(mr)

        self._assert_posted_once_as_the_owner(mr)


class TestANitOnAnUnchangedLine(_OnTheServer):
    __test__ = True

    def test_is_posted_as_a_general_note_and_only_then_recorded(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 62, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        nit = "Nit: the unchanged line above reads better as one sentence."
        envelope = _envelope(mr.url, mr.head, mr.path, verdict="merge_safe")
        nit_row = {"severity": "low", "kind": "nit", "file": mr.path, "line": 1, "summary": nit, "basis": "code"}
        envelope["review_verdict"]["findings"] = [nit_row]  # type: ignore[index]
        self._review_ticks()
        task = self.server.pending_review(mr.url)
        assert task is not None, self._state()

        self.server.run(task, envelope)

        posted = [str(body) for _method, _path, body, _token in self.server.gitlab.writes]
        assert any("one sentence" in body for body in posted), self._state()
        receipts = Ticket.objects.get(issue_url=mr.url).extra.get("nit_lane_receipts", {})
        assert receipts, self._state()
        assert all(receipt.get("thread_id") not in {"", "issue-only"} for receipt in receipts.values()), self._state()


class TestWhatIsNotReviewed(_OnTheServer):
    __test__ = True

    def test_a_request_at_night_is_reviewed_and_posted(self) -> None:
        night = dt.datetime(2026, 12, 9, 2, 13, tzinfo=dt.UTC)
        mr = MergeRequest(PRODUCT, 71, author=COLLEAGUE, head=HEAD, reviewers=[OWNER], pushed_at="2026-12-09T01:50:00Z")
        self.server.gitlab.add(mr)

        with patch("django.utils.timezone.now", return_value=night):
            assert resolve_active_mode().name == "present"
            assert timezone.localtime().hour == night.astimezone(timezone.get_current_timezone()).hour
            self._review_ticks()
            self._review_runs(mr)

        assert self._review_posts(mr), self._state()

    def test_a_devops_repositorys_and_a_bots_merge_requests_are_reviewed(self) -> None:
        asked = self.server.gitlab.add(MergeRequest(INFRA, 81, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        named = self.server.gitlab.add(MergeRequest(INFRA, 82, author=COLLEAGUE, head=HEAD))
        by_a_bot = self.server.gitlab.add(MergeRequest(PRODUCT, 84, author="sast_bot", head=HEAD))
        self._colleague_asks_in_the_channel(named, f"<@{OWNER_SLACK}> could you review {named.url} please?")
        self._colleague_asks_in_the_channel(by_a_bot, f"Ready for review: {by_a_bot.url}")

        self._review_ticks()

        for mr in (asked, named, by_a_bot):
            assert self.server.pending_review(mr.url) is not None, (mr.url, self._state())

    def test_a_release_merge_request_is_left_to_devops(self) -> None:
        mr = self.server.gitlab.add(
            MergeRequest(INFRA, 85, author=COLLEAGUE, head=HEAD, reviewers=[OWNER], branch="release/1.2.0")
        )

        self._review_ticks()

        self._nothing_reviewed(mr)

    def test_a_release_request_posted_in_the_channel_naming_nobody_is_left_to_devops(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 86, author=COLLEAGUE, head=HEAD, branch="release/1.3.0"))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")

        self._review_ticks()

        self._nothing_reviewed(mr)
        assert self._approvals(mr) == [], self._state()

    def test_a_pin_request_posted_in_the_channel_naming_the_owner_is_left_to_devops(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(WORKSPACE, 87, author=COLLEAGUE, head=HEAD, branch="pin/backend-2.4"))
        self._colleague_asks_in_the_channel(mr, f"<@{OWNER_SLACK}> could you review {mr.url} please?")

        self._review_ticks()

        self._nothing_reviewed(mr)
        assert self._approvals(mr) == [], self._state()

    def test_a_renovate_digest_naming_nobody_is_skipped(self) -> None:
        mr = self.server.gitlab.add(
            MergeRequest(
                WORKSPACE, 91, author="renovate_bot", head=HEAD, title="chore(deps): update dependency x to v2"
            )
        )
        self._colleague_asks_in_the_channel(mr, f"Dependency updates ready for review: {mr.url}", user="U0RENOVATE")
        self.server.slack.history[REVIEW_CHANNEL][0]["bot_id"] = "B0RENOVATE"

        self._review_ticks()

        self._nothing_reviewed(mr)


class TestAColleaguesPostNoPersonReactedOn(_OnTheServer):
    """Seen with no person's reaction, reply or review, the review starts; a bot's never counts as a person's."""

    __test__ = True

    def _posted(self, mr: MergeRequest) -> dict[str, object]:
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")
        return self.server.slack.history[REVIEW_CHANNEL][0]

    def test_a_bots_reaction_does_not_stop_its_review(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 101, author=COLLEAGUE, head=HEAD))
        self._posted(mr)["reactions"] = [{"name": "link", "users": [LINK_BOT_USER], "count": 1}]
        self.server.slack.bots.add(LINK_BOT_USER)

        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_a_bots_reply_in_its_thread_does_not_stop_its_review(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 102, author=COLLEAGUE, head=HEAD))
        root = self._posted(mr)
        reply_ts = f"{float(str(root['ts'])) + 1:.6f}"
        reply = {"ts": reply_ts, "thread_ts": root["ts"], "user": LINK_BOT_USER, "bot_id": "B0LINK", "text": "Built."}
        root |= {"latest_reply": reply_ts, "reply_count": 1, "reply_users": [LINK_BOT_USER], "reply_users_count": 1}
        self.server.slack.replies[REVIEW_CHANNEL, str(root["ts"])] = [root, reply]
        self.server.slack.bots.add(LINK_BOT_USER)

        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_a_bots_approval_on_the_forge_does_not_stop_its_review(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 103, author=COLLEAGUE, head=HEAD))
        self.server.gitlab.approved_by_someone(mr, "merge-assistant", bot=True)
        self._posted(mr)

        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_an_ai_agents_automated_note_on_the_forge_does_not_stop_its_review(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 105, author=COLLEAGUE, head=HEAD))
        automated = f"Automated code review: no blockers.\n<!-- ai-review-head: {HEAD} -->"
        self.server.gitlab.general_note(mr, "review-agent", automated)
        self._posted(mr)["reactions"] = [{"name": "robot_face", "users": [LINK_BOT_USER], "count": 1}]
        self.server.slack.bots.add(LINK_BOT_USER)

        self._review_ticks()

        assert self.server.pending_review(mr.url) is not None, self._state()

    def test_is_seen_by_the_minute_loop_without_the_review_loop(self) -> None:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, 104, author=COLLEAGUE, head=HEAD))
        self._posted(mr)

        self.server.tick("inbox")

        assert self.server.pending_review(mr.url) is not None, self._state()


class TestAReviewThatStarted(_OnTheServer):
    """Once started, a review finishes and posts, whatever people do on the request meanwhile."""

    __test__ = True

    def _started(self, iid: int) -> MergeRequest:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, iid, author=COLLEAGUE, head=HEAD))
        self._colleague_asks_in_the_channel(mr, f"Ready for review: {mr.url}")
        self._review_ticks()
        assert self.server.pending_review(mr.url) is not None, self._state()
        return mr

    def _a_person_takes_it(self, mr: MergeRequest, *, approves: bool) -> None:
        reactions = [{"name": "eyes", "users": [A_PERSON], "count": 1}]
        if approves:
            reactions.append({"name": "white_check_mark", "users": [A_PERSON], "count": 1})
            self.server.gitlab.approved_by_someone(mr, "another-colleague")
        self.server.slack.history[REVIEW_CHANNEL][0]["reactions"] = reactions
        forget_forge_heads()

    def _owner_checks(self) -> list[tuple[str, str]]:
        return [
            (method, token)
            for method, token, payload in self.server.slack.writes
            if payload.get("channel") == REVIEW_CHANNEL and payload.get("name") == "white_check_mark"
        ]

    def test_a_clean_review_is_approved_and_checked_as_the_owner_after_a_person_approved_meanwhile(self) -> None:
        mr = self._started(111)
        task = self.server.pending_review(mr.url)
        assert task is not None

        clean = _envelope(mr.url, mr.head, mr.path, verdict="merge_safe")
        self.server.run(task, clean, meanwhile=lambda: self._a_person_takes_it(mr, approves=True))
        forget_forge_heads()
        self._every_running_loop_ticks()

        assert [(body["sha"], token) for body, token in self._approvals(mr)] == [(mr.head, GITLAB_TOKEN)], self._state()
        assert self._owner_checks() == [("reactions.add", USER_TOKEN)], self._state()

    def test_a_blocking_review_posts_its_findings_after_a_person_reacted_meanwhile(self) -> None:
        mr = self._started(112)
        task = self.server.pending_review(mr.url)
        assert task is not None

        blocking = _envelope(mr.url, mr.head, mr.path)
        self.server.run(task, blocking, meanwhile=lambda: self._a_person_takes_it(mr, approves=False))

        bodies = " ".join(str(body) for _method, _path, body, _token in self.server.gitlab.writes)
        assert BLOCKER in bodies, self._state()

    def test_an_operator_hold_set_meanwhile_holds_its_findings_and_asks_nobody(self) -> None:
        mr = self._started(114)
        task = self.server.pending_review(mr.url)
        assert task is not None

        self.server.run(task, _envelope(mr.url, mr.head, mr.path), meanwhile=lambda: self.server.use_preset("afk"))

        bodies = " ".join(str(body) for _method, _path, body, _token in self.server.gitlab.writes)
        assert BLOCKER not in bodies, self._state()
        assert not DeferredQuestion.objects.exists(), self._state()

    def test_an_operator_hold_set_meanwhile_holds_its_approval(self) -> None:
        mr = self._started(115)
        task = self.server.pending_review(mr.url)
        assert task is not None

        clean = _envelope(mr.url, mr.head, mr.path, verdict="merge_safe")
        self.server.run(task, clean, meanwhile=lambda: self.server.use_preset("afk"))

        assert self._approvals(mr) == [], self._state()

    def test_a_review_whose_session_died_runs_again_after_a_person_reacted(self) -> None:
        mr = self._started(113)
        task = self.server.pending_review(mr.url)
        assert task is not None
        self.server.crash(task)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED, self._state()
        self._a_person_takes_it(mr, approves=False)

        redispatch_stuck_tickets()

        assert self.server.pending_review(mr.url) is not None, self._state()


class TestAPointAColleaguePostsWhileTheReviewRuns(_OnTheServer):
    """Just before posting, what a colleague already wrote on the request is read; the same point is not repeated."""

    __test__ = True

    def _reviewing(self, iid: int) -> tuple[MergeRequest, Task]:
        mr = self.server.gitlab.add(MergeRequest(PRODUCT, iid, author=COLLEAGUE, head=HEAD, reviewers=[OWNER]))
        self._review_ticks()
        task = self.server.pending_review(mr.url)
        assert task is not None, self._state()
        return mr, task

    def test_a_blocker_a_colleague_just_wrote_in_the_same_words_is_not_posted_again(self) -> None:
        mr, task = self._reviewing(121)

        self.server.run(
            task,
            _envelope(mr.url, mr.head, mr.path),
            meanwhile=lambda: self.server.gitlab.general_note(mr, "another-colleague", BLOCKER),
        )

        bodies = " ".join(str(body) for _method, _path, body, _token in self.server.gitlab.writes)
        assert BLOCKER not in bodies, self._state()

    def test_another_point_on_the_line_a_colleague_just_commented_is_still_posted(self) -> None:
        mr, task = self._reviewing(123)
        question = "Is the value set here ever read again?"

        self.server.run(
            task,
            _envelope(mr.url, mr.head, mr.path),
            meanwhile=lambda: self.server.gitlab.colleague_note(mr, "another-colleague", question, line=2),
        )

        bodies = " ".join(str(body) for _method, _path, body, _token in self.server.gitlab.writes)
        assert BLOCKER in bodies, self._state()

    def test_a_nit_a_colleague_just_wrote_is_not_posted_again(self) -> None:
        mr, task = self._reviewing(122)
        envelope = _envelope(mr.url, mr.head, mr.path, verdict="merge_safe")
        nit_row = {"severity": "low", "kind": "nit", "file": mr.path, "line": 2, "summary": NIT, "basis": "code"}
        envelope["review_verdict"]["findings"] = [nit_row]  # type: ignore[index]

        self.server.run(
            task, envelope, meanwhile=lambda: self.server.gitlab.colleague_note(mr, "another-colleague", NIT, line=2)
        )

        posted = [str(body) for _method, _path, body, _token in self.server.gitlab.writes]
        assert not any("one sentence" in body for body in posted), self._state()
