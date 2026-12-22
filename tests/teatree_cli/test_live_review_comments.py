import json
import os
import re
import time
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from typer.testing import CliRunner

from teatree.backends.slack.http import SlackHttpClient
from teatree.cli.review.batch_post import InlineNote
from teatree.cli.review.inline_shape_gate import check_inline_shape
from teatree.cli.review.mcp_seam import GatedReviewPoster
from teatree.cli.review.post_impl import post_draft_note_impl
from teatree.cli.review.service import ReviewService, review_app
from teatree.core.models import ConfigSetting, Mode, ModeOverride, OnBehalfApproval
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY
from teatree.loops.preset_seed import default_preset_specs
from teatree.mcp.server import build_server
from tests._control_store import bound_control_store
from tests._merge_request_detail import open_merge_request
from tests._registered_person import registered
from tests._second_opinion_kit import second_opinion_allows

_OWNER = "alex.doe"
_BOT = "factory-bot"
_COLLEAGUE = "a-colleague"
_HOST = "gitlab.com"
_REPO = "example-group/example-client"
_MR = 97
_OTHER_REPO = "acme-org/widgets"
_FACTORY_REPO = "example-group/tooling/example-factory"
_UNOWNED_REPO = "nobody/owns-this"
_DISCUSSION = "6a9c1f0e"
_NOTE = "This retry now runs once, so one flaky read fails the whole nightly fetch."
_OTHER_NOTE = "The cache key ignores the tenant, so two tenants share one exchange table."
_VERDICT = "Ready to merge once the pipeline is green; the retry and the cache key read well now."
_ANCHOR = {"file": "src/fetch.py", "line": 12}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class _Forge:
    base_url = f"https://{_HOST}/api/v4"

    def __init__(self, author: str, repo: str = _REPO) -> None:
        self.author = author
        self.mr_path = f"projects/{repo.replace('/', '%2F')}/merge_requests/{_MR}"
        self.calls: list[str] = []
        self.discussions: list[object] = []
        self.commits: list[dict[str, str]] | None = []
        self.reviewers: list[dict[str, str]] = []
        self.live: list[str] = []
        self.drafts: list[str] = []
        self.replies: list[str] = []
        self.thread = [_thread_note(_COLLEAGUE, "The fallback needs a test.", resolved=False)]
        self.notes: dict[int, dict[str, object]] = {}

    def current_username(self) -> str:
        return _OWNER

    def get_json(self, path: str) -> object:
        self.calls.append(path)
        if path == self.mr_path:
            return open_merge_request(
                author={"username": self.author},
                diff_refs={"base_sha": "b0", "head_sha": "h0", "start_sha": "s0"},
                reviewers=self.reviewers,
            )
        if path == f"{self.mr_path}/changes?access_raw_diffs=true":
            return {"changes": [{"new_path": _ANCHOR["file"], "diff": "@@ -11,0 +12,1 @@\n+retry = 1\n"}]}
        if path == f"{self.mr_path}/draft_notes":
            return []
        if path == f"{self.mr_path}/discussions/{_DISCUSSION}":
            return {"id": _DISCUSSION, "notes": self.thread}
        if path.startswith((f"{self.mr_path}/notes/", f"{self.mr_path}/draft_notes/")):
            return self.notes[int(path.rsplit("/", 1)[-1])]
        raise KeyError(path)

    def get_json_paginated(self, path: str, *, require_list: bool = False) -> list[object]:
        self.calls.append(path)
        if path == f"{self.mr_path}/commits?per_page=100":
            assert require_list
            if self.commits is None:
                msg = "commit history is unavailable"
                raise ConnectionError(msg)
            return list(self.commits)
        return self.discussions if "/discussions?" in path else []

    def post_json(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        self.calls.append(path)
        note = str(payload.get("body") or payload.get("note") or "")
        note_id = len(self.notes) + 1
        position = payload.get("position")
        record = {
            "id": note_id,
            "body": note,
            "position": position,
            "web_url": f"https://gitlab.example/note/{note_id}",
        }
        self.notes[note_id] = record
        if path == f"{self.mr_path}/draft_notes":
            self.drafts.append(note)
            return {"id": note_id, "line_code": "line" if position else None}
        if path == f"{self.mr_path}/notes":
            self.live.append(note)
            self.open_discussion(_OWNER, file="", line=0)
            return record
        if path == f"{self.mr_path}/discussions":
            self.live.append(note)
            self.discussions.append({"notes": [{"author": {"username": _OWNER}, **record}]})
            return {"id": f"disc-{note_id}", "notes": [record]}
        if path == f"{self.mr_path}/discussions/{_DISCUSSION}/notes":
            self.replies.append(note)
            self.thread.append(_thread_note(_OWNER, note))
            return record
        raise KeyError(path)

    def open_discussion(self, author: str, *, file: str, line: int) -> None:
        position = {"new_path": file, "new_line": line} if file and line else None
        self.discussions.append({"notes": [{"author": {"username": author}, "position": position}]})


def _thread_note(author: str, body: str, *, resolved: bool | None = None) -> dict[str, object]:
    note = {"author": {"username": author}, "body": body, "resolvable": resolved is not None}
    return note if resolved is None else note | {"resolved": resolved}


class _ForgeThatCannotAnchorADraft(_Forge):
    def get_json(self, path: str) -> object:
        return {
            self.mr_path: {"diff_refs": {"base_sha": "b0", "head_sha": "h0", "start_sha": "s0"}},
            f"{self.mr_path}/changes?access_raw_diffs=true": {
                "changes": [{"new_path": _ANCHOR["file"], "diff": "@@ -11,0 +12,1 @@\n+retry = 1\n"}]
            },
        }[path]

    def post_json(self, path: str, payload: object) -> dict[str, object]:
        del path, payload
        return {"id": 41, "line_code": None}

    def delete(self, path: str) -> int:
        del path
        return HTTPStatus.NO_CONTENT


def _set_posture(egress: str) -> None:
    name = "afk" if egress == "forbid" else "present"
    shipped_afk = next(spec for spec in default_preset_specs() if spec.name == "afk")
    allowed = list(shipped_afk.allowed_actions) if egress == "forbid" else ["*"]
    Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
    ModeOverride.objects.set_override(name, reason="the posture this test exercises")


class _ReviewCase(TestCase):
    egress = "forbid"
    author = _OWNER
    repo = _REPO

    def setUp(self) -> None:
        _set_posture(self.egress)
        self.enterContext(second_opinion_allows())
        self.control_store = bound_control_store(self)
        self.declare({_HOST: [_BOT]})
        self.forge = _Forge(self.author, self.repo)
        self.posts = self.forge
        self.data_dir = Path(self.enterContext(TemporaryDirectory()))
        self.allowed: list[str] = []
        self.allow(self.repo)
        self.enterContext(patch.dict(os.environ, {"T3_DATA_DIR": str(self.data_dir)}))
        self.service = ReviewService("token", repo=self.repo, api=self.forge, base_url="https://gitlab.example")

    def allow(self, repo: str) -> None:
        self.allowed.append(repo)
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{slug}" for slug in self.allowed])
        (self.data_dir / "repo-visibility-cache.json").write_text(
            json.dumps({f"gitlab.com/{slug}": {"ts": time.time(), "visibility": "PRIVATE"} for slug in self.allowed}),
            encoding="utf-8",
        )

    def declare(self, identities: dict[str, list[str]]) -> None:
        self.control_store.set_setting(DERIVED_IDENTITIES_KEY, identities)

    def reply(self) -> tuple[str, int]:
        return self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, _NOTE)

    def assert_published_live(self, result: tuple[str, int], *notes: str) -> None:
        assert result[1] == 0, result[0]
        assert self.posts.live == list(notes)
        assert self.posts.drafts == []

    def assert_refused(self, result: tuple[str, int]) -> None:
        message, code = result
        assert code == 1, message
        assert self.posts.live == self.posts.drafts == []
        assert self.forge.replies == []


