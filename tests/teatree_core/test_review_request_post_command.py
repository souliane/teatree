"""``review_request_post`` — sanctioned authorized review-request post.

One classifier-legible command that runs
the live-channel dedup, requires a recorded approval, then
posts. These tests mock ONLY the network boundary (the messaging backend
``post_message``/``get_permalink`` and the live-read guard) — the
approval/audit bookkeeping and the Risk-c orphan-claim rollback run for
real against the DB.
"""

import contextlib
import io
import json
import os
import shlex
import shutil
import tempfile
from collections.abc import Generator, Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.test import TestCase
from typer.testing import CliRunner

from teatree.cli import app
from teatree.core.backend_protocols import DraftState
from teatree.core.egress_transport import EgressKind, suppress_on_behalf_egress
from teatree.core.gates.review_request_guard import GuardDecision, GuardTarget
from teatree.core.intake.e2e_workitem import record_run
from teatree.core.models import (
    ConfigSetting,
    MergeClear,
    OnBehalfApproval,
    OnBehalfAudit,
    PullRequest,
    ReviewEvidence,
    ReviewRequestPost,
    SendAudit,
    Ticket,
)
from teatree.core.on_behalf_egress import EgressAttempt, observe_on_behalf_egress
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.pr_message import PrMessage
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory, ReviewRoute
from teatree.core.send_proxy import REDACTION_PLACEHOLDER
from tests._review_group import REVIEW_REQUEST_MENTION, review_request_mention
from tests._send_gate import allow_slack_channels
from tests.factories import clean_review_at
from tests.teatree_core._on_behalf_gate_helpers import posture_forbids_cm, posture_permits_cm

_MR_URL = "https://gitlab.com/org/repo/-/merge_requests/385"
_TARGET = GuardTarget(channel_id="C_REVIEW", channel_name="review-channel", token="xoxp")
_CMD = "teatree.core.management.commands.review_request_post"
_FORGE = "teatree.core.backend_factory.code_host_from_overlay"
_SHA = "a" * 40


class _DraftProbeHost:
    def __init__(self, answer: DraftState | Exception, *, title: str = "fix(scope): thing", head: str = _SHA) -> None:
        self._answer = answer
        self.title = title
        self.head = head

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer

    def current_user(self) -> str:
        return "souliane"

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[dict[str, object]]:
        del author, updated_after
        return [
            {
                "web_url": _MR_URL,
                "title": "fix(scope): thing",
                "sha": self.head,
                "head_pipeline": {"sha": self.head, "status": "success"},
            }
        ]

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        del repo, pr_iid
        return []

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        del slug, pr_id
        return self.head

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage:
        del slug, pr_id
        return PrMessage(title=self.title, body=f"{self.title}\n\n## What\nThe thing.\n\n## Why\nIt broke.")


@pytest.fixture(autouse=True)
def _forge_answers_non_draft() -> Iterator[None]:
    """Default every case to a forge that CONFIRMS the MR is not a draft.

    The draft gate fails closed, so with no forge to answer, every post here
    would refuse ``draft_state_unknown`` and drown the behaviour under test.
    Draft-gate cases re-patch this same target with their own host.
    """
    with (
        patch(_FORGE, return_value=_DraftProbeHost(DraftState.NOT_DRAFT)),
        patch(f"{_CMD}._owner_authorship", return_value=True, create=True),
    ):
        yield


class _FakeBackend:
    """Minimal SlackBotBackend stand-in: records the one post, no network."""

    def __init__(self) -> None:
        self.posts: list[dict[str, str]] = []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ok": True, "ts": "1.23"}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        self.as_bot = as_bot
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://team.slack.com/archives/{channel}/p{ts.replace('.', '')}"


class _BodyReturningBackend:
    """Slack hands an API-level failure back as a body — it does not raise."""

    def __init__(self, response: dict[str, object]) -> None:
        self.response = response
        self.posts: list[dict[str, str]] = []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return self.response

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        self.as_bot = as_bot
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return ""


class _RaisingBackend:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        _ = (channel, text, thread_ts)
        raise self.error

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        self.as_bot = as_bot
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return ""


@pytest.fixture(autouse=True)
def _cli_overlay_pin() -> Iterator[None]:
    """Run every case as the ``t3 <overlay>`` bridge does, with the overlay pinned.

    The pin is what attributes the ``ReviewRequestPost`` row the nag, the resume and
    the merge-react select by, so a suite without it exercises a shape the bridge
    never produces. The cases about attribution itself patch ``overlay_for_mr_url``
    over the pin.
    """
    registered = get_all_overlays()
    with (
        patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-acme"}),
        patch(
            "teatree.core.overlay_loader._discover_overlays",
            return_value={**registered, "t3-acme": registered["t3-teatree"]},
        ),
    ):
        yield


def _invoke(*args: str) -> tuple[int, str]:
    clean_review_at(_MR_URL, _SHA)
    buf = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf):
        try:
            call_command("review_request_post", "--mr-url", _MR_URL, "--approver", "souliane", *args)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, buf.getvalue()


