r"""One-step ``t3 review authorize`` collapse for the live-post gate.

Before this command, getting one live, colleague-visible comment out under
the user's identity required TWO separate user actions plus the post:

1. ``t3 review approve-on-behalf <repo>!<mr> post_comment --approver <id>``
    (records the durable :class:`OnBehalfApproval`);
2. ``t3 review approve-live-post <mr-url> --from-on-behalf``
    (mints the single-use :class:`LivePostApproval` from it);
3. ``t3 review post-comment <mr-url> ... --live``
    (consumes BOTH tokens).

The two-token dance is the friction the user is blocked on: one logical
"yes, post this" demands two ceremony commands in the right order. This
collapses steps 1+2 into a single ``t3 review authorize <repo>!<mr>
--approver <id>`` that records exactly one durable authorization which
satisfies the live-post chokepoint, and a consolidated
:func:`teatree.cli.review.authorize.resolve_live_authorization` helper the
post path consults.

The matrix asserts:

* ``authorize`` writes the durable authorization in ONE command and a
    following ``post-comment --live`` succeeds with no second command;
* ``resolve_live_authorization`` returns OK from (a) a recorded
    authorization, (b) IMMEDIATE on-behalf mode, (c) an auto-minted
    Slack-DM approval; and an actionable refusal otherwise;
* the genuine guard survives: no authorization of any kind → blocked.
"""

from pathlib import Path

import pytest
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.review import ReviewService
from teatree.cli.review.authorize import LiveAuthorization, resolve_live_authorization
from teatree.core.answering.on_behalf_order import authorize_on_behalf
from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX
from teatree.core.models import ConfigSetting, Task, TaskAttempt, Ticket
from teatree.core.models.live_post_approval import LivePostApproval
from teatree.core.models.on_behalf_approval import OnBehalfApproval
from teatree.core.models.ticket_external_review import schedule_external_review
from tests._forge_heads import forge_shows
from tests._merge_request_detail import is_merge_request_detail, open_merge_request
from tests._pr_open_state_stub import pr_open_state
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import (
    OWNED_REPO,
    seed_away_posture,
    seed_forbidding_posture,
    seed_permitting_posture,
)

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = [pytest.mark.django_db]

_runner = CliRunner()


def _write_cfg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    permitting: bool = False,
    user_id: str = "U-OPERATOR",
) -> None:
    ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": user_id}})
    allow_forge_repos(OWNED_REPO)
    if permitting:
        seed_permitting_posture()
    else:
        seed_forbidding_posture()


class TestAuthorizeCommand:
    """``t3 review authorize`` records one durable authorization."""

    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write_cfg(tmp_path, monkeypatch)
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def test_authorize_writes_one_on_behalf_approval(self) -> None:
        result = _runner.invoke(
            app,
            ["review", "authorize", f"{OWNED_REPO}!7", "--approver", "U-OPERATOR"],
        )

        assert result.exit_code == 0, result.output
        assert "OK" in result.output
        # Exactly one durable on-behalf authorization scoped to the MR + post_comment.
        approvals = OnBehalfApproval.objects.filter(target=f"{OWNED_REPO}!7", action="post_comment")
        assert approvals.count() == 1

    def test_authorize_accepts_gitlab_url(self) -> None:
        result = _runner.invoke(
            app,
            [
                "review",
                "authorize",
                f"https://gitlab.com/{OWNED_REPO}/-/merge_requests/7",
                "--approver",
                "U-OPERATOR",
            ],
        )

        assert result.exit_code == 0, result.output
        assert OnBehalfApproval.objects.filter(target=f"{OWNED_REPO}!7", action="post_comment").count() == 1

    def test_authorize_refuses_self_authorizing_agent(self) -> None:
        # The executing coding-agent role can never self-authorize (maker!=checker).
        result = _runner.invoke(
            app,
            ["review", "authorize", f"{OWNED_REPO}!7", "--approver", "coding-agent"],
        )

        assert result.exit_code == 1
        assert "Refused" in result.output
        assert OnBehalfApproval.objects.count() == 0

    def test_authorize_enables_live_post_in_one_step(self) -> None:
        # The whole point: ONE authorize command, then post-comment --live
        # succeeds — no separate approve-live-post step.
        result = _runner.invoke(
            app,
            ["review", "authorize", f"{OWNED_REPO}!7", "--approver", "U-OPERATOR"],
        )
        assert result.exit_code == 0, result.output

        decision = resolve_live_authorization(scope=f"{OWNED_REPO}!7", action="post_comment")
        assert decision.refusal == "", decision