class TestAReplyClaimingAFix(_ReviewCase):
    def test_posts_when_the_prefix_identifies_a_pushed_merge_request_commit(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        body = "Fixed in abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]
        read_commits = self.forge.calls.index(f"{self.forge.mr_path}/commits?per_page=100")
        post_reply = self.forge.calls.index(f"{self.forge.mr_path}/discussions/{_DISCUSSION}/notes")
        assert read_commits < post_reply

    def test_refuses_a_commit_that_is_absent_ambiguous_or_unreadable(self) -> None:
        for commits, reason in (
            ([{"id": "def0123" + "0" * 33}], "uniquely matches a pushed commit"),
            ([{"id": "abc1234" + suffix * 33} for suffix in "01"], "uniquely matches a pushed commit"),
            ([{"id": "abc1234"}], "Could not verify the pushed commits"),
            (None, "Could not verify the pushed commits"),
        ):
            with self.subTest(commits=commits):
                self.forge.commits = commits

                result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in abc1234.")

                self.assert_refused(result)
                assert reason in result[0]

    def test_refuses_a_fix_claim_without_a_commit_reference(self) -> None:
        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in this PR.")

        self.assert_refused(result)
        assert "Name the pushed commit in the fix reply" in result[0]

    def test_verifies_a_perfect_tense_correction_claim(self) -> None:
        body = "Thanks for reporting this. I've addressed the fallback in abc1234."

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        self.assert_refused(result)
        assert "uniquely matches a pushed commit" in result[0]

        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_requires_a_commit_for_a_correction_that_names_the_component(self) -> None:
        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "The fallback has been fixed.")

        self.assert_refused(result)
        assert "Name the pushed commit" in result[0]

    def test_requires_every_explicit_commit_reference_to_resolve(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        body = "Fixed in commit pending, with commit `abc1234`."

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        self.assert_refused(result)
        assert "Name the pushed commit" in result[0]

    def test_allows_a_question_about_a_possible_fix_without_requesting_commits(self) -> None:
        questions = ("Fixed in abc1234?", "Fixed in **abc1234?**", "Fixed in **abc1234?** Thanks for checking.")
        for body in questions:
            with self.subTest(body=body):
                message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                assert code == 0, message
                assert self.forge.replies[-1] == body
                assert f"{self.forge.mr_path}/commits?per_page=100" not in self.forge.calls
        assert self.forge.replies == list(questions)

    def test_posts_one_fix_reply_until_the_reviewer_replies_again(self) -> None:
        self.forge.commits = [{"id": prefix + "0" * 33} for prefix in ("abc1234", "def0123")]
        first = "Fixed in abc1234."
        second = "Fixed in def0123."
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, first)
        assert code == 0, message

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, second)
        assert code == 1, message
        assert "already replied" in message
        assert self.forge.replies == [first]

        self.forge.thread.append(_thread_note(_COLLEAGUE, "The fallback still fails with an empty input."))
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, second)
        assert code == 0, message
        assert self.forge.replies == [first, second]

    def test_acknowledgement_does_not_consume_the_reviewers_turn(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.thread.append(_thread_note(_OWNER, "Thanks for flagging this."))
        body = "Fixed in abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_another_participant_does_not_start_a_new_reviewer_turn(self) -> None:
        self.forge.commits = [{"id": prefix + "0" * 33} for prefix in ("abc1234", "def0123")]
        self.forge.thread.extend(
            (
                _thread_note(_OWNER, "Fixed in abc1234."),
                _thread_note("another-participant", "Thanks for looking into this."),
            )
        )

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in def0123.")

        self.assert_refused(result)
        assert "already replied" in result[0]

    def test_a_claim_without_a_verified_commit_leaves_the_turn_open(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.thread.extend((_thread_note(_OWNER, "Fixed."), _thread_note(_OWNER, "Fixed in def0123.")))
        body = "Fixed in abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_a_reply_backed_by_a_commit_consumes_the_reviewer_turn(self) -> None:
        self.forge.commits = [{"id": prefix + "0" * 33} for prefix in ("abc1234", "def0123")]
        body = "The regression test is in `abc1234`."
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)
        assert code == 0, message

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in def0123.")

        assert code == 1, message
        assert "already replied" in message
        assert self.forge.replies == [body]

    def test_reviewer_feedback_can_follow_a_discussion_started_by_the_replying_account(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.thread = [
            _thread_note(_OWNER, "Could you look at the fallback?", resolved=False),
            _thread_note(_COLLEAGUE, "The fallback needs a test."),
        ]
        body = "Fixed in abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_requires_a_commit_for_a_correction_that_credits_the_patch(self) -> None:
        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "This patch fixed the fallback.")

        self.assert_refused(result)
        assert "Name the pushed commit" in result[0]

    def test_completed_corrections_require_evidence_after_a_subject_or_time_clause(self) -> None:
        for body in (
            "The fallback patch fixed the retry.",
            "When the test went red, I fixed the fallback.",
            "Once the test had reproduced the failure, we resolved the issue.",
        ):
            with self.subTest(body=body):
                result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                self.assert_refused(result)
                assert "Name the pushed commit" in result[0]

    def test_plain_commit_label_cannot_discard_a_malformed_reference(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in abc1234, commit pending.")

        self.assert_refused(result)
        assert "Name the pushed commit" in result[0]

    def test_non_commit_mentions_leave_the_reviewer_turn_open(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        replies = (
            "If the fallback is fixed in abc1234, please rerun the failing test.",
            "Please check whether the fallback was fixed in commit def0123.",
            "Once the fallback is fixed in abc1234, the regression is resolved.",
            "The request ID is abc1234.",
            "The error log starts at `def0123`.",
        )
        for body in replies:
            with self.subTest(body=body):
                message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                assert code == 0, message
                assert f"{self.forge.mr_path}/commits?per_page=100" not in self.forge.calls
        correction = "Fixed in abc1234."
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, correction)
        assert code == 0, message
        assert self.forge.replies == [*replies, correction]

    def test_existing_feedback_stays_actionable_after_the_reviewer_is_reassigned(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.reviewers = [{"username": "replacement-reviewer"}]
        self.forge.thread = [
            _thread_note(_OWNER, "Could you look at the fallback?", resolved=False),
            _thread_note("another-participant", "Following this discussion."),
            _thread_note(_COLLEAGUE, "The fallback needs a test."),
            _thread_note("another-participant", "Thanks for looking into this."),
        ]
        body = "Fixed in abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_acknowledgements_from_assigned_reviewers_do_not_reopen_the_turn(self) -> None:
        self.forge.commits = [{"id": prefix + "0" * 33} for prefix in ("abc1234", "def0123")]
        participant = "another-reviewer"
        self.forge.reviewers = [{"username": name} for name in (_COLLEAGUE, participant)]
        self.forge.thread = [
            _thread_note(_OWNER, "Could you look at the fallback?", resolved=False),
            _thread_note(_COLLEAGUE, "The fallback needs a test."),
            _thread_note(_OWNER, "Fixed in abc1234."),
            _thread_note(participant, "Following this discussion."),
            _thread_note(_COLLEAGUE, "The fallback needs a test."),
            _thread_note(_COLLEAGUE, "Thanks for looking into this."),
        ]
        body = "Fixed in def0123."

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        self.assert_refused(result)
        assert "already replied" in result[0]
        self.forge.thread.append(_thread_note(_COLLEAGUE, "Thanks. Please also test empty inputs."))
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)
        assert code == 0, message
        assert self.forge.replies == [body]

    def test_verifies_commit_labels_and_bare_references_outside_prepositional_phrases(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        for body, reason in (
            ("Fixed the fallback (commit pending), see abc1234.", "Name the pushed commit"),
            ("Regression test: def0123. The implementation is in abc1234.", "uniquely matches a pushed commit"),
            ("Regression coverage: `def0123`.", "uniquely matches a pushed commit"),
        ):
            with self.subTest(body=body):
                result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                self.assert_refused(result)
                assert reason in result[0]

    def test_preserves_parenthesized_questions_and_conditional_replies(self) -> None:
        replies = (
            "(Fixed in abc1234?)",
            "(Fixed in **abc1234?**) Thanks for checking.",
            "If the fallback is fixed, please rerun the failing test.",
            "Let me know if the fallback is fixed.",
        )
        for body in replies:
            with self.subTest(body=body):
                message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                assert code == 0, message
                assert self.forge.replies[-1] == body
                assert f"{self.forge.mr_path}/commits?per_page=100" not in self.forge.calls
        assert self.forge.replies == list(replies)

    def test_reviewer_feedback_establishes_the_turn_in_a_thread_started_by_the_replying_account(self) -> None:
        self.forge.commits = [{"id": prefix + "0" * 33} for prefix in ("abc1234", "def0123")]
        self.forge.reviewers = [{"username": _COLLEAGUE}]
        participant = "another-participant"
        self.forge.thread = [
            _thread_note(_OWNER, "Could you look at the fallback?", resolved=False),
            _thread_note(participant, "Following this discussion."),
            _thread_note(_COLLEAGUE, "The fallback needs a test."),
            _thread_note(_OWNER, "Regression coverage: `abc1234`."),
            _thread_note(participant, "Thanks for checking."),
        ]
        body = "Fixed in def0123."

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        self.assert_refused(result)
        assert "already replied" in result[0]

        self.forge.thread.append(_thread_note(_COLLEAGUE, "Please also test empty inputs."))
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)
        assert code == 0, message
        assert self.forge.replies == [body]

    def test_refuses_a_fix_reply_after_the_thread_is_resolved(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.thread = [_thread_note(_COLLEAGUE, "The fallback needs a test.", resolved=True)]

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in abc1234.")

        self.assert_refused(result)
        assert "already resolved" in result[0]

    def test_refuses_a_fix_reply_if_the_thread_cannot_be_read(self) -> None:
        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        self.forge.thread = []

        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in abc1234.")

        self.assert_refused(result)
        assert "could not read discussion" in result[0]

    def test_verifies_correction_claims_in_ordinary_prose(self) -> None:
        for body in (
            "Thanks for flagging this. I fixed it in commit abc1234.",
            "Addressed by abc1234.",
            "This is resolved in abc1234.",
            "Fixed.",
        ):
            with self.subTest(body=body):
                result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

                self.assert_refused(result)
                assert "pushed commit" in result[0]

        self.forge.commits = [{"id": "abc1234" + "0" * 33}]
        result = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, "Fixed in abc1234. Resolved in def0123.")
        self.assert_refused(result)
        assert "uniquely matches a pushed commit" in result[0]

        body = "Thanks for flagging this. I fixed it in commit abc1234."
        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]

    def test_quote_or_example_of_a_fix_claim_does_not_require_a_commit(self) -> None:
        body = "How is the commit reference rendered?\n\n```text\nFixed in abc1234.\n```\n\n> Addressed by abc1234."

        message, code = self.service.reply_to_discussion(_REPO, _MR, _DISCUSSION, body)

        assert code == 0, message
        assert self.forge.replies == [body]
        assert f"{self.forge.mr_path}/commits?per_page=100" not in self.forge.calls


class TestACommentOnTheOwnersMergeRequest(_ReviewCase):
    def test_is_published_live_with_no_authorization_in_an_away_posture(self) -> None:
        self.assert_published_live(self.service.post_comment(_REPO, _MR, _NOTE), _NOTE)
        assert not OnBehalfApproval.objects.exists()

    def test_a_whole_review_is_published_live_in_one_batch(self) -> None:
        notes = (InlineNote(note=_NOTE), InlineNote(note=_OTHER_NOTE))

        self.assert_published_live(self.service.post_comments(_REPO, _MR, notes), _NOTE, _OTHER_NOTE)

    def test_the_explicit_live_flag_needs_no_authorization_either(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE, live=True)
        result = self.service.post_comments(_REPO, _MR, (InlineNote(note=_OTHER_NOTE),), live=True)

        self.assert_published_live(result, _NOTE, _OTHER_NOTE)

    def test_an_explicitly_requested_draft_stays_a_draft(self) -> None:
        message, code = self.service.post_draft_note(_REPO, _MR, _NOTE)

        assert code == 0, message
        assert self.posts.drafts == [_NOTE]
        assert self.posts.live == []


class TestTheFactoryBotsMergeRequestInAnAwayPosture(_ReviewCase):
    author = _BOT

    def test_a_comment_is_published_live_because_the_bot_is_declared_ours_on_this_host(self) -> None:
        self.assert_published_live(self.service.post_comment(_REPO, _MR, _NOTE), _NOTE)

    def test_a_whole_review_is_published_live_in_one_batch(self) -> None:
        notes = (InlineNote(note=_NOTE), InlineNote(note=_OTHER_NOTE))

        self.assert_published_live(self.service.post_comments(_REPO, _MR, notes), _NOTE, _OTHER_NOTE)

    def test_a_reply_is_published_with_no_authorization(self) -> None:
        message, code = self.reply()

        assert code == 0, message
        assert self.forge.replies == [_NOTE]

    def test_a_comment_needs_the_authorization_when_the_bot_is_declared_only_on_another_host(self) -> None:
        self.declare({"github.com": [_BOT]})

        self.assert_refused(self.service.post_comment(_REPO, _MR, _NOTE))

    def test_a_comment_needs_the_authorization_when_the_bot_is_an_admin_s_identity_but_not_declared_ours(self) -> None:
        self.declare({})
        registered(f"gitlab:{_BOT}")

        message, code = self.service.post_comment(_REPO, _MR, _NOTE)

        assert code == 1
        assert "t3 review authorize" in message
        assert self.posts.live == self.posts.drafts == []


class TestARegisteredColleaguesMergeRequestInAnAwayPosture(_ReviewCase):
    author = _COLLEAGUE

    def setUp(self) -> None:
        super().setUp()
        registered(f"gitlab:{_COLLEAGUE}", role=DashRole.COLLABORATOR)

    def test_a_comment_needs_the_authorization(self) -> None:
        self.assert_refused(self.service.post_comment(_REPO, _MR, _NOTE))

    def test_a_whole_review_needs_the_authorization(self) -> None:
        self.assert_refused(self.service.post_comments(_REPO, _MR, (InlineNote(note=_NOTE),)))

    def test_a_reply_needs_the_authorization(self) -> None:
        self.assert_refused(self.reply())


class TestACommentOnAColleaguesMergeRequestInAnAwayPosture(_ReviewCase):
    author = _COLLEAGUE

    def test_is_refused_without_an_authorization_and_never_falls_back_to_a_draft(self) -> None:
        message, code = self.service.post_comments(_REPO, _MR, (InlineNote(note=_NOTE),))

        assert code == 1
        assert "t3 review authorize" in message
        assert self.posts.live == self.posts.drafts == []

    def test_is_published_live_once_the_owner_authorized_it(self) -> None:
        self.authorize()

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _NOTE), _NOTE)

    def test_one_authorization_publishes_a_whole_review(self) -> None:
        self.authorize()
        notes = (InlineNote(note=_NOTE), InlineNote(note=_OTHER_NOTE))

        self.assert_published_live(self.service.post_comments(_REPO, _MR, notes), _NOTE, _OTHER_NOTE)

    def authorize(self) -> None:
        authorized = CliRunner().invoke(review_app, ["authorize", f"{_REPO}!{_MR}", "--approver", _OWNER])
        assert authorized.exit_code == 0, authorized.output