def _run(*extra: str, supply_gate_evidence: bool = True) -> tuple[int, dict[str, object]]:
    """Call the command, capture exit code + the machine-legible dict it prints."""
    args = list(extra)
    if supply_gate_evidence:
        if "--ticket-id" in args:
            ticket = Ticket.objects.get(pk=int(args[args.index("--ticket-id") + 1]))
        else:
            ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
            args.extend(("--ticket-id", str(ticket.pk)))
        if "--head-sha" not in args:
            args.extend(("--head-sha", _SHA))
        ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        if ticket.state in {
            Ticket.State.SELF_REVIEWED,
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
        } and not ReviewEvidence.objects.has_cold_review(ticket):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="reviewer-bob",
                verdict="merge_safe",
                head_sha=_SHA,
            )
    code, out = _invoke(*args)
    # The dict line is the last JSON object printed.
    payload: dict[str, object] = {}
    for raw in out.splitlines():
        line = raw.strip()
        if line.startswith("{"):
            payload = json.loads(line)
    return code, payload


class _DataDirMixin:
    """Isolate ``T3_DATA_DIR`` to a tmp dir for tests whose path posts."""

    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(_TARGET.channel_id)
        self._tmp = Path(tempfile.mkdtemp())
        self._prev_data_dir = os.environ.get("T3_DATA_DIR")
        os.environ["T3_DATA_DIR"] = str(self._tmp)

    def tearDown(self) -> None:
        if self._prev_data_dir is None:
            os.environ.pop("T3_DATA_DIR", None)
        else:
            os.environ["T3_DATA_DIR"] = self._prev_data_dir
        shutil.rmtree(self._tmp, ignore_errors=True)
        super().tearDown()


def _routed_to(route: ReviewRoute):
    return patch("teatree.core.review.review_route.review_route_for_slug", return_value=route)


class TestFactoryReviewedRepoIsRefusedFirst(_DataDirMixin, TestCase):
    """A repo the factory reviews itself is refused ahead of every other gate.

    Every gate below decides whether THIS attempt may post; the route says no
    attempt ever may — so it costs no channel resolve, no forge probe, no
    attestation, and above all no ``ReviewRequestPost`` claim, whose orphan would
    wedge every later post for the MR on ``already_claimed``.
    """

    def test_refuses_with_exit_two_and_takes_no_claim(self) -> None:
        backend = _FakeBackend()

        with _routed_to(ReviewedByFactory.THE_FACTORY), patch(f"{_CMD}.messaging_from_overlay", return_value=backend):
            code, payload = _run()

        assert code == 2
        assert payload["action"] == "refused"
        assert payload["reason"] == "factory_reviewed_repo"
        assert payload["mr_url"] == _MR_URL
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0


