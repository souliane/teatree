"""NIT comments and their issue are tied to the same pull request."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.github.pr_notes import GitHubPrNotes
from teatree.core.backend_protocols import PrOpenState, PrReview
from teatree.core.review.nit_lane import (
    IN_REVIEW_BODY,
    WITHHELD,
    NitLaneError,
    NitPoint,
    _post_missing,
    demote_unpostable_critic_nits,
    nit_point_marker,
    track_nits,
)
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._own_pr_proof import proof_reads
from tests._owner_aliases import register_owner_aliases

PRIVATE_PATH = "/home/example/private.txt"  # privacy-scan:allow (fake fixture path, not PII)


class _Host:
    def __init__(self) -> None:
        self.threads: list[dict[str, object]] = []
        self.review_posts: list[PrReview] = []
        self.review_bodies: list[str] = []
        self.issues: dict[str, str] = {}
        self.issue_labels: list[str] = []
        self.label_shape = "names"
        self.thread_shape = "github"
        self.drop_create_labels = False
        self.persist_labels = True
        self.review_error = ""
        self.resolved_ids: list[str] = []
        self.drop_threads_after_issue = False
        self.open_state = PrOpenState.OPEN
        self.live_head = "a" * 40

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.live_head

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return self.open_state

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        if self.drop_threads_after_issue and self.issues:
            return []
        return self.threads

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str]:
        return {"x.py": "@@ -1 +1,3 @@\n+one\n+two\n+three", "y.py": "@@ -1 +1,3 @@\n+one\n+two\n+three"}

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> dict[str, object]:
        self.review_posts.append(review)
        if self.thread_shape == "gitlab":
            for comment in review.comments:
                number = len(self.threads) + 1
                self.threads.append(
                    {"id": f"thread-{number}", "resolved": False, "notes": [{"body": comment.body, "id": number}]}
                )
        else:
            payload = _github_review_payload(repo, pr_iid, review, self.get_pr_file_diffs(repo=repo, pr_iid=pr_iid))
            self.review_bodies.append(str(payload["body"]))
            for comment in payload["comments"]:
                number = len(self.threads) + 1
                self.threads.append(
                    {
                        "id": f"thread-{number}",
                        "isResolved": False,
                        "notes": [
                            {"body": comment["body"], "url": f"https://github.com/o/r/pull/9#discussion_r{number}"}
                        ],
                    }
                )
        return (
            {"error": self.review_error}
            if self.review_error
            else {"html_url": "https://github.com/o/r/pull/9#pullrequestreview-7"}
        )

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        if self.thread_shape == "gitlab":
            return any(marker in str(thread["notes"]) for thread in self.threads)
        return any(marker in body for body in self.review_bodies)

    def list_repo_open_issues(self, *, repo: str) -> list[dict[str, object]]:
        key = "web_url" if self.thread_shape == "gitlab" else "html_url"
        return [{key: url, "body": body} for url, body in self.issues.items()]

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, object]:
        url = (
            "https://gitlab.com/group/repo/-/issues/10"
            if self.thread_shape == "gitlab"
            else "https://github.com/o/r/issues/10"
        )
        self.issues[url] = body
        self.issue_labels = [] if self.drop_create_labels else labels or []
        key = "web_url" if self.thread_shape == "gitlab" else "html_url"
        return {key: url, "number": 10}

    def get_issue(self, issue_url: str) -> dict[str, object]:
        labels: object = self.issue_labels
        if self.label_shape == "dicts":
            labels = [{"name": label} for label in self.issue_labels]
        elif self.label_shape == "none_once":
            labels = None
            self.label_shape = "names"
        key = "web_url" if self.thread_shape == "gitlab" else "html_url"
        return {key: issue_url, "body": self.issues[issue_url], "labels": labels}

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> dict[str, object]:
        if self.persist_labels:
            self.issue_labels = sorted((set(self.issue_labels) | set(add)) - set(remove))
        return self.get_issue(issue_url)

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, object]:
        self.issues[issue_url] = body
        return self.get_issue(issue_url)

    def resolve_review_thread(self, *, repo: str, pr_iid: int, thread_id: str) -> dict[str, object]:
        for thread in self.threads:
            if thread["id"] == thread_id:
                key = "resolved" if self.thread_shape == "gitlab" else "isResolved"
                thread[key] = True
                self.resolved_ids.append(thread_id)
                return {"id": thread_id, key: True}
        raise ValueError(thread_id)


def _github_review_payload(repo: str, pr_iid: int, review: PrReview, diffs: dict[str, str]) -> dict[str, Any]:
    """What GitHub receives for *review*: only its ``comments`` open review threads."""
    sent: list[dict[str, Any]] = []

    def capture(_endpoint: str, payload: dict[str, Any], *, method: str, token: str) -> dict[str, object]:
        sent.append(payload)
        return {"id": len(sent)}

    files = [{"filename": path, "patch": diff} for path, diff in diffs.items()]
    with (
        patch("teatree.backends.github.pr_notes.api_write", side_effect=capture),
        patch("teatree.backends.github.pr_notes.api_get_paginated", return_value=files),
    ):
        GitHubPrNotes("token").submit_review(repo=repo, pr_iid=pr_iid, review=review)
    return sent[0]


@contextmanager
def _publication_contexts() -> Generator[list[tuple[str, bool]]]:
    contexts: list[tuple[str, bool]] = []

    def publish(**kwargs: Any) -> Any:
        context = kwargs["context"]
        contexts.append((str(kwargs["action"]), context.own_mr))
        return kwargs["publish"]()

    with (
        patch("teatree.core.review.nit_lane.route_forge_write", side_effect=lambda **kw: kw["text"]),
        patch("teatree.core.issue_hygiene.route_forge_write", side_effect=lambda **kw: kw["text"]),
        patch("teatree.core.issue_hygiene.require_self_authored_issue"),
        patch("teatree.core.review.nit_lane.require_on_behalf_approval", side_effect=publish),
        patch("teatree.core.on_behalf_gate_recorded.require_on_behalf_approval", side_effect=publish),
    ):
        yield contexts


def test_nits_on_the_factorys_own_pr_are_posted_nowhere_and_settled() -> None:
    host = _Host()
    points = (
        NitPoint(file="x.py", line=2, summary="Rename helper"),
        NitPoint(file="y.py", line=3, summary="This is missing a test"),
    )
    with (
        proof_reads(own=True, identities={"alice"}),
        _publication_contexts() as contexts,
    ):
        receipt = track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=points)
        repeated = track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=points)

    assert (host.review_posts, host.threads, host.issues, host.resolved_ids, contexts) == ([], [], {}, [], [])
    assert receipt.thread_ids == (WITHHELD, WITHHELD)
    assert repeated == receipt


def test_inline_review_never_posts_when_privacy_scan_refuses() -> None:
    host = _Host()
    with (
        proof_reads(own=False, identities={"alice"}),
        patch("teatree.core.review.nit_lane.route_forge_write", side_effect=RuntimeError("public text refused")),
        pytest.raises(RuntimeError, match="public text refused"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint(file="x.py", line=2, summary="rename helper"),),
        )
    assert host.review_posts == []
    assert host.issues == {}


class TestRealOutboundLeak(TestCase):
    def test_real_outbound_leak_is_a_recoverable_nit_lane_error(self) -> None:
        host = _Host()
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            proof_reads(own=False, identities={"alice"}),
            pytest.raises(NitLaneError, match="generic:home_path"),
        ):
            track_nits(
                host=host,
                pr_url="https://github.com/souliane/teatree/pull/9",
                head_sha="a" * 40,
                points=(NitPoint(file="x.py", line=2, summary=f"Inspect {PRIVATE_PATH}"),),
            )
        assert host.review_posts == []
        assert host.issues == {}


def test_a_missing_or_off_diff_anchor_on_a_colleague_pr_is_posted_in_the_general_note() -> None:
    host = _Host()
    points = (
        NitPoint(file="", line=0, summary="Rename helper"),
        NitPoint(file="x.py", line=99, summary="Move comment"),
    )
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
    ):
        receipt = track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=points)

    posted = [comment.body.splitlines()[0] for comment in host.review_posts[0].comments]
    assert posted == ["Nit: Rename helper", "Nit: Move comment"]
    assert host.issues == {}
    assert receipt.thread_ids == (IN_REVIEW_BODY, IN_REVIEW_BODY)
    assert host.threads == []


def test_nit_comment_checks_refuse_unbacked_claim_before_posting() -> None:
    host = _Host()
    with (
        proof_reads(own=False, identities={"alice"}),
        pytest.raises(NitLaneError, match="unbacked claim"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint(file="x.py", line=2, summary="This is missing a test"),),
        )
    assert host.review_posts == []


def test_gitlab_nit_comment_uses_gitlab_scrub_policy() -> None:
    host = _Host()
    with (
        patch("teatree.core.review.nit_lane.route_forge_write", side_effect=lambda **kw: kw["text"]) as scrub,
        patch("teatree.core.review.nit_lane.require_on_behalf_approval", side_effect=lambda **kw: kw["publish"]()),
    ):
        _post_missing(
            host,
            pr_url="https://gitlab.com/group/repo/-/merge_requests/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
            own_pr=True,
        )
    assert scrub.call_args.kwargs["forge"] == "gitlab"


def test_github_nit_comment_uses_github_scrub_policy() -> None:
    host = _Host()
    with (
        patch("teatree.core.review.nit_lane.route_forge_write", side_effect=lambda **kw: kw["text"]) as scrub,
        patch("teatree.core.review.nit_lane.require_on_behalf_approval", side_effect=lambda **kw: kw["publish"]()),
    ):
        _post_missing(
            host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
            own_pr=True,
        )
    assert scrub.call_args.kwargs["forge"] == "github"
    assert len(host.review_posts) == 1


def test_post_missing_keeps_review_refusal_for_todo_anchored_comment() -> None:
    host = _Host()
    with (
        patch.object(host, "get_pr_file_diffs", return_value={"x.py": "@@ -1 +1 @@\n+# TODO later"}),
        patch("teatree.core.review.nit_lane.route_forge_write", side_effect=lambda **kw: kw["text"]),
        pytest.raises(NitLaneError, match="TODO-anchored blocker"),
    ):
        _post_missing(
            host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 1, "must be fixed"),),
            own_pr=True,
        )
    assert host.review_posts == []


@pytest.mark.parametrize(("self_authored", "posted"), [(False, [("post_review_nit", False)]), (True, [])])
def test_only_a_colleagues_pr_reaches_the_inline_approval_context(
    *, self_authored: bool, posted: list[tuple[str, bool]]
) -> None:
    host = _Host()
    point = NitPoint("x.py", 2, "Rename helper")
    with (
        proof_reads(own=self_authored, identities={"alice"}),
        _publication_contexts() as contexts,
    ):
        track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=(point,))

    assert contexts == posted


def test_nits_on_a_colleague_pr_are_all_posted_one_with_no_line_in_the_general_note() -> None:
    host = _Host()
    points = (NitPoint("x.py", 2, "Rename helper"), NitPoint("", 0, "Move comment"))
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts() as contexts,
    ):
        receipt = track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=points)

    posted = [comment.body.splitlines()[0] for comment in host.review_posts[0].comments]
    assert posted == ["Nit: Rename helper", "Nit: Move comment"]
    assert host.issues == {}
    assert host.resolved_ids == []
    assert [action for action, _own in contexts] == ["post_review_nit"]
    assert receipt.thread_ids == ("thread-1", IN_REVIEW_BODY)


def test_a_general_nit_on_a_github_pull_request_is_posted_once_and_read_back_from_the_review_body() -> None:
    host = _Host()
    points = (NitPoint("x.py", 2, "Rename helper"), NitPoint("", 0, "Move comment"))
    receipts = []
    for _ in range(2):
        with proof_reads(own=False, identities={"alice"}), _publication_contexts():
            receipts.append(
                track_nits(host=host, pr_url="https://github.com/o/r/pull/9", head_sha="a" * 40, points=points)
            )

    assert len(host.review_posts) == 1
    assert sum("Nit: Move comment" in body for body in host.review_bodies) == 1
    assert receipts[0].thread_ids == receipts[1].thread_ids == ("thread-1", IN_REVIEW_BODY)


def test_a_nit_listed_in_our_review_body_is_not_posted_again_at_the_next_head() -> None:
    host = _Host()
    for head in ("a" * 40, "b" * 40):
        host.live_head = head
        with proof_reads(own=False, identities={"alice"}), _publication_contexts():
            receipt = track_nits(
                host=host,
                pr_url="https://github.com/o/r/pull/9",
                head_sha=head,
                points=(NitPoint("", 0, "Move comment"), NitPoint("x.py", 99, "Rename helper")),
            )
        host.threads = [
            {"id": "review-7", "isResolved": True, "notes": [{"body": body, "author": {"username": "alice"}}]}
            for body in host.review_bodies
        ]

    assert len(host.review_posts) == 1
    assert receipt.thread_ids == ("already-said", "already-said")


class _BotTokenHost(_Host):
    """The factory's host: its token is the declared bot, and the pull request has the author it is given."""

    def __init__(self, author: str) -> None:
        super().__init__()
        self.author = author

    def current_user(self) -> str:
        return "factory-bot"

    def get_pr_author(self, *, pr_url: str) -> str:
        return self.author