class TestACommentOnAColleaguesMergeRequestInAPresentPosture(_ReviewCase):
    egress = "allow"
    author = _COLLEAGUE

    def test_is_published_live(self) -> None:
        self.assert_published_live(self.service.post_comment(_REPO, _MR, _NOTE), _NOTE)


class TestTheRealPublishingSeams(_ReviewCase):
    def test_a_forge_http_write_failure_is_not_reported_as_published(self) -> None:
        with (
            patch.object(self.forge, "post_json", side_effect=ConnectionError("offline")),
            pytest.raises(ConnectionError, match="offline"),
        ):
            self.service.post_comment(_REPO, _MR, _NOTE)

    def test_the_send_router_refuses_a_destination_outside_its_allowlist(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", [])
        result = self.service.post_comment(_REPO, _MR, _NOTE)

        assert result[1] == 1
        assert "allowlist" in result[0]
        assert self.posts.live == []


class TestEveryEntryPointPostsLiveByDefault(_ReviewCase):
    def test_the_cli_post_comment_without_a_flag(self) -> None:
        with patch("teatree.cli.review.commands._require_token", return_value=self.service):
            result = CliRunner().invoke(review_app, ["post-comment", _REPO, str(_MR), _NOTE])

        assert result.exit_code == 0, result.output
        assert self.posts.live == [_NOTE]
        assert self.posts.drafts == []

    def test_the_mcp_tools_without_the_live_argument(self) -> None:
        call_tool = async_to_sync(build_server().call_tool)
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=GatedReviewPoster(self.service)):
            call_tool("review_post_comment", {"repo": _REPO, "mr": _MR, "finding": {"note": _NOTE}})
            call_tool("review_post_comments", {"repo": _REPO, "mr": _MR, "comments": [{"note": _OTHER_NOTE}]})

        assert self.posts.live == [_NOTE, _OTHER_NOTE]
        assert self.posts.drafts == []