class TestReviewRequestOwnerAuthorship(_DataDirMixin, TestCase):
    def test_colleague_authorship_refuses_before_dedup_claim(self) -> None:
        backend = _FakeBackend()
        with (
            patch(f"{_CMD}._owner_authorship", return_value=False),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request") as claim,
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 2
        assert payload["reason"] == "foreign_author"
        claim.assert_not_called()
        assert backend.posts == []

    def test_unknown_authorship_refuses_before_dedup_claim(self) -> None:
        with (
            patch(f"{_CMD}._owner_authorship", return_value=None),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request") as claim,
        ):
            code, payload = _run()

        assert code == 2
        assert payload["reason"] == "authorship_unreadable"
        claim.assert_not_called()

    def test_owner_authorship_reaches_the_existing_guard(self) -> None:
        backend = _FakeBackend()
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")) as claim,
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 0, payload
        claim.assert_called_once()
        assert len(backend.posts) == 1

    def test_refuses_ahead_of_the_anti_vacuity_gate_and_the_channel_resolve(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)

        with (
            _routed_to(ReviewedByFactory.THE_FACTORY),
            patch(
                f"{_CMD}.resolve_guard_target",
                side_effect=AssertionError("the channel must not resolve for a factory-reviewed repo"),
            ),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["reason"]) == (2, "factory_reviewed_repo")

    def test_a_repo_routed_to_a_channel_resolves_that_channel_and_posts(self) -> None:
        """The control: a repository with a channel must reach the ordinary post path, on its own channel."""
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()

        with (
            _routed_to(ReviewChannel("review-channel", "C_REVIEW")),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET) as resolve,
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 0, payload
        assert payload["action"] == "post"
        assert resolve.call_args.args == ("C_REVIEW", "review-channel")
        assert len(backend.posts) == 1


class TestReviewRequestPostWaitsForE2EEvidence(_DataDirMixin, TestCase):
    """A UI ticket's open MR gets its review request without its e2e run: the run gates the merge and the state."""

    def _ui_ticket(self) -> Ticket:
        return Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED, repos=["frontend"])

    def _post(self, ticket: Ticket, backend: "_FakeBackend") -> tuple[int, dict[str, object]]:
        with (
            patch("teatree.core.gates.dod_gate.frontend_repos_for_overlay", return_value=["frontend"]),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            return _run("--ticket-id", str(ticket.pk))

    def test_the_review_request_goes_out_without_the_run_and_the_state_waits_for_it(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = self._ui_ticket()

        with patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")):
            code, payload = self._post(ticket, backend)

        ticket.refresh_from_db()
        assert (code, payload["action"]) == (0, "post")
        assert len(backend.posts) == 1
        assert ticket.state == Ticket.State.PR_OPENED

    def test_exactly_one_review_request_once_the_run_is_recorded(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = self._ui_ticket()
        record_run(ticket, result="green", per_repo_shas={"frontend": "sha"}, env="local")

        with patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")):
            first_code, first = self._post(ticket, backend)
        second_code, second = self._post(ticket, backend)

        assert (first_code, first["action"]) == (0, "post")
        assert second["action"] != "post", second_code
        assert len(backend.posts) == 1


def _cold_reviewed_ticket() -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    ReviewEvidence.record(
        ticket=ticket,
        kind=ReviewEvidence.Kind.COLD_REVIEW,
        reviewer_identity="reviewer-bob",
        verdict="merge_safe",
        head_sha=_SHA,
    )
    return ticket


class TestReviewRequestPostAntiVacuityGate(_DataDirMixin, TestCase):
    """The gate refuses before any dedup claim or wire call."""

    def test_a_missing_attestation_holds_nothing_and_queues_the_attesting_review(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = _cold_reviewed_ticket()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert (code, payload["action"]) == (0, "post")
        assert len(backend.posts) == 1
        assert ticket.tasks.filter(phase="reviewing", execution_reason__contains=_SHA).count() == 1

    def test_the_request_reads_the_review_of_the_forges_live_head_not_the_one_it_was_given(self) -> None:
        ticket = _cold_reviewed_ticket()
        pushed = "b" * 40
        with (
            patch(_FORGE, return_value=_DraftProbeHost(DraftState.NOT_DRAFT, head=pushed)),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert (code, payload["reason"]) == (2, "awaiting_cold_review")
        assert pushed[:12] in str(payload["detail"])

    def test_allows_with_bound_attestation(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        ticket.record_anti_vacuity_attestation(_SHA, "AC1-3 mapped", ["tests/x.py::test_y"])
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert code == 0, payload
        assert payload["action"] == "post"
        assert len(backend.posts) == 1

    def test_documented_cli_command_posts_with_ticket_and_head(self) -> None:
        clean_review_at(_MR_URL, _SHA)
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        documented = next(
            line
            for line in (Path(__file__).parents[2] / "skills/review-request/SKILL.md").read_text().splitlines()
            if line.startswith("t3 review-request post --mr-url")
        )
        argv = shlex.split(
            documented.replace("<PR_URL>", _MR_URL)
            .replace("<user-id>", "souliane")
            .replace("<ticket-id>", str(ticket.pk))
            .replace("<full-40-char-head-sha>", _SHA)
            .replace("<type(scope): description>", "fix(scope): thing")
        )[1:]
        backend = _FakeBackend()

        def run_command(*args: str, overlay_name: str) -> None:
            assert overlay_name
            call_command(*args)

        with (
            patch("teatree.cli.review.request._overlay_name_for_mr", return_value="t3-acme"),
            patch("teatree.cli.review.request.managepy_core", side_effect=run_command),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            result = CliRunner().invoke(app, argv)

        assert result.exit_code == 0, result.output
        assert '"action": "post"' in result.output
        assert len(backend.posts) == 1


class TestReviewRequestPostTicketScope(_DataDirMixin, TestCase):
    """The ticket gates read the ticket that owns the merge request; an unowned one skips them."""

    @contextlib.contextmanager
    def _postable(self, backend: _FakeBackend) -> Generator[None]:
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            yield

    def _approve(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")

    def _owning_ticket(
        self, *, state: str = Ticket.State.REVIEW_REQUESTED, attested: bool = True, reviewed: bool = True
    ) -> Ticket:
        ticket = Ticket.objects.create(
            overlay="t3-teatree", state=state, issue_url="https://gitlab.com/org/repo/-/issues/17"
        )
        PullRequest.objects.create(ticket=ticket, url=_MR_URL, repo="org/repo", iid="385")
        if attested:
            ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        if reviewed:
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="reviewer-bob",
                verdict="merge_safe",
                head_sha=_SHA,
            )
        return ticket

    def test_a_merge_request_no_ticket_owns_posts_without_a_ticket_id(self) -> None:
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["action"]) == (0, "post"), payload
        assert len(backend.posts) == 1

    def test_a_merge_request_no_ticket_owns_still_needs_the_approval(self) -> None:
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["reason"]) == (2, "on_behalf_not_approved")
        assert backend.posts == []

    def test_a_draft_merge_request_no_ticket_owns_is_refused_as_a_draft(self) -> None:
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend), patch(_FORGE, return_value=_DraftProbeHost(DraftState.DRAFT)):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["reason"]) == (2, "draft_mr")
        assert backend.posts == []

    def test_the_owning_ticket_gets_its_attesting_review_queued_when_no_ticket_id_is_given(self) -> None:
        ticket = self._owning_ticket(attested=False)
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["action"]) == (0, "post")
        assert ticket.tasks.filter(phase="reviewing", execution_reason__contains=_SHA).count() == 1

    def test_the_owning_ticket_posts_on_the_review_of_the_live_head_with_no_head_sha_given(self) -> None:
        self._owning_ticket(attested=False)
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, _out = _invoke()

        assert code == 0
        assert len(backend.posts) == 1

    def test_an_explicit_ticket_id_wins_over_the_ticket_that_owns_the_merge_request(self) -> None:
        self._owning_ticket(state=Ticket.State.CODED, attested=False, reviewed=False)
        explicit = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--ticket-id", str(explicit.pk))

        assert (code, payload["action"]) == (0, "post"), payload
        assert len(backend.posts) == 1

    def test_a_whitespace_only_ticket_id_behaves_as_omitted(self) -> None:
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--ticket-id", " ", "--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["action"]) == (0, "post"), payload
        assert len(backend.posts) == 1

    def test_the_owning_ticket_must_be_reviewed_when_no_ticket_id_is_given(self) -> None:
        self._owning_ticket(state=Ticket.State.CODED, reviewed=False)
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["reason"]) == (2, "ticket_not_reviewed")
        assert backend.posts == []

    def test_a_fully_evidenced_owning_ticket_posts_and_files_the_permalink_under_it(self) -> None:
        self._owning_ticket()
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["action"]) == (0, "post"), payload
        assert (self._tmp / "tickets" / "17" / "mr_review_messages.json").exists()

    def test_a_ticket_found_only_through_its_merge_clear_is_still_gated(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        MergeClear.objects.create(
            ticket=ticket,
            pr_id=385,
            slug="org/repo",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        self._approve()
        backend = _FakeBackend()

        with self._postable(backend):
            code, payload = _run("--head-sha", _SHA, supply_gate_evidence=False)

        assert (code, payload["reason"]) == (2, "ticket_not_reviewed")
        assert backend.posts == []

    def test_the_cli_posts_a_merge_request_with_no_ticket_flags(self) -> None:
        self._approve()
        clean_review_at(_MR_URL, _SHA)
        backend = _FakeBackend()

        def run_command(*args: str, overlay_name: str) -> None:
            assert overlay_name
            call_command(*args)

        with (
            self._postable(backend),
            patch("teatree.cli.review.request._overlay_name_for_mr", return_value="t3-acme"),
            patch("teatree.cli.review.request.managepy_core", side_effect=run_command),
        ):
            result = CliRunner().invoke(
                app, ["review-request", "post", "--mr-url", _MR_URL, "--approver", "souliane", "--head-sha", _SHA]
            )

        assert result.exit_code == 0, result.output
        assert '"action": "post"' in result.output
        assert len(backend.posts) == 1


class TestReviewRequestPostReviewedStateGate(_DataDirMixin, TestCase):
    """A broadcast requires a reviewed ticket with evidence."""

    def test_refused_when_ticket_not_reviewed_and_takes_no_claim(self) -> None:
        backend = _FakeBackend()
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.CODED)
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert code == 2
        assert payload["reason"] == "ticket_not_reviewed"
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_refused_when_the_ticket_id_names_no_ticket(self) -> None:
        with patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET):
            code, payload = _run("--ticket-id", "999999", "--head-sha", _SHA, supply_gate_evidence=False)
        assert code == 2
        assert payload["reason"] == "ticket_not_reviewed"

    def test_allows_reviewed_ticket_with_evidence(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.SELF_REVIEWED)
        ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert code == 0, payload
        assert payload["action"] == "post"
        assert len(backend.posts) == 1

    def test_allows_in_review_ticket_with_evidence(self) -> None:
        # PR-08b wave-2 audit: the ENABLED gate exercised end-to-end with the
        # REALISTIC broadcast-time state (REVIEW_REQUESTED — the FSM advanced
        # review → ship → request_review before the request broadcast fires).
        # RED on the pre-fix strict ``state == SELF_REVIEWED`` gate: the command
        # refused with reason ``ticket_not_reviewed`` and posted nothing.
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk), "--head-sha", _SHA, supply_gate_evidence=False)
        assert code == 0, payload
        assert payload["action"] == "post"
        assert len(backend.posts) == 1