class TestResolveLiveAuthorization:
    """The consolidated helper the live-post path consults."""

    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def test_recorded_authorization_returns_ok(self) -> None:
        _write_cfg(self.tmp_path, self.monkeypatch)
        OnBehalfApproval.record(target=f"{OWNED_REPO}!7", action="post_comment", approver_id="U-OPERATOR")

        assert resolve_live_authorization(scope=f"{OWNED_REPO}!7", action="post_comment").refusal == ""

    def test_a_permitting_posture_returns_ok_without_any_row(self) -> None:
        # Under a posture that lets the owner's voice out no token is needed at all.
        _write_cfg(self.tmp_path, self.monkeypatch, permitting=True)

        assert resolve_live_authorization(scope=f"{OWNED_REPO}!7", action="post_comment").refusal == ""
        assert LivePostApproval.objects.count() == 0
        assert OnBehalfApproval.objects.count() == 0

    def test_no_authorization_returns_actionable_refusal(self) -> None:
        _write_cfg(self.tmp_path, self.monkeypatch)

        error = resolve_live_authorization(scope=f"{OWNED_REPO}!7", action="post_comment").refusal
        assert error != ""
        # Refusal names the single one-step command, not the old two-step dance.
        assert "authorize" in error

    def test_authorization_for_other_mr_does_not_satisfy(self) -> None:
        _write_cfg(self.tmp_path, self.monkeypatch)
        OnBehalfApproval.record(target=f"{OWNED_REPO}!1", action="post_comment", approver_id="U-OPERATOR")

        assert resolve_live_authorization(scope=f"{OWNED_REPO}!2", action="post_comment").refusal != ""


class _OpenMergeRequestAPI:
    """A forge that answers only the merge request's own read, open."""

    @staticmethod
    def get_json(endpoint: str) -> object:
        return open_merge_request() if is_merge_request_detail(endpoint) else {}

    def current_username(self) -> str:
        return "reviewer"

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        return []


class TestPostCommentLiveOneStep:
    """A single ``authorize`` lets ``post-comment --live`` publish (no second command)."""

    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write_cfg(tmp_path, monkeypatch)
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def test_post_comment_live_succeeds_after_one_authorize(self) -> None:
        published: list[tuple[str, int, str]] = []

        def _fake_impl(_self: object, repo: str, mr: int, note: str, **_kwargs: object) -> tuple[str, int]:
            published.append((repo, mr, note))
            return "OK posted note id=1", 0

        # Neutralize the colleague-MR shape + evidence sibling gates so the
        # test isolates the on-behalf/live-post collapse.
        self.monkeypatch.setattr(ReviewService, "_post_comment_impl", _fake_impl)
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_review_shape", lambda **kwargs: "")
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_todo_anchor", lambda **kwargs: "")
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_finding_evidence", lambda **kwargs: "")
        self.monkeypatch.setattr(ReviewService, "_get_api", lambda self: _OpenMergeRequestAPI())

        authorize = _runner.invoke(
            app,
            ["review", "authorize", f"{OWNED_REPO}!7", "--approver", "U-OPERATOR"],
        )
        assert authorize.exit_code == 0, authorize.output

        service = ReviewService(token="t")
        msg, code = service.post_comment(OWNED_REPO, 7, "LGTM, nice work", live=True)

        assert code == 0, msg
        assert published == [(OWNED_REPO, 7, "LGTM, nice work")]

    def test_post_comment_live_blocked_without_authorize(self) -> None:
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_review_shape", lambda **kwargs: "")
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_todo_anchor", lambda **kwargs: "")
        self.monkeypatch.setattr("teatree.cli.review.pre_publish_gates.check_finding_evidence", lambda **kwargs: "")
        self.monkeypatch.setattr(ReviewService, "_get_api", lambda self: object())

        service = ReviewService(token="t")
        msg, code = service.post_comment(OWNED_REPO, 7, "LGTM", live=True)

        assert code == 1
        assert "authorize" in msg