def _promises_a_draft(text: str) -> bool:
    return "DRAFT" in text or "draft note" in text


class TestTheDiscoverySurfacesDescribeTheLiveDefault(TestCase):
    def test_the_cli_help_of_post_comment(self) -> None:
        result = CliRunner().invoke(review_app, ["post-comment", "--help"])

        rendered = " ".join(_ANSI.sub("", result.output).replace("│", " ").split())
        assert result.exit_code == 0, result.output
        assert "published live" in rendered
        assert "--live is accepted and changes nothing" in rendered
        assert not _promises_a_draft(rendered)

    def test_the_mcp_tool_descriptions(self) -> None:
        descriptions = {tool.name: tool.description or "" for tool in async_to_sync(build_server().list_tools)()}

        for name in ("review_post_comment", "review_post_comments"):
            assert "published live" in descriptions[name], name
            assert not _promises_a_draft(descriptions[name]), name


class TestADraftGitLabCannotAnchorInline:
    def test_points_at_posting_the_finding_live_rather_than_back_at_a_draft(self) -> None:
        service = ReviewService("token", repo=_REPO, api=_ForgeThatCannotAnchorADraft(_OWNER))

        message, code = post_draft_note_impl(service, _REPO, _MR, _NOTE, **_ANCHOR)

        assert code == 1
        assert (
            f"`t3 review post-comment {_REPO} {_MR} ... --file src/fetch.py --line 12 --live` publishes it" in message
        )
        assert "draft path" not in message