class TestReviewRequestPostOverlayResolution(_DataDirMixin, TestCase):
    """The post resolves the MR's owning overlay, exactly as ``check`` does.

    ``review_request_check`` was taught to thread the URL-owning overlay so the
    in-process MCP surface (no ``T3_OVERLAY_NAME``, every overlay registered)
    stops answering ``no_review_channel_or_token`` on a perfectly postable
    channel. The POST half kept calling ``resolve_guard_target()`` bare, so on
    that same surface the guard's swallowed ``Multiple overlays found`` turned a
    real broadcast into the "channel unpostable — forward it yourself" DM.
    The two halves must resolve the same overlay for the same MR.
    """

    def test_threads_the_url_owning_overlay_into_guard_draft_and_messaging(self) -> None:
        seen: dict[str, object] = {}
        backend = _FakeBackend()
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")

        def _guard(*_channel: object, **kw: object) -> GuardTarget:
            seen["guard"] = kw.get("overlay_name")
            return _TARGET

        def _draft(mr_url: str, *, overlay_name: str = "") -> str:
            _ = mr_url
            seen["draft"] = overlay_name
            return ""

        def _messaging(name: str | None = None) -> _FakeBackend:
            seen["messaging"] = name
            return backend

        with (
            patch.dict(os.environ),
            patch(f"{_CMD}.overlay_for_mr_url", return_value="t3-acme"),
            patch(f"{_CMD}.resolve_guard_target", side_effect=_guard),
            patch(f"{_CMD}.draft_refusal_reason", side_effect=_draft),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", side_effect=_messaging),
        ):
            os.environ.pop("T3_OVERLAY_NAME", None)
            code, payload = _run()

        assert code == 0, payload
        assert payload["action"] == "post"
        assert seen == {"guard": "t3-acme", "draft": "t3-acme", "messaging": "t3-acme"}

    def test_an_unattributable_url_refuses_rather_than_writing_an_orphan_row(self) -> None:
        # The nag, the resume and the merge-react all select by concrete overlay name,
        # so a row written with overlay="" is invisible to every one of them forever —
        # and the 0102 backfill fills NULL, never "".
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()

        with (
            patch(f"{_CMD}.overlay_for_mr_url", return_value=""),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 2, payload
        assert payload["action"] == "refused"
        assert payload["reason"] == "overlay_unattributable"
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_the_cli_overlay_pin_is_recorded_on_the_claim_and_the_post(self) -> None:
        seen: dict[str, object] = {}
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")

        def _claim(**kw: object) -> GuardDecision:
            seen["claim"] = kw.get("overlay")
            return GuardDecision(action="post")

        with (
            patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-acme"}),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.draft_refusal_reason", return_value=""),
            patch(f"{_CMD}.should_post_review_request", side_effect=_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=_FakeBackend()),
        ):
            code, payload = _run()

        assert code == 0, payload
        assert seen["claim"] == "t3-acme"
        assert ReviewRequestPost.objects.get(mr_url=_MR_URL).overlay == "t3-acme"