@contextmanager
def _declared_bot_with_no_alias() -> Generator[None]:
    with (
        patch("teatree.core.self_forge_identities._configured_aliases", return_value=()),
        patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=("factory-bot",)),
    ):
        yield


def test_a_declared_bots_own_pull_request_takes_no_nit_with_no_alias_configured() -> None:
    host = _BotTokenHost("factory-bot")
    with _declared_bot_with_no_alias(), _publication_contexts() as contexts:
        receipt = track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )

    assert (contexts, host.review_posts, receipt.thread_ids) == ([], [], (WITHHELD,))


def test_a_pull_request_of_someone_else_stays_refused_while_only_the_bots_login_is_known() -> None:
    host = _BotTokenHost("colleague")
    with (
        _declared_bot_with_no_alias(),
        pytest.raises(NitLaneError, match="NIT review authorship could not be confirmed"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )

    assert host.review_posts == []


def test_unconfirmed_authorship_refuses_publication() -> None:
    host = _Host()
    with (
        proof_reads(own=False, confirmed=False),
        pytest.raises(NitLaneError, match="NIT review authorship could not be confirmed"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )
    assert host.review_posts == []


def test_gitlab_thread_urls_and_resolved_state_survive_readback() -> None:
    host = _Host()
    host.thread_shape = "gitlab"
    pr_url = "https://gitlab.com/group/repo/-/merge_requests/9"
    first = NitPoint("x.py", 2, "Rename helper")
    second = NitPoint("y.py", 3, "Move comment")
    host.threads = [
        {
            "id": "thread-1",
            "resolved": True,
            "notes": [{"body": nit_point_marker(pr_url, "a" * 40, first), "web_url": f"{pr_url}#note_41"}],
        }
    ]
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
    ):
        receipt = track_nits(host=host, pr_url=pr_url, head_sha="a" * 40, points=(first, second))

    assert receipt.thread_ids == ("thread-1", "thread-2")
    assert host.resolved_ids == []


def test_moved_head_refuses_before_writing() -> None:
    host = _Host()
    with (
        patch.object(host, "fetch_live_head_sha", return_value="b" * 40),
        pytest.raises(NitLaneError, match="NIT review head moved before publication"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )
    assert host.review_posts == []


def test_an_inline_review_error_refuses_the_publication() -> None:
    host = _Host()
    host.review_error = "review unavailable"
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
        pytest.raises(NitLaneError, match="Inline NIT review refused: review unavailable"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )
    assert host.issues == {}


def test_a_nit_a_thread_already_carries_on_an_earlier_head_is_not_posted_again() -> None:
    host = _Host()
    earlier = {"body": "Nit: Rename helper\n<!-- t3-nit-point:old -->", "url": "https://github.com/o/r/pull/9#d1"}
    note = {**earlier, "path": "x.py", "line": 1, "author": {"username": "alice"}}
    host.threads.append({"id": "thread-old", "isResolved": True, "notes": [note]})
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
    ):
        receipt = track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )

    assert host.review_posts == []
    assert receipt.thread_ids == ("already-said",)
    assert host.resolved_ids == []