_COLLEAGUE_MR = "https://gitlab.com/acme/colleague-app/-/merge_requests/9"
_REVIEWED_HEAD, _NEW_HEAD = "a" * 40, "b" * 40


def _review_admitted_at(head: str, *, ended: str = "", error: str = "") -> Task:
    """A review the admission let in at *head*, still running, or ended with status *ended* and attempt *error*."""
    ticket = Ticket.objects.create(issue_url=_COLLEAGUE_MR, role=Ticket.Role.REVIEWER)
    with pr_open_state(PrOpenState.OPEN):
        task = schedule_external_review(ticket, head_sha=head)
    assert isinstance(task, Task), task
    if ended:
        Task.objects.filter(pk=task.pk).update(status=ended)
    if error:
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=error)
    return task


def _live_post() -> LiveAuthorization:
    return resolve_live_authorization(scope="acme/colleague-app!9", action="post_comment")


class TestALiveColleagueReviewPostsWithNoGoAhead:
    """A review going on at the forge's current head needs no token beside a preset that lets it out; nothing else."""

    @pytest.fixture(autouse=True)
    def _colleague_reviews_let_out_by_name(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": "U-OPERATOR"}})
        seed_away_posture("colleague_pr_review")

    def test_a_review_going_on_at_the_current_head_needs_no_token(self) -> None:
        _review_admitted_at(_REVIEWED_HEAD)
        forge_shows(_COLLEAGUE_MR, head=_REVIEWED_HEAD)

        assert (_live_post().refusal, _live_post().token_required) == ("", False)

    def test_a_later_head_ends_it(self) -> None:
        _review_admitted_at(_REVIEWED_HEAD)
        forge_shows(_COLLEAGUE_MR, head=_NEW_HEAD)

        assert _live_post().token_required

    @pytest.mark.parametrize(
        ("ended", "error", "verdict_at_head"),
        [
            (Task.Status.FAILED, "the session died", False),
            (Task.Status.FAILED, f"{CANCELLED_PREFIX}dropped by hand", True),
            (Task.Status.COMPLETED, "", True),
        ],
        ids=["its session died", "it was cancelled", "it settled with its verdict"],
    )
    def test_a_run_that_ended_ends_it(self, ended: str, error: str, *, verdict_at_head: bool) -> None:
        _review_admitted_at(_REVIEWED_HEAD, ended=ended, error=error)
        forge_shows(_COLLEAGUE_MR, head=_REVIEWED_HEAD, reviewed_by_factory=verdict_at_head)

        assert _live_post().token_required

    def test_an_operator_hold_still_holds_it_and_names_no_approval_to_ask_for(self) -> None:
        _review_admitted_at(_REVIEWED_HEAD)
        seed_forbidding_posture()
        forge_shows(_COLLEAGUE_MR, head=_REVIEWED_HEAD)

        decision = _live_post()

        assert decision.refusal
        assert "authorize" not in decision.refusal
        assert "approve" not in decision.refusal

    def test_a_recorded_yes_for_the_merge_request_posts_under_an_operator_hold(self) -> None:
        _review_admitted_at(_REVIEWED_HEAD)
        seed_forbidding_posture()
        forge_shows(_COLLEAGUE_MR, head=_REVIEWED_HEAD)
        authorize_on_behalf("acme/colleague-app!9", ["post_comment"], "slack:U0ADMIN")

        assert (_live_post().refusal, _live_post().token_required) == ("", False)