class TestReviewRequestPostDedup(TestCase):
    def test_no_review_channel_or_token_falls_back_to_draft_dm(self) -> None:
        """Unpostable Connect channel → draft DM, not silent suppress."""
        notified: list[dict[str, str]] = []

        def _capture_notify(text: str, *, kind: object, idempotency_key: str, **_kw: object) -> bool:
            notified.append({"text": text, "idempotency_key": idempotency_key})
            return True

        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=None),
            patch("teatree.core.notify.notify_user", side_effect=_capture_notify),
        ):
            code, payload = _run()
        assert code == 0
        assert payload["action"] == "draft"
        assert payload["reason"] == "no_review_channel_or_token"
        assert payload["mr_url"] == _MR_URL
        # The bot must DM the user with the review request text so they can
        # forward it manually to the review channel.
        assert len(notified) == 1
        assert _MR_URL in notified[0]["text"]

    def test_failed_dm_fallback_emits_suppress_not_draft(self) -> None:
        """Failed DM fallback must emit action=suppress, not action=draft.

        When ``notify_user`` returns ``False`` (no backend / no user_id),
        the review request notification never reached anyone. Emitting
        ``action=draft`` in that case is the same silent loss. The correct outcome is ``action=suppress`` so the caller
        knows the notification did not land.
        """
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=None),
            patch("teatree.core.notify.notify_user", return_value=False),
        ):
            code, payload = _run()
        assert code == 0
        # notify_user returned False → the DM was not delivered → suppress,
        # not draft.  This assertion is RED on the pre-fix code (which always
        # emits action=draft).
        assert payload["action"] == "suppress"
        assert payload["reason"] == "no_review_channel_or_token"
        assert payload["mr_url"] == _MR_URL

    def test_dedup_suppress_does_not_post(self) -> None:
        backend = _FakeBackend()
        decision = GuardDecision(
            action="suppress",
            permalink="https://team.slack.com/archives/C/p1",
            author="U_HUMAN",
            reason="already_posted",
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=decision),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()
        assert code == 0
        assert payload["action"] == "suppress"
        assert payload["reason"] == "already_posted"
        assert payload["permalink"] == "https://team.slack.com/archives/C/p1"
        assert backend.posts == []