class TestAGeneralNoteAfterInlineFindingsOnAColleaguesMergeRequest(_ReviewCase):
    egress = "allow"
    author = _COLLEAGUE

    def test_is_refused_once_the_reviewer_published_an_inline_finding(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE, **_ANCHOR)

        message, code = self.service.post_comment(_REPO, _MR, _VERDICT)

        assert code == 1
        assert "stay inline" in message
        assert self.posts.live == [_NOTE]

    def test_is_published_when_marked_as_a_genuinely_merge_request_wide_note(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE, **_ANCHOR)

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _VERDICT, force_general=True), _NOTE, _VERDICT)

    def test_is_published_when_only_someone_else_opened_an_inline_thread(self) -> None:
        self.forge.open_discussion(_COLLEAGUE, **_ANCHOR)

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _VERDICT), _VERDICT)

    def test_is_published_after_general_notes_only(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE)

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _VERDICT), _NOTE, _VERDICT)

    def test_a_general_discussion_without_a_position_field_is_known_non_inline(self) -> None:
        self.forge.discussions = [{"notes": [{"author": {"username": _OWNER}}]}]

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _VERDICT), _VERDICT)

    def test_is_refused_without_reading_the_discussions_when_the_reviewing_identity_is_unknown(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE, **_ANCHOR)

        with (
            patch.object(self.forge, "current_username", return_value=""),
            patch.object(self.forge, "get_json_paginated", wraps=self.forge.get_json_paginated) as discussion_reads,
        ):
            result = self.service.post_comment(_REPO, _MR, _VERDICT)

        assert result[1] == 1
        assert "force_general" in result[0]
        assert self.posts.live == [_NOTE]
        discussion_reads.assert_not_called()

    def test_is_refused_and_logged_when_the_published_discussions_cannot_be_read(self) -> None:
        self.service.post_comment(_REPO, _MR, _NOTE, **_ANCHOR)

        with (
            patch.object(self.forge, "get_json_paginated", side_effect=ConnectionError("gitlab.com unreachable")),
            self.assertLogs("teatree.core.modelkit.gate_verdict", "WARNING") as logs,
        ):
            result = self.service.post_comment(_REPO, _MR, _VERDICT)

        assert result[1] == 1
        assert "force_general" in result[0]
        assert self.posts.live == [_NOTE]
        assert any(f"could not read the published discussions on MR !{_MR}" in line for line in logs.output), (
            logs.output
        )

    def test_the_gate_refuses_when_the_reviewing_identity_lookup_raises(self) -> None:
        gate = {"api": self.forge, "encoded_repo": _REPO.replace("/", "%2F"), "mr": _MR, "inline": False}

        with patch.object(self.forge, "current_username", side_effect=ConnectionError("identity unavailable")):
            refusal = check_inline_shape(**gate)
            escaped = check_inline_shape(**gate, force_general=True)

        assert "force_general" in refusal
        assert escaped == ""

    def test_is_refused_when_a_discussion_is_malformed(self) -> None:
        malformed = ({"notes": "malformed"}, "not a discussion", {"notes": []}, {"notes": [{"author": None}]})
        for discussion in malformed:
            with self.subTest(discussion=discussion):
                self.forge.discussions = [discussion]

                result = self.service.post_comment(_REPO, _MR, _VERDICT)

                assert result[1] == 1
                assert "force_general" in result[0]
                assert self.posts.live == []

    def test_is_published_when_the_discussions_are_explicitly_empty(self) -> None:
        self.forge.discussions = []

        self.assert_published_live(self.service.post_comment(_REPO, _MR, _VERDICT), _VERDICT)