def test_nothing_is_posted_on_a_merged_mr() -> None:
    host = _Host()
    host.open_state = PrOpenState.MERGED
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
        pytest.raises(NitLaneError, match="is merged, not open"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )

    assert host.review_posts == []


def test_nothing_is_posted_on_an_mr_whose_state_cannot_be_read() -> None:
    host = _Host()
    host.open_state = PrOpenState.UNKNOWN
    with (
        proof_reads(own=False, identities={"alice"}),
        _publication_contexts(),
        pytest.raises(NitLaneError, match="could not be read"),
    ):
        track_nits(
            host=host,
            pr_url="https://github.com/o/r/pull/9",
            head_sha="a" * 40,
            points=(NitPoint("x.py", 2, "Rename helper"),),
        )

    assert host.review_posts == []


_CRITIC_MR = "https://gitlab.com/acme/client/-/merge_requests/66"


class TestACriticNitTheWordingCheckWouldRefuseIsKeptAsANote(TestCase):
    """A passing verdict is recorded even when one NIT's text could never be posted for its wording."""

    def _kinds(self, *, listed: str) -> list[str]:
        nit = {"kind": "nit", "file": "ci/test_access.py", "line": 3, "summary": "Name TestPrivilegeEscalation plainly"}
        items = [{"verdict": "pass", "points": [nit]}]
        with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: listed}):
            demoted = demote_unpostable_critic_nits(items, pr_url_of=lambda: _CRITIC_MR)
        return [point["kind"] for point in demoted[0]["points"]]

    def test_the_nit_is_recorded_as_a_note_on_every_instance(self) -> None:
        assert self._kinds(listed="own_mr_merge") == ["note"]
        assert self._kinds(listed="") == ["note"]


class TestNitsArePostedBesideTheDecisionModel(TestCase):
    def test_a_nit_posted_on_his_own_repository_is_read_and_one_on_another_never_is(self) -> None:
        register_owner_aliases("o", platform="github")
        point = NitPoint("x.py", 2, "Rename helper")
        for pr_url, read in (("https://github.com/elsewhere/r/pull/9", 0), ("https://github.com/o/r/pull/9", 2)):
            with (
                self.subTest(pr_url),
                proof_reads(own=False, identities={"alice"}),
                _publication_contexts(),
                DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            ):
                track_nits(host=_Host(), pr_url=pr_url, head_sha="a" * 40, points=(point,))

            assert len(model.bodies) == read
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows()] == [
            ("comment_evidence_claim", 2),
            ("comment_chatter", 1),
        ]