class TestReviewRequestPostMissingApproval(_DataDirMixin, TestCase):
    """Risk-c regression: a refusal must NOT leave an orphan claim wedging future posts."""

    @pytest.fixture(autouse=True)
    def _gate_on(self) -> Iterator[None]:
        # The shipped autonomy collapses an unset mode to IMMEDIATE; this
        # case is about the gate BLOCKING, so it pins the mode it exercises.
        with posture_forbids_cm():
            yield

    def test_refuses_without_approval_and_rolls_back_claim(self) -> None:
        backend = _FakeBackend()
        # Real guard would claim ReviewRequestPost; mock it to the post verdict
        # AND take the real claim so the rollback path is exercised.

        def _real_claim(*, mr_url: str, target: GuardTarget, overlay: str) -> GuardDecision:
            ReviewRequestPost.objects.create(
                mr_url=mr_url,
                slack_channel_id=target.channel_id,
                slack_thread_ts="",
                overlay=overlay,
            )
            return GuardDecision(action="post")

        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=_real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 2
        assert payload["action"] == "refused"
        assert payload["reason"] == "on_behalf_not_approved"
        assert backend.posts == []
        assert OnBehalfAudit.objects.count() == 0
        # Risk-c: the just-created claim is rolled back — no orphan row.
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_refusal_message_names_approve_on_behalf_command(self) -> None:
        clean_review_at(_MR_URL, _SHA)
        backend = _FakeBackend()
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        ticket.record_anti_vacuity_attestation(_SHA, "ACs checked against diff", [], no_new_tests=True)
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )

        def _real_claim(*, mr_url: str, target: GuardTarget, overlay: str) -> GuardDecision:
            ReviewRequestPost.objects.create(
                mr_url=mr_url,
                slack_channel_id=target.channel_id,
                slack_thread_ts="",
                overlay=overlay,
            )
            return GuardDecision(action="post")

        buf = io.StringIO()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=_real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
            contextlib.redirect_stdout(buf),
            pytest.raises(SystemExit),
        ):
            call_command(
                "review_request_post",
                "--mr-url",
                _MR_URL,
                "--approver",
                "souliane",
                "--ticket-id",
                str(ticket.pk),
                "--head-sha",
                _SHA,
            )
        text = buf.getvalue()
        assert "t3 review approve-on-behalf" in text
        assert "review_request_post" in text

    def test_subsequent_approved_call_succeeds_after_refusal(self) -> None:
        """After a refusal rolled back the claim, a now-approved retry must POST.

        This is the Risk-c proof: if the orphan claim were NOT rolled back,
        the guard's second ``get_or_create`` would return ``created=False``
        and the retry would wrongly suppress forever.
        """
        backend = _FakeBackend()

        def _real_claim(*, mr_url: str, target: GuardTarget, overlay: str) -> GuardDecision:
            _, created = ReviewRequestPost.objects.get_or_create(
                mr_url=mr_url,
                defaults={"slack_channel_id": target.channel_id, "slack_thread_ts": "", "overlay": overlay},
            )
            return (
                GuardDecision(action="post") if created else GuardDecision(action="suppress", reason="already_claimed")
            )

        # 1st call: no approval → refuse + rollback.
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=_real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code1, _ = _run()
        assert code1 == 2
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

        # 2nd call: approval recorded → must POST, not suppress on a stale claim.
        OnBehalfApproval.record(
            target="https://gitlab.com/org/repo/-/merge_requests/385",
            action="review_request_post",
            approver_id="souliane",
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=_real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code2, payload2 = _run()
        assert code2 == 0, payload2
        assert payload2["action"] == "post"
        assert len(backend.posts) == 1


class TestReviewRequestPostHappyPath(_DataDirMixin, TestCase):
    @pytest.fixture(autouse=True)
    def _gate_on(self) -> Iterator[None]:
        # The shipped autonomy collapses an unset mode to IMMEDIATE; this
        # case is about the gate BLOCKING, so it pins the mode it exercises.
        with posture_forbids_cm():
            yield

    def test_records_consumes_audits_and_persists(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/org/repo/-/issues/385",
        )
        OnBehalfApproval.record(
            target=_MR_URL,
            action="review_request_post",
            approver_id="souliane",
        )
        backend = _FakeBackend()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(
                f"{_CMD}.should_post_review_request",
                return_value=GuardDecision(action="post"),
            ),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk))

        assert code == 0
        assert payload["action"] == "post"
        assert payload["mr_url"] == _MR_URL
        # exactly one post, "<title> <MR_URL>" message format
        assert len(backend.posts) == 1
        assert backend.posts[0]["text"] == f"fix(scope): thing {_MR_URL}"
        assert backend.posts[0]["channel"] == "C_REVIEW"
        # approval consumed, one audit
        approval = OnBehalfApproval.objects.get()
        assert approval.consumed_at is not None
        assert OnBehalfAudit.objects.count() == 1
        # permalink persisted to mr_review_messages.json with the schema
        cache = self._tmp / "tickets" / "385" / "mr_review_messages.json"
        data = json.loads(cache.read_text())
        assert _MR_URL in data
        assert data[_MR_URL]["channel"] == "C_REVIEW"
        assert data[_MR_URL]["permalink"].startswith("https://team.slack.com/archives/C_REVIEW/")

    def test_a_preview_decides_the_same_post_and_makes_none_of_it(self) -> None:
        """The control is the case above: the same gates, a real post and a persisted permalink."""
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/org/repo/-/issues/385",
        )
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        attempts: list[EgressAttempt] = []

        def _preview(_target: str, _action: str, _kind: EgressKind) -> dict[str, object]:
            return {"ok": True, "ts": "dry-run"}

        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
            suppress_on_behalf_egress(_preview),
            observe_on_behalf_egress(attempts.append),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk))

        assert (code, payload["action"]) == (0, "post")
        assert backend.posts == []
        assert [(a.action, a.outcome.value, a.channel) for a in attempts] == [
            ("review_request_post", "posted", "C_REVIEW")
        ]
        assert not list(self._tmp.rglob("mr_review_messages.json"))

    def test_draft_mr_refused_before_claim(self) -> None:
        """A draft MR refuses ``draft_mr`` (exit 2) BEFORE any dedup claim row is taken."""
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        with (
            patch(_FORGE, return_value=_DraftProbeHost(DraftState.DRAFT)),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 2, payload
        assert payload["action"] == "refused"
        assert payload["reason"] == "draft_mr"
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_unknown_draft_state_refuses_instead_of_posting(self) -> None:
        """An UNANSWERABLE draft probe must refuse, never post (fail CLOSED).

        The probe raises the exact live failure — the ``glab`` binary is absent
        from the deploy image — so a genuinely-DRAFT MR the user marked draft to
        HOLD a review-request batch reads as "not a draft" and the batch fires.
        This drives the gate through the real ``draft_state`` code path (only
        ``code_host_from_overlay`` is patched), so a swallowed probe error
        surfaces here as a post rather than a refusal.
        """
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        missing_cli = FileNotFoundError(2, "No such file or directory", "glab")

        with (
            patch(_FORGE, return_value=_DraftProbeHost(missing_cli)),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 2, payload
        assert payload["action"] == "refused"
        assert payload["reason"] == "draft_state_unknown"
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_permalink_filed_under_ticket_iid_not_mr_iid(self) -> None:
        """The review-message cache is keyed by the TICKET iid, never the MR iid.

        ``_MR_URL`` ends in ``/385`` (the MR iid); the owning ticket is issue
        ``17``. The permalink must land under ``tickets/17/``, not ``tickets/385/``.
        """
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/org/repo/-/issues/17",
        )
        assert ticket.issue_number == "17"
        PullRequest.objects.create(ticket=ticket, url=_MR_URL, repo="org/repo", iid="385")
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        backend = _FakeBackend()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run("--ticket-id", str(ticket.pk))

        assert code == 0, payload
        assert (self._tmp / "tickets" / "17" / "mr_review_messages.json").exists()
        assert not (self._tmp / "tickets" / "385" / "mr_review_messages.json").exists()

    def test_second_call_with_consumed_approval_refuses(self) -> None:
        OnBehalfApproval.record(
            target=_MR_URL,
            action="review_request_post",
            approver_id="souliane",
        )
        backend = _FakeBackend()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(
                f"{_CMD}.should_post_review_request",
                return_value=GuardDecision(action="post"),
            ),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code1, _ = _run()
            code2, payload2 = _run()

        assert code1 == 0
        assert code2 == 2
        assert payload2["action"] == "refused"
        assert OnBehalfAudit.objects.count() == 1

    def test_the_configured_mention_precedes_the_live_title(self) -> None:
        with review_request_mention("t3-acme"):
            posted = self._post_live_title()

        assert posted == f"{REVIEW_REQUEST_MENTION} fix(scope): thing {_MR_URL}"

    def test_the_live_title_is_posted_whatever_the_title_argument_says(self) -> None:
        assert self._post_live_title() == f"fix(scope): thing {_MR_URL}"

    def _post_live_title(self) -> str:
        OnBehalfApproval.record(
            target=_MR_URL,
            action="review_request_post",
            approver_id="souliane",
        )
        backend = _FakeBackend()
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(
                f"{_CMD}.should_post_review_request",
                return_value=GuardDecision(action="post"),
            ),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = _run()

        assert code == 0
        assert payload["action"] == "post"
        return backend.posts[0]["text"]

    def test_iid_falls_back_to_last_segment_for_non_numeric_url(self) -> None:
        from teatree.core.management.commands.review_request_post import _iid_from_mr

        non_numeric = "https://github.com/org/repo/pull/feature-branch"
        assert _iid_from_mr(non_numeric) == "feature-branch"

    def test_no_messaging_backend_suppresses_without_post(self) -> None:
        OnBehalfApproval.record(
            target=_MR_URL,
            action="review_request_post",
            approver_id="souliane",
        )
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(
                f"{_CMD}.should_post_review_request",
                return_value=GuardDecision(action="post"),
            ),
            patch(f"{_CMD}.messaging_from_overlay", return_value=None),
        ):
            code, payload = _run()

        assert code == 0
        assert payload["action"] == "suppress"
        assert payload["reason"] == "no_messaging_backend"
        # No backend → no post → the approval is NOT consumed. The
        # non-consuming peek lets a real post later reuse it; nothing is burned
        # and no audit lies about a post that never happened.
        assert OnBehalfAudit.objects.count() == 0
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=False).count() == 0