class TestABatchMixingInlineFindingsAndAGeneralNote(_ReviewCase):
    egress = "allow"
    author = _COLLEAGUE

    def test_is_refused_whole_naming_the_general_note(self) -> None:
        notes = (InlineNote(note=_NOTE, **_ANCHOR), InlineNote(note=_VERDICT))

        message, code = self.service.post_comments(_REPO, _MR, notes)

        assert code == 1
        assert "comment 2" in message
        assert "stay inline" in message
        assert self.posts.live == []

    def test_is_refused_whole_when_the_general_note_comes_first(self) -> None:
        notes = (InlineNote(note=_VERDICT), InlineNote(note=_NOTE, **_ANCHOR))

        message, code = self.service.post_comments(_REPO, _MR, notes)

        assert code == 1
        assert "comment 1" in message
        assert self.posts.live == []

    def test_is_published_when_the_general_note_is_marked_merge_request_wide(self) -> None:
        notes = (InlineNote(note=_NOTE, **_ANCHOR), InlineNote(note=_VERDICT, force_general=True))

        self.assert_published_live(self.service.post_comments(_REPO, _MR, notes), _NOTE, _VERDICT)

    def test_a_lone_general_note_is_refused_when_the_published_discussions_cannot_be_read(self) -> None:
        with patch.object(self.forge, "get_json_paginated", side_effect=ConnectionError("gitlab.com unreachable")):
            message, code = self.service.post_comments(_REPO, _MR, (InlineNote(note=_VERDICT),))

        assert code == 1
        assert "comment 1" in message
        assert "force_general" in message
        assert self.posts.live == []


class TestATestOnThisHostNeverMessagesTheOwner:
    def test_a_slack_post_from_a_test_is_refused_before_it_leaves_the_process(self) -> None:
        with pytest.raises(RuntimeError, match="never reach Slack"):
            SlackHttpClient().post("chat.postMessage", token=uuid4().hex, json={"text": "draft"}, idempotent=False)