class TestReviewRequestPostFinalizesClaim(_DataDirMixin, TestCase):
    """A successful post must finalize the guard's claim row.

    ``should_post_review_request`` takes the ``ReviewRequestPost``
    ``get_or_create`` claim before the post (``slack_thread_ts=""``,
    ``done_at`` unset). If the command never stamps the thread ts after a
    successful post, the row keeps the *unposted-orphan* shape
    ``_claim_or_reclaim`` reclaims once older than ``_CLAIM_RACE_WINDOW``
    — a later re-attempt posts a duplicate to the review channel. After a successful post the row must carry the
    posted thread ts so it can never be reclaimed as an orphan.
    """

    def _post_with_real_claim(self) -> _FakeBackend:
        """Run the happy path with the guard's *real* ``get_or_create`` claim."""
        OnBehalfApproval.record(
            target=_MR_URL,
            action="review_request_post",
            approver_id="souliane",
        )
        backend = _FakeBackend()

        def _real_claim(*, mr_url: str, target: GuardTarget, overlay: str) -> GuardDecision:
            ReviewRequestPost.objects.get_or_create(
                mr_url=mr_url,
                defaults={"slack_channel_id": target.channel_id, "slack_thread_ts": "", "overlay": overlay},
            )
            return GuardDecision(action="post")

        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=_real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            code, payload = self._run_or_fail()
        assert code == 0, payload
        assert payload["action"] == "post"
        return backend

    @staticmethod
    def _run_or_fail() -> tuple[int, dict[str, object]]:
        return _run()

    def test_post_stamps_thread_ts_on_claim_row(self) -> None:
        backend = self._post_with_real_claim()
        ts = backend.posts and "1.23"
        post = ReviewRequestPost.objects.get(mr_url=_MR_URL)
        # The posted thread ts is recorded — the backend returned ts="1.23".
        assert post.slack_thread_ts == ts

    def test_post_row_no_longer_matches_orphan_reclaim_predicate(self) -> None:
        self._post_with_real_claim()
        post = ReviewRequestPost.objects.get(mr_url=_MR_URL)
        # ``_claim_or_reclaim`` reclaims when this predicate holds (and the
        # row is stale). A finalized post must break it so no re-attempt
        # can reclaim the row and post a duplicate.
        is_unposted_orphan = post.done_at is None and not post.slack_thread_ts
        assert not is_unposted_orphan


class TestReviewRequestPostSlackApiFailure(_DataDirMixin, TestCase):
    """A Slack API-level failure is a FAILED post, never an audited success.

    ``post_message`` returns ``{"ok": false, "error": ...}`` instead of raising
    (``_scope_guarded`` even short-circuits a known-missing scope with no HTTP
    call at all), and ``require_on_behalf_approval`` rolls back only on a raise.
    So the approval was burned single-use, an ``OnBehalfAudit`` row asserted a
    post that never happened, the empty ``ts`` stamped the unposted-orphan shape
    onto ``ReviewRequestPost``, the user was DM'd that it posted, and the command
    exited ``0`` with ``action="post"``.
    """

    @pytest.fixture(autouse=True)
    def _gate_on(self) -> Iterator[None]:
        with posture_forbids_cm():
            yield

    @staticmethod
    def _real_claim(*, mr_url: str, target: GuardTarget, overlay: str) -> GuardDecision:
        ReviewRequestPost.objects.create(
            mr_url=mr_url,
            slack_channel_id=target.channel_id,
            slack_thread_ts="",
            overlay=overlay,
        )
        return GuardDecision(action="post")

    def _post_via(self, backend: object) -> tuple[int, dict[str, object]]:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=self._real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            return _run()

    def test_ok_false_refuses_and_preserves_the_approval(self) -> None:
        code, payload = self._post_via(_BodyReturningBackend({"ok": False, "error": "missing_scope"}))

        assert code == 2, payload
        assert payload["action"] == "refused"
        assert payload["reason"] == "post_failed"
        assert OnBehalfAudit.objects.count() == 0
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_a_missing_ts_is_a_failed_post_too(self) -> None:
        """The dedup claim is finalized from ``ts`` — no ts means nothing to finalize."""
        code, payload = self._post_via(_BodyReturningBackend({"ok": True}))

        assert code == 2, payload
        assert payload["reason"] == "post_failed"
        assert OnBehalfAudit.objects.count() == 0
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_a_landed_post_still_consumes_audits_and_finalizes(self) -> None:
        """Anti-vacuous control: the ok+ts happy path is untouched."""
        code, payload = self._post_via(_FakeBackend())

        assert code == 0, payload
        assert payload["action"] == "post"
        assert OnBehalfAudit.objects.count() == 1
        assert ReviewRequestPost.objects.get(mr_url=_MR_URL).slack_thread_ts == "1.23"

    def test_a_transport_that_raises_leaves_no_claim_and_keeps_the_approval(self) -> None:
        with pytest.raises(httpx.ConnectError):
            self._post_via(_RaisingBackend(httpx.ConnectError("connection refused")))

        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1

    def test_no_messaging_backend_leaves_no_claim(self) -> None:
        code, payload = self._post_via(None)

        assert (code, payload["reason"]) == (0, "no_messaging_backend")
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0

    def test_a_permalink_read_that_raises_leaves_the_landed_post_finalized(self) -> None:
        backend = _FakeBackend()

        with (
            patch.object(backend, "get_permalink", side_effect=RuntimeError("permalink read failed")),
            pytest.raises(RuntimeError, match="permalink read failed"),
        ):
            self._post_via(backend)

        assert len(backend.posts) == 1
        assert ReviewRequestPost.objects.get(mr_url=_MR_URL).slack_thread_ts == "1.23"

    def test_a_blocked_channel_is_audited_even_though_the_approval_rolls_back(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", [])
        backend = _FakeBackend()

        code, payload = self._post_via(backend)

        assert (code, payload["reason"]) == (2, "send_blocked")
        assert backend.posts == []
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0
        assert list(SendAudit.objects.values_list("destination", "allowlist_verdict")) == [
            ("C_REVIEW", SendAudit.Verdict.DENIED.value)
        ]

    def test_a_registered_noop_backend_suppresses_before_the_gate(self) -> None:
        """A noop transport drops the post silently, so it must not read as a failure."""
        from teatree.backends.messaging_noop import NoopMessagingBackend

        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=NoopMessagingBackend()),
        ):
            code, payload = _run()

        assert code == 0, payload
        assert payload["action"] == "suppress"
        assert payload["reason"] == "no_messaging_backend"
        assert OnBehalfAudit.objects.count() == 0
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=False).count() == 0


class TestTheReviewPostGoesThroughTheSendProxy(_DataDirMixin, TestCase):
    """The command's post is a colleague-surface send, so the allowlist and redaction apply."""

    @pytest.fixture(autouse=True)
    def _gate_permits(self) -> Iterator[None]:
        with posture_permits_cm():
            yield

    def _post_via(self, backend: _FakeBackend) -> tuple[int, dict[str, object]]:
        with (
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", side_effect=TestReviewRequestPostSlackApiFailure._real_claim),
            patch(f"{_CMD}.messaging_from_overlay", return_value=backend),
        ):
            return _run()

    def test_a_channel_off_the_allowlist_is_refused_audited_and_leaves_no_claim(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", [])
        backend = _FakeBackend()

        code, payload = self._post_via(backend)

        assert (code, payload["action"], payload["reason"]) == (2, "refused", "send_blocked")
        assert backend.posts == []
        assert ReviewRequestPost.objects.filter(mr_url=_MR_URL).count() == 0
        assert list(SendAudit.objects.values_list("destination", "allowlist_verdict")) == [
            ("C_REVIEW", SendAudit.Verdict.DENIED.value)
        ]

    def test_a_private_term_in_the_title_is_posted_redacted(self) -> None:
        term = "quartzbridge-shop"
        backend = _FakeBackend()

        with (
            patch("teatree.core.send_proxy._redact_terms", return_value=[term]),
            patch(_FORGE, return_value=_DraftProbeHost(DraftState.NOT_DRAFT, title=f"fix(scope): {term} thing")),
        ):
            code, payload = self._post_via(backend)

        assert (code, payload["action"]) == (0, "post")
        assert [post["text"] for post in backend.posts] == [f"fix(scope): {REDACTION_PLACEHOLDER} thing {_MR_URL}"]
