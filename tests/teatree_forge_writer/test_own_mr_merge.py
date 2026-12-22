import hashlib
import json
import os
import time
from collections.abc import Generator
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core.management import call_command as django_call_command
from django.db.models import QuerySet
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox.e2e_tenant import CUSTOMER_CHOICE_KEY
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.approvals import admin_merge_approval
from teatree.approvals.colleague_consent import RENOVATE_STANDING_DESIGN
from teatree.approvals.owner_approval import factory_policy_applies
from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS
from teatree.cli.doctor.checks_shipping_holds import check_shipping_holds
from teatree.cli.review.on_behalf import check_on_behalf, publish_or_blocked
from teatree.core.answering.appliers import apply_answered
from teatree.core.backend_protocols import ForgeMergeResult, PrMessage
from teatree.core.factory.merge_backlog import OwnMergeBacklog
from teatree.core.factory.report import ReportKind
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.gates.merge_quality_gate import assert_merge_quality_verdict
from teatree.core.gates.privacy_gate import PrivacyGateResult
from teatree.core.merge.authorization import _assert_substrate_authorized
from teatree.core.merge.bound_token import bound_merge, bound_token_active
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergePreconditionError, MergeTrainJoinedError
from teatree.core.merge.gitlab_pipeline import GitLabChecks
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import (
    AutoReviewDispatch,
    ConfigSetting,
    CriticDispatch,
    DeferredQuestion,
    E2eMandatoryRun,
    MergeClear,
    Mode,
    ModeOverride,
    MRReviewLock,
    OnBehalfApproval,
    PullRequest,
    ReviewVerdict,
    Rubric,
    RubricCriterion,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.review_verdict import Finding
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.core.models.ticket_start_record import StartSource, refuse_start_forever, start_approval
from teatree.core.review.critic_rubric import EXHAUSTIVE_TEST_VALUE_RULE
from teatree.core.review.nit_lane import NitPoint, nit_point_marker
from teatree.deployment_mode import AUTO_TICKETS_SETTING
from teatree.forge_client.gitlab_merge_request import (
    GATE_NOTE_MARKER,
    GitLabMergeRequest,
    MergeRequestUnreadableError,
    notes,
)
from teatree.forge_writer.owner_request import ClearReceipt, ColleagueFacts, OwnerRequest, Receipts, ReviewReceipt, Verb
from teatree.forge_writer.receipt_seal import ReceiptCheck
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.user_fallback import UserFallbackStore, inside_factory_repositories
from teatree.hooks.gate_escape import COLLEAGUE_APPROVE_GATE, PRODUCT_APPROVAL_GATE
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.merge_critic.critic_contract import unchanged_since_pass_block
from teatree.merge_critic.critic_retry import MAX_PARKED_REARMS, PARKED_REARM_DELAY
from teatree.merge_critic.second_opinion import assert_not_blocked
from teatree.merge_gates.delta_carryover import CarryResult
from teatree.merge_gates.merge_gates import GateState
from teatree.merge_gates.merge_rework import schedule_merge_rework
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.merge_gates.renovate_fix import started_fix_ticket, started_review_ticket
from teatree.merge_gates.resurrected_tests import Resurrection
from teatree.ops.models import CriticItemWaiver, Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import START_TICKET_CARD
from teatree.utils.pr_ref import PrRef
from tests._admin_merge_kit import ADMIN_SLACK, list_colleagues, merge_cards
from tests._fake_gitlab_forge import OPERATOR
from tests._fake_gitlab_merge_request import (
    AFTER_PUSH,
    BEFORE_PUSH,
    COMMITTED_LONG_BEFORE_PUSH,
    HEAD,
    FakeMergeRequest,
    approval,
    colleague_note,
)
from tests._gitlab_worker_tick_fakes import worker_tick
from tests._memory_secret_store import store_holding
from tests._merge_chain_fixtures import merge_verdict, planned_ticket, record_plan
from tests._merges_without_e2e import merging_without_e2e
from tests._owner_verb_kit import (
    APPROVED_AT,
    COLLEAGUE,
    POOL_TOKEN,
    REVIEW,
    CountingForge,
    ForgePerMergeRequest,
    cold_review,
    issued_clear,
    no_own_token_of_the_person,
    owner_pool,
    receipt_keys,
    writer_with_owner_pool,
)
from tests._second_opinion_kit import second_opinion_allows
from tests._source_activity_kit import declare_factory_logins
from tests._substrate_grant import record_substrate_auto_merge_grant
from tests.factories import waive_rubric
from tests.teatree_loop.scanners.test_own_mr_ci_facts import _TARGET, _Client

pytestmark = pytest.mark.usefixtures("factory_scene")

_OWNER_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
_CONFIG_MR = "https://gitlab.com/example-group/site-settings/-/merge_requests/12"
_PRODUCT_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/71"
_BOT_PRODUCT_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/90"
_BOT_PRODUCT_SLUG = "example-group/example-client"
_INFRA_MR = "https://gitlab.com/example-group/infra/-/merge_requests/144"
_FACTORY_MR = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/350"
_FACTORY_SLUG = "example-group/tooling/example-factory"
_SMOKE_SPEC = "e2e/playwright/shop/tests/smoke/tooltip.spec.ts"
_EVIDENCE_NOTE = f"https://gitlab.com/{_BOT_PRODUCT_SLUG}/-/merge_requests/90#note_6001"
_COLLEAGUE_APPROVAL = approval("a-colleague", AFTER_PUSH)
_WAITING_FOR_A_COLLEAGUE = "waiting for a colleague's approval at c0ffee12"


_BILLINGAPI_SLUG = "example-group/tooling/billingapi"
_MERGED_SHA = "abcdef1234"
_PASSING = {"test_value": "tests/t.py::test_x", "cleanliness": "x.py:3"}


class _WriterRelay:
    """The forge writer as the scanner meets it across its socket: what it is asked, and what it answers."""

    def __init__(self, events: list[str], merge_requests: dict[str, FakeMergeRequest]) -> None:
        self.events = events
        self.merge_requests = merge_requests
        self.requests: list[OwnerRequest] = []
        self.refusal = ""
        self.joins_train = False

    def owner_verb(self, request: OwnerRequest) -> httpx.Response:
        if self.refusal:
            raise ForgeWriterRefusedError(self.refusal)
        self.requests.append(request)
        if request.verb is Verb.MERGE and self.joins_train:
            return httpx.Response(201, json=[{"id": 1, "merge_request": {"iid": request.iid}, "status": "idle"}])
        if request.verb is Verb.MERGE:
            return httpx.Response(200, json={"state": "merged", "merge_commit_sha": _MERGED_SHA})
        self.events.append("approve")
        merge_request = self.merge_requests[f"https://gitlab.com/{request.project}/-/merge_requests/{request.iid}"]
        if request.note:
            merge_request.post_note(request.note)
        merge_request.approvers.append(approval(request.account, AFTER_PUSH))
        return httpx.Response(201, json={"approved": True})

    def asked(self, verb: Verb) -> list[OwnerRequest]:
        return [request for request in self.requests if request.verb is verb]


class _OperatorSeams:
    """The owner registry, writer socket, posture verdict, second opinion and outbound scan the scanner runs with."""

    def __init__(self, events: list[str], merge_requests: dict[str, FakeMergeRequest]) -> None:
        self.owner = OPERATOR
        self.writer_configured = True
        self.posture_block = ""
        self.relay = _WriterRelay(events, merge_requests)

    def patch_into(self, case: TestCase) -> None:
        writer = SimpleNamespace(for_venue=lambda: self.relay if self.writer_configured else None)
        for target, value in [
            ("ForgeWriterRelay", writer),
            ("publish_or_blocked", lambda _repo, _mr, _action, body, **_kw: body()),
            ("factory_policy_applies", lambda _mr: True),
            ("check_on_behalf", lambda *_a, **_k: self.posture_block),
            ("assert_not_blocked", lambda **_kw: None),
            ("scan_outbound_text", lambda **kw: PrivacyGateResult(target_repo=kw["target_repo"], is_public=False)),
        ]:
            case.enterContext(patch(f"teatree.approvals.operator_identity.{target}", value))
        case.enterContext(
            patch("teatree.forge_identity.users.ConfiguredOperators.resolve", side_effect=lambda: self.owner)
        )
        self.receipt_public_key = case.enterContext(receipt_keys())[1]
        declare_factory_logins(case, {"gitlab.com": ["factory-bot"]})


class _Keystone:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.clears: list[tuple[str, ...]] = []
        self.issued: list[int] = []
        self.merged: list[int] = []
        self.default_merges: list[str] = []
        self.joins_train = False
        self.refusal = ""
        self.clear_id = 0
        self.message = PrMessage(title="feat: a change", body="")
        self.runs_the_ticket_gates = False

    def call_command(self, *args: str, stderr: StringIO | None = None, **_: object) -> dict[str, int]:
        self.events.append("clear")
        self.clears.append(args)
        if self.refusal:
            # As `ticket clear` refuses: the reason on stderr, then exit 1.
            (stderr or StringIO()).write(f"  {self.refusal}\n")
            raise SystemExit(1)
        number, slug = args[2:4]
        self.issued.append(self.clear_id or issued_clear(int(number), project=slug).pk)
        return {"clear_id": self.issued[-1]}

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        assert not human_authorized
        self.events.append("merge")
        self.merged.append(clear_id)
        clear = MergeClear.objects.get(pk=clear_id)
        if self.runs_the_ticket_gates:
            try:
                assert_merge_quality_verdict(slug=clear.slug, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)
                url = PullRequest.objects.recorded_pr_url(slug=clear.slug, pr_id=clear.pr_id, host_kind=clear.host_kind)
                diff = ForgeDiff(GitLabMergeRequest.for_url(url).changes)
                assert_ticket_scoped_gates(
                    PrRef(clear.slug, clear.pr_id),
                    head_sha=clear.reviewed_sha,
                    read_diff=diff.paths,
                    read_deleted=diff.deleted,
                )
            except MergePreconditionError as refused:
                return False, "", str(refused), "", ""
        query = SimpleNamespace(
            ref=PrRef(clear.slug, clear.pr_id, "gitlab"),
            backend=SimpleNamespace(merge_pr_squash_bound=self._as_default),
        )
        result = bound_merge(
            cast("CodeHostQuery", query),
            expected_head_oid=clear.reviewed_sha,
            message=self.message,
            squash=True,
        )
        if result.joined_merge_train:
            return False, "", f"joined the merge train at {HEAD[:8]}", MergeTrainJoinedError.escalation_kind, ""
        return result.returncode == 0, result.merged_sha, result.stderr, "", ""

    def _as_default(self, *, slug: str, **_: object) -> ForgeMergeResult:
        self.default_merges.append(slug)
        merged_sha = "" if self.joins_train else _MERGED_SHA
        return ForgeMergeResult(
            returncode=0, stdout="", stderr="", merged_sha=merged_sha, joined_merge_train=self.joins_train
        )


_DECIDED_BY_AN_ADMIN = admin_merge_approval.admin_approval_at_head


@pytest.fixture(autouse=True)
def _an_admin_decided_every_merge() -> Generator[None]:
    """The scans here merge as before; the classes at the end ask the admin for real."""
    with patch.object(admin_merge_approval, "admin_approval_at_head", return_value=ADMIN_SLACK):
        yield


def _doctor() -> str:
    output = StringIO()
    with redirect_stdout(output):
        check_shipping_holds()
    return output.getvalue()


class _ScannerHarness(TestCase):
    def setUp(self) -> None:
        self.events: list[str] = []
        self.keystone = _Keystone(self.events)
        self.merge_requests: dict[str, FakeMergeRequest] = {}
        self.listed: dict[str, list[str]] = {"the-owner": [], "factory-bot": []}
        self.open_in: dict[str, list[dict[str, object]]] = {}
        self.verdict: ReviewVerdict | None = None
        self.verdicts: dict[int, ReviewVerdict | None] = {}
        self.checks = "green"
        self.armed = MagicMock(return_value=True)
        self.guard = MergeGuard(allowed=True)
        self.operator = _OperatorSeams(self.events, self.merge_requests)
        self.operator.patch_into(self)
        self.changed_paths = ["src/teatree/ops/feature.py"]
        Operator.objects.create(gitlab_handle=OPERATOR, role="admin", slack_id="U0THEOWNER", holds_merge_pool=True)
        list_colleagues(["a-colleague"])
        live_checks = SimpleNamespace(
            for_ref=lambda _ref: SimpleNamespace(
                gitlab_checks=lambda *, head_sha: GitLabChecks(self.checks, {"id": 4711, "sha": head_sha}),
                pr_changed_paths=lambda: self.changed_paths,
            )
        )
        self.enterContext(patch("teatree.merge_gates.own_mr_head.CodeHostQuery", live_checks))
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda url: self.merge_requests[url]),
            ("declared_identities_for_url", lambda _url: ("factory-bot",)),
            ("AutoReviewTaskDispatcher", lambda *, own_merge_request=True: SimpleNamespace(enqueue=self.armed)),
            ("authorizing_verdict_at", lambda **kw: self.verdicts.get(kw["pr_id"], self.verdict)),
        ]:
            self.enterContext(patch(f"teatree.merge_gates.own_mr_merge.{target}", value))
        for target, value in [
            ("call_command", self.keystone.call_command),
            ("CallCommandMergeKeystone", lambda: self.keystone),
        ]:
            self.enterContext(patch(f"teatree.merge_gates.keystone_merge.{target}", value))
        self.enterContext(
            patch("teatree.merge_gates.merge_gate_note.declared_identities_for_url", lambda _url: ("factory-bot",))
        )
        self.enterContext(
            patch(
                "teatree.merge_gates.merge_gate_note.scan_outbound_text",
                lambda **kw: PrivacyGateResult(target_repo=kw["target_repo"], is_public=False),
            )
        )

    @property
    def relay(self) -> _WriterRelay:
        return self.operator.relay

    def _owner_mr(self, url: str = _OWNER_MR, **fields: object) -> None:
        self.merge_requests[url] = FakeMergeRequest(url, **{"approvers": [_COLLEAGUE_APPROVAL], **fields})
        self.listed["the-owner"].append(url)

    def _factory_mr(self, **fields: object) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR, **fields)
        self.listed["factory-bot"].append(_FACTORY_MR)
        self.verdict = cold_review(350)

    def _bot_product_mr(self, url: str = _BOT_PRODUCT_MR, **fields: object) -> None:
        self.merge_requests[url] = FakeMergeRequest(url, **{"approvers": [_COLLEAGUE_APPROVAL], **fields})
        self.listed["factory-bot"].append(url)

    def _signals(self, owner: str = "the-owner", *others: str, listed_head: str = HEAD) -> list[ScanSignal]:
        host = MagicMock(forge="gitlab")
        listed_sha = {"sha": listed_head} if listed_head else {}
        host.list_my_prs.side_effect = lambda *, author: [
            {"web_url": url, "labels": [], **listed_sha} for url in self.listed.get(author, [])
        ]
        host.list_prs.side_effect = self._open_prs
        self.host = host
        return OwnMrMergeScanner(
            hosts=(host,), owner_identities=(owner, *others), overlay_name="t3-teatree", merge_guard=self._merge_guard
        ).scan()

    def _open_prs(self, *, repo: str, state: str) -> list[dict[str, object]]:
        return self.open_in.get(repo, []) if state == "open" else []

    def _merge_guard(self, _url: str) -> MergeGuard:
        return self.guard

    def _scan(self) -> list[str]:
        return [signal.kind for signal in self._signals()]


class TestOwnAndFactoryMergeRequestsMergeThroughTheKeystone(_ScannerHarness):
    def test_unreadable_detail_retains_the_listed_head_and_wait(self) -> None:
        self._owner_mr()
        for detail in [{}, {"state": "unknown"}]:
            with self.subTest(detail=detail), patch.object(FakeMergeRequest, "detail", return_value=detail):
                [signal] = self._signals()
                assert signal.kind == "factory_followup.waiting"
                assert signal.payload["head_sha"] == HEAD
                assert signal.payload["status"]

    def test_another_heads_success_never_releases_the_listed_head(self) -> None:
        self._owner_mr()
        backend = MagicMock()
        backend.fetch_live_head_sha.return_value = "b" * 40
        backend.fetch_required_checks_rollup.return_value = [{"sha": "b" * 40, "status": "success"}]
        with patch("teatree.merge_gates.own_mr_head.CodeHostQuery.for_ref", lambda ref: CodeHostQuery(ref, backend)):
            [signal] = self._signals()
        assert signal.kind == "factory_followup.waiting"
        assert "unreadable" in signal.summary
        assert not self.keystone.clears

    def test_unknown_ci_preserves_age_until_a_confirmed_change(self) -> None:
        self._owner_mr(threads=[colleague_note(resolved=False)])
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=49)):
            self._scan()
        self.checks = "unreadable"
        self._scan()
        assert _OWNER_MR in _doctor()
        self.checks = "failed"
        self._scan()
        assert _OWNER_MR not in _doctor()

    def test_only_aged_eligible_waits_enter_global_health(self) -> None:
        backlog = OwnMergeBacklog("test")
        payload = {"mr_url": _OWNER_MR, "head_sha": HEAD, "head_confirmed": True}
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now - timedelta(hours=49)):
            backlog.record_pass([("factory_followup.approve_refused", payload)], lambda _: {}, None)
        assert _OWNER_MR not in _doctor()
        backlog.record_pass([("factory_followup.waiting", {**payload, "approved_green": True})], lambda _: {}, None)
        assert not KnownIssue.objects.open().filter(evidence_url=_OWNER_MR).exists()
        with patch("django.utils.timezone.now", return_value=now + timedelta(hours=49)):
            assert KnownIssue.objects.open().filter(evidence_url=_OWNER_MR).exists()
            assert _OWNER_MR in _doctor()

    def test_a_colleague_approval_at_the_head_clears_and_merges_with_that_colleague(self) -> None:
        self._owner_mr()

        assert self._scan() == ["factory_followup.merged"]
        [clear] = self.keystone.clears
        assert clear[:4] == ("ticket", "clear", "47", "example-group/example-client")
        assert dict(zip(clear[4::2], clear[5::2], strict=True)) == {
            "--reviewed-sha": HEAD,
            "--reviewer-identity": "a-colleague",
            "--blast-class": "logic",
            "--forge": "gitlab",
            "--executing-loop-identity": "merge-loop",
        }
        assert self.keystone.merged == self.keystone.issued != []

    def test_a_refused_clear_reports_the_refusal_reason_not_its_exit_code(self) -> None:
        self._owner_mr()
        self.keystone.refusal = "CLEAR refused: the reviewer is not independent"

        [signal] = self._signals()

        assert signal.kind == "factory_followup.clear_refused"
        assert signal.summary == f"{_OWNER_MR}: CLEAR refused: the reviewer is not independent"
        assert self.keystone.merged == []

    def test_doctor_preserves_the_age_of_an_approved_head_waiting_for_a_clear(self) -> None:
        self._owner_mr()
        self.keystone.refusal = "CLEAR refused: missing evidence"
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now - timedelta(hours=49)):
            assert self._scan() == ["factory_followup.clear_refused"]
        with patch("django.utils.timezone.now", return_value=now):
            assert self._scan() == ["factory_followup.clear_refused"]
            report = _doctor()
            for detail in (_OWNER_MR, "49", "missing evidence", HEAD[:8]):
                assert detail in report

            self.keystone.refusal = ""
            assert self._scan() == ["factory_followup.merged"]
            assert _OWNER_MR not in _doctor()

    def test_a_green_approved_head_held_on_discussions_ages_without_a_clear(self) -> None:
        self._owner_mr(threads=[colleague_note(resolved=False)])
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now - timedelta(hours=49)):
            assert self._scan() == ["factory_followup.waiting"]
            assert _OWNER_MR not in _doctor()

        assert self._scan() == ["factory_followup.waiting"]
        report = _doctor()
        for detail in (_OWNER_MR, HEAD[:8], "49", "unresolved"):
            assert detail in report

    def test_an_externally_closed_request_leaves_the_merge_backlog(self) -> None:
        self._owner_mr()
        self.keystone.refusal = "CLEAR refused: missing evidence"
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now - timedelta(hours=49)):
            assert self._scan() == ["factory_followup.clear_refused"]
        assert _OWNER_MR in _doctor()

        self.merge_requests[_OWNER_MR].state = "closed"
        self.listed["the-owner"].clear()
        assert self._scan() == []
        assert _OWNER_MR not in _doctor()

    def test_failed_checks_show_the_failed_test_and_default_pipeline_on_the_ticketless_hold(self) -> None:
        self._factory_mr(target_branch="release")
        self.checks = "failed"
        reads = _Client(
            **{
                "projects/42/merge_requests/350": {
                    "state": "opened",
                    "draft": False,
                    "sha": HEAD,
                    "target_branch": "release",
                    "head_pipeline": {"id": 4711, "sha": HEAD},
                },
                _TARGET: [{"ref": "main", "status": "failed"}],
            }
        )
        with (
            patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=reads),
            patch.object(
                _Client, "resolve_project", return_value=SimpleNamespace(project_id=42, default_branch="main")
            ),
        ):
            [held] = self._signals()
        note = str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])
        for surface in (note, held.summary):
            assert "tests.widgets::test_renders" in surface
            assert "default branch main: failed" in surface

    def test_the_hold_reads_only_the_pipeline_the_gate_judged(self) -> None:
        self._factory_mr()
        for pipeline, detail_pipeline in (
            ({"id": 4711, "sha": HEAD, "status": "failed"}, {"id": 4712, "sha": HEAD}),
            (
                {
                    "id": 4711,
                    "sha": "c" * 40,
                    "ref": "refs/merge-requests/350/merge",
                    "merged_source_sha": HEAD,
                    "status": "failed",
                },
                None,
            ),
        ):
            with self.subTest(pipeline=pipeline):
                reads = _Client(
                    **{
                        "projects/42/merge_requests/350": {
                            "state": "opened",
                            "draft": False,
                            "sha": HEAD,
                            "target_branch": "main",
                            "head_pipeline": detail_pipeline,
                        },
                        "projects/42/pipelines/4712/jobs?per_page=100": [],
                        "projects/42/pipelines/4712/test_report": {"test_suites": []},
                    }
                )
                backend = MagicMock()
                backend.fetch_required_checks_rollup.return_value = [pipeline]
                with (
                    patch(
                        "teatree.merge_gates.own_mr_head.CodeHostQuery.for_ref",
                        lambda ref, backend=backend: CodeHostQuery(ref, backend),
                    ),
                    patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=reads),
                    patch.object(
                        _Client, "resolve_project", return_value=SimpleNamespace(project_id=42, default_branch="main")
                    ),
                ):
                    [signal] = self._signals()
                assert "tests.widgets::test_renders" in str(signal.payload["status"])

    def test_a_bot_approval_is_not_a_colleague_approval(self) -> None:
        for reader in ("teatree.merge_gates.own_mr_merge", "teatree.approvals.colleague_approval"):
            self.enterContext(
                patch(
                    f"{reader}.declared_identities_for_url",
                    lambda url: ("factory-ci-service",) if url == _OWNER_MR else ("factory-bot",),
                )
            )
        cases = {
            "flagged a bot by GitLab": {"user": {"username": "release-helper", "bot": True}, "approved_at": AFTER_PUSH},
            "declared for the merge request's forge": approval("factory-ci-service", AFTER_PUSH),
            "a bot by its login": approval("review-helper-bot", AFTER_PUSH),
        }
        for case, bot_approval in cases.items():
            with self.subTest(case=case):
                self.listed["the-owner"].clear()
                self._owner_mr(approvers=[bot_approval])

                assert self._scan() == ["factory_followup.waiting"]

        assert self.keystone.clears == []

    def test_an_approval_given_after_the_commit_but_before_its_push_is_not_at_the_head(self) -> None:
        self._owner_mr(committed=COMMITTED_LONG_BEFORE_PUSH, approvers=[approval("a-colleague", BEFORE_PUSH)])

        assert self._scan() == ["factory_followup.waiting"]
        assert self.keystone.clears == []

    def test_another_registered_admins_approval_at_the_head_clears_and_merges_with_that_admin(self) -> None:
        Operator.objects.create(gitlab_handle="an-admin", role="admin", slack_id="U0ADMIN2")
        self._owner_mr(approvers=[approval("an-admin", AFTER_PUSH)])

        assert self._scan() == ["factory_followup.merged"]
        [clear] = self.keystone.clears
        assert dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] == "an-admin"

    def test_nothing_merges_without_a_colleague_approval_open_threads_closed_and_green_checks(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "approvals still required": ({"approvals_left": 1}, "green"),
            "draft": ({"draft": True}, "green"),
            "an open thread": ({"threads": [colleague_note(resolved=False)]}, "green"),
            "red checks": ({}, "failed"),
            "pending checks": ({}, "pending"),
        }
        for case, (fields, checks) in cases.items():
            with self.subTest(case=case):
                self.listed["the-owner"].clear()
                self._owner_mr(**fields)
                self.checks = checks

                signals = self._signals()
                if case == "draft":
                    assert signals == []
                else:
                    [wait] = signals
                    assert wait.kind == "factory_followup.waiting"
                    assert wait.payload["head_sha"] == HEAD
                    expected = {"approvals still required": "approval", "an open thread": "unresolved"}
                    assert expected.get(case, "pipeline") in wait.payload["status"]

        assert self.keystone.clears == []

    def test_a_company_instance_merges_only_in_its_owner_merge_repositories(self) -> None:
        self._owner_mr(_CONFIG_MR)
        self._owner_mr(_PRODUCT_MR, merge_trains=True)
        self._owner_mr(_INFRA_MR)

        assert self._scan() == ["factory_followup.merged"]
        assert [clear[3] for clear in self.keystone.clears] == ["example-group/site-settings"]

    def test_a_merge_train_project_and_a_guardrail_hold_are_reported_not_merged(self) -> None:
        self._owner_mr(merge_trains=True)
        assert self._scan() == ["factory_followup.merge_train_unsupported"]

        self.listed["the-owner"].clear()
        self._owner_mr()
        self.guard = MergeGuard(allowed=False, reason="ExampleCodeReviewBot has open unresolved discussions")
        assert self._scan() == ["factory_followup.merge_guarded"]
        assert self.keystone.clears == []

    def test_a_merge_train_project_holds_an_owner_merge_request_and_a_ticketless_factory_one(self) -> None:
        self._owner_mr(merge_trains=True)
        self._factory_mr(merge_trains=True)
        self.relay.joins_train = True

        signals = self._signals()

        assert [signal.kind for signal in signals] == [
            "factory_followup.waiting",
            "factory_followup.merge_train_unsupported",
        ]
        assert "needs a ticket" in signals[0].summary
        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_factory_merge_request_waiting_to_join_its_train_is_left_to_the_train(self) -> None:
        self._factory_mr(merge_trains=True, joining_train=True)

        assert self._scan() == ["factory_followup.on_train"]
        assert self.keystone.clears == []
        self.armed.assert_not_called()

    def test_a_factory_merge_request_with_a_clean_verdict_is_approved_cleared_and_merged(self) -> None:
        self._factory_mr()

        assert self._scan() == ["factory_followup.merged"]
        [asked] = self.relay.asked(Verb.APPROVE)
        assert (asked.project, asked.iid, asked.head, asked.account) == (_FACTORY_SLUG, 350, HEAD, OPERATOR)
        assert self.keystone.clears[0][self.keystone.clears[0].index("--reviewer-identity") + 1] == (
            "cold-reviewer-independent"
        )
        assert not CriticDispatch.objects.exists()
        assert "merge critic: n/a" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_conflicting_factory_branch_with_no_owning_ticket_is_reported_and_not_merged(self) -> None:
        self._factory_mr(has_conflicts=True)

        assert self._scan() == ["factory_followup.branch_conflicts"]
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_a_branch_gitlab_is_still_checking_is_neither_merged_nor_sent_to_a_fix_round(self) -> None:
        for status in ("unchecked", "checking", "cannot_be_merged_recheck"):
            with self.subTest(status=status):
                self.listed["factory-bot"].clear()
                self._factory_mr(merge_status=status)
                requests, clears = len(self.relay.requests), len(self.keystone.clears)

                signals = self._scan()

                assert "factory_followup.branch_conflicts" not in signals
                assert (len(self.relay.requests), len(self.keystone.clears)) == (requests, clears)
                assert "branch current: unchecked" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_factory_merge_request_is_not_merged_when_it_is_not_ready(self) -> None:
        cases: dict[str, tuple[dict[str, object], str, str]] = {
            "an open thread": ({"threads": [colleague_note(resolved=False)]}, "green", ""),
            "red checks": ({}, "failed", ""),
            "pending checks": ({}, "pending", ""),
            "the owner approval refused": ({}, "green", "refused: review before approve"),
        }
        for case, (fields, checks, refusal) in cases.items():
            with self.subTest(case=case):
                self.listed["factory-bot"].clear()
                self._factory_mr(**fields)
                self.checks = checks
                self.relay.refusal = refusal

                self._scan()

        assert self.keystone.merged == []
        assert self.relay.requests == []

    def test_a_factory_merge_request_without_a_verdict_gets_one_cold_review(self) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR)
        self.listed["factory-bot"].append(_FACTORY_MR)

        assert self._scan() == ["factory_followup.review_armed"]
        self.armed.assert_called_once()
        assert self.armed.call_args.kwargs["head_sha"] == HEAD
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_a_factory_merge_request_gets_its_cold_review_while_its_checks_still_run(self) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR)
        self.listed["factory-bot"].append(_FACTORY_MR)
        self.checks = "pending"

        assert self._scan() == ["factory_followup.review_armed"]
        assert self.armed.call_args.kwargs["head_sha"] == HEAD
        assert self.keystone.clears == []

    def test_a_factory_merge_request_that_is_not_ready_gets_no_cold_review(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "an open thread": ({"threads": [colleague_note(resolved=False)]}, "green"),
            "red checks": ({}, "failed"),
            "an open thread while the checks run": ({"threads": [colleague_note(resolved=False)]}, "pending"),
        }
        for case, (fields, checks) in cases.items():
            with self.subTest(case=case):
                self.listed["factory-bot"].clear()
                self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR, **fields)
                self.listed["factory-bot"].append(_FACTORY_MR)
                self.checks = checks

                assert self._scan() == ["factory_followup.waiting"]

        self.armed.assert_not_called()


class TestThePassJudgesTheFactorysOwnMergeRequestsFirstFromOneListing(_ScannerHarness):
    def test_each_author_is_listed_once_per_pass(self) -> None:
        self._factory_mr()
        self._bot_product_mr()
        self._owner_mr()
        host = MagicMock(forge="gitlab")
        host.list_my_prs.side_effect = lambda *, author: [
            {"web_url": url, "labels": [], "sha": HEAD} for url in self.listed.get(author, [])
        ]

        OwnMrMergeScanner(
            hosts=(host,), owner_identities=("the-owner",), overlay_name="t3-teatree", merge_guard=self._merge_guard
        ).scan()

        assert sorted(call.kwargs["author"] for call in host.list_my_prs.call_args_list) == ["factory-bot", "the-owner"]

    def test_a_ready_factory_merge_request_merges_before_a_ready_admin_product_one(self) -> None:
        self._owner_mr()
        self._factory_mr()

        assert self._scan() == ["factory_followup.merged", "factory_followup.merged"]
        assert [clear[3] for clear in self.keystone.clears] == [_FACTORY_SLUG, "example-group/example-client"]


def _his_order(url: str) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="approve and merge it",
        source="slack:D1:1.000100",
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=url),
        witness=GrantWitness(quote_found=True),
    )


class TestAProductMergeRequestMergesOnTheOwnersRecordedOrder(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.order = _his_order(_BOT_PRODUCT_MR)

    def _reviewed(self) -> None:
        self.verdict = cold_review(90, project=_BOT_PRODUCT_SLUG)

    def _cleared_for(self) -> list[str]:
        return [
            dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] for clear in self.keystone.clears
        ]

    def test_it_posts_the_approval_he_ordered_then_clears_for_the_cold_reviewer_and_merges(self) -> None:
        self._reviewed()
        self._bot_product_mr(approvers=[])

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merged", signal.summary
        assert self.events == ["approve", "clear", "merge"]
        [approved] = self.relay.asked(Verb.APPROVE)
        assert (approved.account, approved.head) == (OPERATOR, HEAD)
        assert json.loads(approved.receipt.payload)["colleague"]["owner_order"] == f"owner grant {self.order.pk}"
        assert self._cleared_for() == [REVIEW.reviewer]
        [use] = OwnerGrantUse.objects.all()
        assert (use.grant.pk, use.gate, use.subject) == (self.order.pk, PRODUCT_APPROVAL_GATE, _BOT_PRODUCT_MR)
        assert merge_cards() == []

    def test_once_his_approval_is_at_the_head_it_is_not_posted_again(self) -> None:
        self._reviewed()
        self._bot_product_mr(approvers=[approval(OPERATOR, AFTER_PUSH)])

        assert self._scan() == ["factory_followup.merged"]

        assert self.events == ["clear", "merge"]

    def test_his_approval_already_at_the_head_still_waits_for_a_cold_review_and_writes_nothing(self) -> None:
        self._bot_product_mr(approvers=[approval(OPERATOR, AFTER_PUSH)])

        assert self._scan() == ["factory_followup.review_armed"]

        assert self.events == []

    def test_with_no_passing_cold_review_at_the_head_it_arms_one_and_writes_nothing(self) -> None:
        self._bot_product_mr(approvers=[])

        assert self._scan() == ["factory_followup.review_armed"]

        assert self.events == []

    def test_an_open_thread_or_red_checks_still_hold_it(self) -> None:
        self._reviewed()
        cases: dict[str, tuple[dict[str, object], str, str]] = {
            "an open thread": ({"threads": [colleague_note(resolved=False)]}, "green", "a review thread is unresolved"),
            "red checks": ({}, "failed", "the required checks are not green at c0ffee12"),
        }
        for case, (fields, checks, reason) in cases.items():
            with self.subTest(case=case):
                self.listed["factory-bot"].clear()
                self._bot_product_mr(approvers=[], **fields)
                self.checks = checks

                [signal] = self._signals()

                assert (signal.kind, reason in signal.summary) == ("factory_followup.waiting", True), signal.summary
        assert self.events == []

    def test_a_refused_approval_is_reported_and_nothing_is_cleared_or_recorded_as_used(self) -> None:
        self._reviewed()
        self._bot_product_mr(approvers=[])
        self.relay.refusal = "CI at c0ffee12 is failed, not green"

        [signal] = self._signals()

        assert signal.kind == "factory_followup.approve_refused"
        assert "not green" in signal.summary
        assert self.events == []
        assert not OwnerGrantUse.objects.exists()

    def test_his_own_merge_request_merges_on_his_order_for_the_cold_reviewer_with_no_approval_to_post(self) -> None:
        self.listed["factory-bot"].clear()
        _his_order(_OWNER_MR)
        self._owner_mr(approvers=[])

        assert self._scan() == ["factory_followup.review_armed"]
        assert self.keystone.clears == []

        self.verdicts[47] = cold_review(47, project="example-group/example-client")

        assert self._scan() == ["factory_followup.merged"]
        assert self._cleared_for() == [REVIEW.reviewer]
        assert self.relay.asked(Verb.APPROVE) == []

    def test_an_undated_colleague_approval_leaves_his_order_to_clear_the_reviewed_head(self) -> None:
        self.listed["factory-bot"].clear()
        _his_order(_OWNER_MR)
        self.verdicts[47] = cold_review(47, project="example-group/example-client")
        self._owner_mr(approvers=[{"user": {"username": "a-colleague"}}])

        assert self._scan() == ["factory_followup.merged"]
        assert self._cleared_for() == [REVIEW.reviewer]

    def test_an_undated_colleague_approval_with_no_order_on_the_request_keeps_the_approval_unreadable(self) -> None:
        self.listed["factory-bot"].clear()
        self.verdicts[47] = cold_review(47, project="example-group/example-client")
        self._owner_mr(approvers=[{"user": {"username": "a-colleague"}}])

        [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting", signal.summary
        assert "approval at c0ffee12 is unreadable" in signal.summary
        assert self.keystone.clears == []


class TestAFactoryProductMergeRequestIsMergedAsTheOperatorOnceAColleagueApproved(_ScannerHarness):
    def test_a_colleague_approval_at_the_head_clears_for_that_colleague_and_merges_through_the_writer(self) -> None:
        self._bot_product_mr()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merged"
        assert signal.payload["merged_by"] == OPERATOR
        [clear] = self.keystone.clears
        assert clear[:4] == ("ticket", "clear", "90", _BOT_PRODUCT_SLUG)
        assert dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] == "a-colleague"
        [merged] = self.relay.asked(Verb.MERGE)
        assert (merged.project, merged.iid, merged.head, merged.account) == (_BOT_PRODUCT_SLUG, 90, HEAD, OPERATOR)
        assert self.relay.asked(Verb.APPROVE) == []
        assert self.events == ["clear", "merge"]
        assert self.keystone.default_merges == []
        assert not bound_token_active(_BOT_PRODUCT_SLUG)

    def test_nothing_is_cleared_or_merged_until_the_head_is_ready_and_the_reason_is_named(self) -> None:
        unapproved = _WAITING_FOR_A_COLLEAGUE
        cases: dict[str, tuple[dict[str, object], str, str]] = {
            "no approval": ({"approvers": []}, "green", unapproved),
            "approvals still required": ({"approvals_left": 1}, "green", unapproved),
            "an approval from before the last push": (
                {"approvers": [approval("a-colleague", BEFORE_PUSH)]},
                "green",
                unapproved,
            ),
            "approved only by a factory account": (
                {"approvers": [approval("factory-bot", AFTER_PUSH)]},
                "green",
                unapproved,
            ),
            "an open thread": ({"threads": [colleague_note(resolved=False)]}, "green", "a review thread is unresolved"),
            "red checks": ({}, "failed", "the required checks are not green at c0ffee12"),
            "pending checks": ({}, "pending", "the required checks are not green at c0ffee12"),
        }
        for case, (fields, checks, reason) in cases.items():
            with self.subTest(case=case):
                self.listed["factory-bot"].clear()
                self._bot_product_mr(**fields)
                self.checks = checks

                [signal] = self._signals()

                assert signal.kind == "factory_followup.waiting"
                assert reason in signal.summary

        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_draft_is_left_alone(self) -> None:
        self._bot_product_mr(draft=True)

        assert self._scan() == []
        assert self.keystone.clears == []

    def test_a_guardrail_hold_is_reported_and_leaves_no_clear(self) -> None:
        self._bot_product_mr()
        self.guard = MergeGuard(allowed=False, reason="the description is not in the canonical format")

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merge_guarded"
        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_merge_request_a_person_wrote_is_never_judged(self) -> None:
        self.merge_requests[_BOT_PRODUCT_MR] = FakeMergeRequest(
            _BOT_PRODUCT_MR, author="a-colleague", approvers=[_COLLEAGUE_APPROVAL]
        )

        assert self._scan() == []

        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_merge_request_in_a_repository_outside_the_product_list_is_never_judged(self) -> None:
        self._bot_product_mr(_INFRA_MR)

        assert self._scan() == []

        assert self.keystone.clears == []

    def test_the_acting_account_is_the_configured_operator_not_a_fixed_one(self) -> None:
        self.operator.owner = "an-admin"
        self._bot_product_mr(merged_by="an-admin")

        [signal] = self._signals(owner="an-admin")

        assert signal.kind == "factory_followup.merged"
        assert [merged.account for merged in self.relay.asked(Verb.MERGE)] == ["an-admin"]

    def test_an_operator_who_cannot_be_established_leaves_no_clear_and_no_merge(self) -> None:
        cases = {
            "no active owner in the registry": ("owner", "", "could not establish an approving identity"),
            "an account that is not the configured admin": ("owner", "someone-else", "is not the owner"),
            "no writer on this venue": ("writer_configured", False, "the forge writer socket is not configured"),
        }
        for case, (attribute, value, reason) in cases.items():
            with self.subTest(case=case):
                self.operator.owner, self.operator.writer_configured = OPERATOR, True
                setattr(self.operator, attribute, value)
                self.listed["factory-bot"].clear()
                self._bot_product_mr()

                [signal] = self._signals()

                assert signal.kind == "factory_followup.operator_refused"
                assert reason in signal.summary

        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_writer_that_refuses_the_merge_leaves_it_unmerged_and_names_the_refusal(self) -> None:
        self.relay.refusal = "the approval rules still require 1 approval(s)"
        self._bot_product_mr()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merge_refused"
        assert "the approval rules still require 1 approval(s)" in signal.summary
        assert self.keystone.default_merges == []

    def test_a_merge_train_project_holds_the_merge_request_with_the_reason_in_words(self) -> None:
        self._bot_product_mr(merge_trains=True)
        self._bot_product_mr(_PRODUCT_MR, merge_trains=True)

        signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.merge_train_unsupported"] * 2
        assert all("merge train" in signal.summary and "factory" in signal.summary for signal in signals)
        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_the_owners_own_merge_request_still_merges_through_the_keystone_default_and_the_bot_lane_leaves_it(
        self,
    ) -> None:
        self._owner_mr()

        assert self._scan() == ["factory_followup.merged"]

        assert self.keystone.default_merges == [_BOT_PRODUCT_SLUG]
        assert self.relay.requests == []

    def test_on_a_company_instance_the_owners_own_merge_request_in_the_merge_train_project_stays_unlisted(
        self,
    ) -> None:
        self._owner_mr(_PRODUCT_MR, merge_trains=True)

        assert self._scan() == []
        assert self.keystone.clears == []
        assert self.relay.requests == []


class TestTheClearAdmitsTheApproverTheMergeRuleCounts(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(merging_without_e2e())
        self.enterContext(patch("teatree.merge_gates.keystone_merge.call_command", django_call_command))

    def test_a_colleague_with_no_registry_row_clears_and_merges_a_factory_product_merge_request(self) -> None:
        list_colleagues([])
        self._bot_product_mr()

        [merged] = self._signals()

        assert merged.kind == "factory_followup.merged", merged.summary
        clear = MergeClear.objects.get()
        assert (clear.reviewer_identity, clear.reviewed_sha, clear.pr_id) == ("a-colleague", HEAD, 90)
        assert [asked.account for asked in self.relay.asked(Verb.MERGE)] == [OPERATOR]

    def test_an_approver_without_a_registry_row_sorting_before_an_admin_approver_still_clears(self) -> None:
        list_colleagues(["b-admin"])
        self._bot_product_mr(approvers=[approval("a-colleague", AFTER_PUSH), approval("b-admin", AFTER_PUSH)])

        [merged] = self._signals()

        assert merged.kind == "factory_followup.merged", merged.summary
        assert MergeClear.objects.get().reviewer_identity == "a-colleague"


class TestTheOwnerMergeRequestClearNamesTheApprovingColleague(TestCase):
    def setUp(self) -> None:
        self.enterContext(merging_without_e2e())
        self.merged: list[int] = []
        Operator.objects.create(gitlab_handle=OPERATOR, role="admin", slack_id="U0THEOWNER", holds_merge_pool=True)
        merge_request = FakeMergeRequest(_OWNER_MR, approvers=[_COLLEAGUE_APPROVAL])
        green = SimpleNamespace(
            for_ref=lambda _ref: SimpleNamespace(
                gitlab_checks=lambda *, head_sha: GitLabChecks("green"),
                pr_changed_paths=lambda: ["src/teatree/ops/feature.py"],
            )
        )
        keystone = SimpleNamespace(
            merge_clear=lambda *, clear_id, human_authorized="": (
                self.merged.append(clear_id) or (True, HEAD, "", "", "")
            )
        )
        self.enterContext(patch("teatree.merge_gates.own_mr_head.CodeHostQuery", green))
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: merge_request),
            ("declared_identities_for_url", lambda _url: ("factory-bot",)),
        ]:
            self.enterContext(patch(f"teatree.merge_gates.own_mr_merge.{target}", value))
        self.enterContext(patch("teatree.merge_gates.keystone_merge.CallCommandMergeKeystone", lambda: keystone))

    def _scan(self) -> list[ScanSignal]:
        host = MagicMock(forge="gitlab")
        host.list_my_prs.side_effect = lambda *, author: (
            [{"web_url": _OWNER_MR, "labels": []}] if author == "the-owner" else []
        )
        return OwnMrMergeScanner(
            hosts=(host,),
            owner_identities=("the-owner",),
            overlay_name="t3-teatree",
            merge_guard=lambda _url: MergeGuard(allowed=True),
        ).scan()

    def test_the_colleague_the_merge_rule_counts_names_the_clear_with_no_registry_row(self) -> None:
        [merged] = self._scan()

        assert merged.kind == "factory_followup.merged", merged.summary
        clear = MergeClear.objects.get()
        assert (clear.reviewer_identity, clear.reviewed_sha, clear.pr_id) == ("a-colleague", HEAD, 47)
        assert self.merged == [clear.pk]


class _SubstrateGate:
    """The keystone's own substrate sign-off guard, run on the real CLEAR; the forge merge is the only stand-in."""

    def __init__(self) -> None:
        self.presented: list[str] = []

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        self.presented.append(human_authorized)
        clear = MergeClear.objects.get(pk=clear_id)
        try:
            _assert_substrate_authorized(clear, slug=clear.slug, pr_id=clear.pr_id, human=human_authorized)
        except MergePreconditionError as held:
            return False, "", str(held), "", ""
        return True, HEAD, "", "", human_authorized


# Repo identity resolves example-factory to the t3-teatree overlay, so its delegation is the one checked.
_KEYSTONE_OVERLAY = "t3-teatree"


class TestAFactoryMergeRequestIsApprovedAndMergedAsTheOperator(_ScannerHarness):
    def _operator_writes(self) -> int:
        return self.merge_requests[_FACTORY_MR].writes.count("operator-note")

    def test_the_operator_leaves_one_note_and_approves_and_merges_through_the_writer_never_the_default_merge(
        self,
    ) -> None:
        Operator.objects.filter(holds_merge_pool=True).update(gitlab_handle=OPERATOR)
        self._factory_mr()

        assert self._scan() == ["factory_followup.merged"]

        assert self._operator_writes() == 1
        assert self.events == ["clear", "approve", "merge"]
        [approved] = self.relay.asked(Verb.APPROVE)
        [merged] = self.relay.asked(Verb.MERGE)
        assert (approved.account, merged.account, merged.head) == (OPERATOR, OPERATOR, HEAD)
        review = ReviewReceipt(ReviewVerdict.objects.get().pk, "merge_safe", HEAD, "cold-reviewer-independent")
        clear = ClearReceipt(MergeClear.objects.get().pk, HEAD, live=True)
        check = ReceiptCheck(self.operator.receipt_public_key, time.time())
        stored = Receipts(review, clear, ColleagueFacts(("factory-bot",), None))
        for asked, admin in ((approved, ""), (merged, ADMIN_SLACK)):
            opened = check.opened(replace(asked, project=_FACTORY_SLUG, head=HEAD))
            assert opened == replace(stored, admin_approval=admin)
        assert self.keystone.default_merges == []
        assert not bound_token_active(_FACTORY_SLUG)

    def test_the_owners_own_factory_merge_request_is_tended_but_never_approved_or_merged(self) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR, author="the-owner")
        self.listed["the-owner"].append(_FACTORY_MR)
        self.verdict = cold_review(350)

        assert self._scan() == ["factory_followup.operator_refused"]

        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_a_factory_merge_request_under_the_owners_second_handle_is_never_approved_or_merged(self) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR, author="owner-second-handle")
        self.listed["owner-second-handle"] = [_FACTORY_MR]
        self.verdict = cold_review(350)

        signals = [signal.kind for signal in self._signals("the-owner", "owner-second-handle")]

        assert signals == ["factory_followup.operator_refused"]
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_a_colleagues_factory_merge_request_is_never_judged_approved_or_merged(self) -> None:
        self.merge_requests[_FACTORY_MR] = FakeMergeRequest(_FACTORY_MR, author="a-colleague")
        self.verdict = cold_review(350)

        assert self._scan() == []

        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_a_refused_posture_leaves_no_note_approval_or_merge(self) -> None:
        self.operator.posture_block = "on-behalf post blocked by the active posture"
        self._factory_mr()

        assert self._scan() == ["factory_followup.approve_refused"]

        assert self._operator_writes() == 0
        assert self.relay.requests == []
        assert self.keystone.merged == []

    def test_a_writer_that_refuses_the_approval_leaves_it_unmerged_and_names_its_reason(self) -> None:
        self.relay.refusal = "could not establish an approving identity: the owner pool is not loaded"
        self._factory_mr()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.approve_refused"
        assert "could not establish an approving identity" in signal.summary
        assert self.keystone.merged == []
        assert self.keystone.default_merges == []

    def test_a_missing_owner_account_refuses_before_any_write_even_when_the_owner_already_approved(self) -> None:
        self.operator.owner = ""
        self._factory_mr(approvers=[approval("the-owner", AFTER_PUSH)])

        [signal] = self._signals()

        assert signal.kind == "factory_followup.operator_refused"
        assert "could not establish an approving identity" in signal.summary
        assert self._operator_writes() == 0
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_an_unconfigured_writer_socket_refuses_before_any_write(self) -> None:
        self.operator.writer_configured = False
        self._factory_mr()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.operator_refused"
        assert "the forge writer socket is not configured" in signal.summary
        assert self.keystone.clears == []

    def test_an_approving_account_that_is_the_merge_request_author_refuses_before_any_write(self) -> None:
        self._factory_mr(author="the-owner")

        assert self._scan() == ["factory_followup.operator_refused"]

        assert self._operator_writes() == 0
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_an_owner_who_already_approved_gets_no_note_and_no_approval_but_still_merges_through_the_writer(
        self,
    ) -> None:
        self._factory_mr(approvers=[approval("the-owner", AFTER_PUSH)])

        assert self._scan() == ["factory_followup.merged"]

        assert self._operator_writes() == 0
        assert self.relay.asked(Verb.APPROVE) == []
        assert [asked.account for asked in self.relay.asked(Verb.MERGE)] == [OPERATOR]
        assert self.keystone.default_merges == []

    def test_a_merge_the_forge_attributes_to_another_account_is_reported_as_such(self) -> None:
        self._factory_mr(merged_by="factory-bot")

        assert self._scan() == ["factory_followup.merged_as_other"]

    def test_a_merger_that_cannot_be_read_back_keeps_the_merged_signal_and_says_so(self) -> None:
        self._factory_mr()
        unreadable = [httpx.ConnectError("gitlab is down"), MergeRequestUnreadableError(_FACTORY_MR, "merge request")]

        for failure in unreadable:
            with self.subTest(failure=type(failure).__name__):
                with patch("teatree.approvals.operator_identity.OperatorIdentity.merger_problem", side_effect=failure):
                    [signal] = self._signals()

                assert signal.kind == "factory_followup.merged"
                assert "the merger could not be read back" in signal.summary
                assert "merged_by" not in signal.payload

    def test_a_failure_of_the_read_back_itself_is_not_reported_as_an_unreadable_merger(self) -> None:
        self._factory_mr()

        with (
            patch("teatree.approvals.operator_identity.OperatorIdentity.merger_problem", side_effect=RuntimeError),
            self.assertLogs("teatree.merge_gates.own_mr_head", "ERROR"),
        ):
            [wait] = self._signals()
            assert wait.kind == "factory_followup.waiting"
            assert "RuntimeError" in wait.summary
            assert wait.payload["head_sha"] == HEAD


class TestAClearForAnotherRepositoryIsRefusedInsideTheOperatorsScope(_ScannerHarness):
    def test_a_clear_the_keystone_resolves_to_another_repository_is_operator_refused_and_nothing_is_merged(
        self,
    ) -> None:
        self.keystone.clear_id = issued_clear(350, project=_BILLINGAPI_SLUG).pk
        self._factory_mr()

        assert self._scan() == ["factory_followup.operator_refused"]

        assert self.relay.asked(Verb.MERGE) == []
        assert self.keystone.default_merges == []


class TestAnAfkFactoryMergeRequestOnAListedRepoIsApprovedThroughTheRealPostureGate(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture this test exercises")
        self.enterContext(second_opinion_allows())
        declare_factory_logins(self, {"gitlab.com": ["factory-bot"]})
        for target, real in [
            ("factory_policy_applies", factory_policy_applies),
            ("check_on_behalf", check_on_behalf),
            ("assert_not_blocked", assert_not_blocked),
            ("publish_or_blocked", publish_or_blocked),
        ]:
            self.enterContext(patch(f"teatree.approvals.operator_identity.{target}", real))

    def test_the_operator_approves_through_the_writer_under_the_lifted_posture_and_the_merge_follows(self) -> None:
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: [_FACTORY_SLUG]}})
        self._factory_mr()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merged"
        assert f"as the operator {OPERATOR}" in signal.summary
        assert signal.payload["merged_by"] == OPERATOR
        assert f"as the operator {OPERATOR}" in self.merge_requests[_FACTORY_MR].gate_notes[0]["body"]
        assert [asked.account for asked in self.relay.requests] == [OPERATOR, OPERATOR]
        assert self.events == ["clear", "approve", "merge"]
        assert not OnBehalfApproval.objects.exists()

    def _merged_with_the_list_holding(self, listed: list[str]) -> None:
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: listed}})
        self._factory_mr()

        assert self._scan() == ["factory_followup.merged"]

        assert [asked.verb for asked in self.relay.requests] == [Verb.APPROVE, Verb.MERGE]
        assert self.events == ["clear", "approve", "merge"]

    def test_a_factory_authored_merge_request_is_approved_and_merged_with_an_empty_list(self) -> None:
        self._merged_with_the_list_holding([])

    def test_a_factory_authored_merge_request_is_approved_and_merged_with_only_another_repository_listed(self) -> None:
        self._merged_with_the_list_holding([_BILLINGAPI_SLUG])


_FACTORY_MR_2 = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/351"


class TestAFactoryMergeRequestIsApprovedAndMergedThroughTheRealWriter(_ScannerHarness):
    """The real scanner, identity module and writer on its socket; only GitLab, as the writer meets it, counts calls."""

    @contextmanager
    def _writer(
        self, forge: CountingForge | ForgePerMergeRequest, owner_pool: UserFallbackStore | None = None
    ) -> Generator[None]:
        with writer_with_owner_pool(forge, owner_pool) as (socket, seen):
            self.writer_ledger = seen
            relay = ForgeWriterRelay(socket)
            with patch(
                "teatree.approvals.operator_identity.ForgeWriterRelay", SimpleNamespace(for_venue=lambda: relay)
            ):
                yield

    def test_each_verb_of_the_tick_leaves_a_ledger_row_naming_the_item_the_head_the_owner_and_the_run(self) -> None:
        self._factory_mr()
        with self._writer(CountingForge()):
            self._signals()

        rows = self.writer_ledger.recorded
        assert [(row.kind, row.status, row.project, row.item, row.head_sha) for row in rows] == [
            ("approve", "landed", _FACTORY_SLUG, "merge_requests/350", HEAD),
            ("merge", "landed", _FACTORY_SLUG, "merge_requests/350", HEAD),
        ]
        assert [json.loads(row.written_as)["account"] for row in rows] == [OPERATOR, OPERATOR]
        assert all(row.run_id for row in rows)

    def test_with_every_gate_met_one_tick_approves_and_merges_through_the_writer_and_reads_no_secret(self) -> None:
        self._factory_mr()
        forge = CountingForge()
        with self._writer(forge), store_holding({}) as secret_store:
            signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.merged"]
        assert forge.landed == [("POST", "notes"), ("POST", "approve"), ("PUT", "merge")]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        assert secret_store.reads == []
        assert self.keystone.default_merges == []

    def _ticketed(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, url=_FACTORY_MR, repo=_FACTORY_SLUG, iid="350")
        merge_verdict(ticket, HEAD, **_PASSING)
        met = Resurrection(GateState.MET, "no test the target removed is back")
        self.enterContext(patch("teatree.merge_gates.own_mr_merge.check_resurrected", lambda *_a, **_k: met))

    def test_on_a_merge_train_project_the_operator_puts_the_head_on_the_train_and_nothing_merges_yet(self) -> None:
        self._factory_mr()
        self._ticketed()
        forge = CountingForge(merge_trains=True)
        with self._writer(forge):
            signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.train_joined"]
        assert forge.landed == [("POST", "notes"), ("POST", "approve"), ("POST", "350")]
        [(_method, url, token, body)] = [write for write in forge.writes if "/merge_trains/" in write[1]]
        assert url.endswith(f"{_FACTORY_SLUG}/merge_trains/merge_requests/350")
        assert (token, body) == (POOL_TOKEN, {"sha": HEAD, "squash": True, "auto_merge": True})
        assert self.keystone.default_merges == []

    def test_a_title_edited_after_the_scan_never_joins_the_train(self) -> None:
        self._factory_mr()
        self._ticketed()
        forge = CountingForge(merge_trains=True, title="feat: a change, edited after the scan")
        with self._writer(forge):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.merge_refused"
        assert "changed after the merge-message scan" in signal.summary
        assert [write for write in forge.writes if "/merge_trains/" in write[1]] == []

    def test_the_writer_scans_the_live_text_itself_before_the_head_joins_the_train(self) -> None:
        self._factory_mr()
        self._ticketed()
        footer = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
        self.keystone.message = PrMessage(title="feat: a change", body=footer)
        forge = CountingForge(merge_trains=True, description=footer)
        with self._writer(forge):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.merge_refused"
        assert [write for write in forge.writes if "/merge_trains/" in write[1]] == []

    def test_with_the_person_credential_absent_nothing_is_approved_or_merged_and_the_gate_note_names_why(self) -> None:
        def unreadable() -> str:
            raise SecretUnreadableError

        absent = UserFallbackStore(fetch=unreadable, admits=inside_factory_repositories, noun="owner pool")
        cases = {
            "approval": ({}, "factory_followup.approve_refused"),
            "merge only": ({"approvers": [approval(OPERATOR, AFTER_PUSH)]}, "factory_followup.merge_refused"),
        }
        for case, (fields, kind) in cases.items():
            with self.subTest(case=case):
                self._factory_mr(**fields)
                forge = CountingForge()
                with self._writer(forge, absent), no_own_token_of_the_person():
                    [signal] = self._signals()

                assert signal.kind == kind
                assert "could not establish an approving identity" in str(
                    self.merge_requests[_FACTORY_MR].gate_notes[0]["body"]
                )
                assert (forge.reads, forge.writes) == ([], [])
                assert self.keystone.default_merges == []

    def test_two_ready_merge_requests_are_each_approved_and_merged_before_the_next_is_touched(self) -> None:
        self._factory_mr()
        self.merge_requests[_FACTORY_MR_2] = FakeMergeRequest(_FACTORY_MR_2)
        self.listed["factory-bot"].append(_FACTORY_MR_2)
        self.verdicts[351] = cold_review(351)
        forges = ForgePerMergeRequest(350, 351)
        with self._writer(forges):
            kinds = self._scan()

        assert kinds == ["factory_followup.merged"] * 2
        assert forges.landed == [
            (iid, method, action)
            for iid in (350, 351)
            for method, action in [("POST", "notes"), ("POST", "approve"), ("PUT", "merge")]
        ]

    def test_a_merge_request_already_approved_by_a_non_author_at_the_live_head_merges_without_a_second_approval(
        self,
    ) -> None:
        self._factory_mr(approvers=[approval(OPERATOR, AFTER_PUSH)])
        forge = CountingForge(approvers=[(OPERATOR, APPROVED_AT)])
        asked: list[Verb] = []
        owner_verb = ForgeWriterRelay.owner_verb

        def recording(relay: ForgeWriterRelay, request: OwnerRequest) -> httpx.Response:
            asked.append(request.verb)
            return owner_verb(relay, request)

        with self._writer(forge), patch.object(ForgeWriterRelay, "owner_verb", recording):
            kinds = self._scan()

        assert kinds == ["factory_followup.merged"]
        assert forge.landed == [("PUT", "merge")]
        assert asked == [Verb.MERGE]


class TestAFactoryProductMergeRequestIsMergedThroughTheRealWriter(_ScannerHarness):
    """The real scanner, identity module and writer on its socket; only GitLab, as the writer meets it, counts calls."""

    @contextmanager
    def _writer(self, forge: CountingForge) -> Generator[None]:
        with writer_with_owner_pool(forge, owner_pool()) as (socket, seen):
            self.writer_ledger = seen
            relay = ForgeWriterRelay(socket)
            with patch(
                "teatree.approvals.operator_identity.ForgeWriterRelay", SimpleNamespace(for_venue=lambda: relay)
            ):
                yield

    def test_the_merge_leaves_a_ledger_row_naming_the_item_the_head_the_owner_and_the_run(self) -> None:
        self._bot_product_mr()
        with self._writer(CountingForge(approvers=[(COLLEAGUE, APPROVED_AT)])):
            self._scan()

        [row] = self.writer_ledger.recorded
        assert (row.kind, row.status, row.project, row.item, row.head_sha) == (
            "merge",
            "landed",
            _BOT_PRODUCT_SLUG,
            "merge_requests/90",
            HEAD,
        )
        assert json.loads(row.written_as)["account"] == OPERATOR
        assert row.run_id

    def test_a_colleague_approved_factory_product_merge_request_is_merged_with_the_owner_credential(self) -> None:
        self._bot_product_mr()
        forge = CountingForge(approvers=[(COLLEAGUE, APPROVED_AT)])

        with self._writer(forge):
            kinds = self._scan()

        assert kinds == ["factory_followup.merged"]
        assert forge.landed == [("PUT", "merge")]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        assert self.keystone.default_merges == []

    def test_on_his_order_the_writer_approves_and_merges_it_with_no_colleague(self) -> None:
        _his_order(_BOT_PRODUCT_MR)
        self.verdict = cold_review(90, project=_BOT_PRODUCT_SLUG)
        self._bot_product_mr(approvers=[])
        forge = CountingForge(approvers=[])

        with self._writer(forge):
            kinds = self._scan()

        assert kinds == ["factory_followup.merged"]
        assert [action for _method, action in forge.landed][-2:] == ["approve", "merge"]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}

    def test_an_approval_the_writer_does_not_see_at_its_live_head_leaves_the_merge_unsent(self) -> None:
        self._bot_product_mr()
        forge = CountingForge(approvers=[])

        with self._writer(forge):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.merge_refused"
        assert "no colleague approved the merge request at c0ffee12" in signal.summary
        assert forge.writes == []


class TestASubstrateFactoryMergeRequestPresentsTheOwnersStandingDelegation(TestCase):
    def setUp(self) -> None:
        self.gate = _SubstrateGate()
        self.auto_merged_pinger = MagicMock()
        self.pinger = MagicMock()
        owners = {"example-group/tooling/example-factory": _KEYSTONE_OVERLAY}
        self.enterContext(patch("teatree.core.overlay_loader.infer_overlay_for_url", lambda slug: owners.get(slug, "")))
        self.verdict = cold_review(350, blast_class="substrate")
        merge_request = FakeMergeRequest(_FACTORY_MR)
        self.enterContext(
            patch.object(
                merge_request,
                "detail",
                return_value={**merge_request.detail(), "title": "Delegated substrate change"},
            )
        )
        green = SimpleNamespace(
            for_ref=lambda _ref: SimpleNamespace(
                gitlab_checks=lambda *, head_sha: GitLabChecks("green"),
                pr_changed_paths=lambda: ["src/teatree/ops/feature.py"],
            )
        )
        self.enterContext(patch("teatree.merge_gates.own_mr_head.CodeHostQuery", green))
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: merge_request),
            ("declared_identities_for_url", lambda _url: ("factory-bot",)),
            ("authorizing_verdict_at", lambda **_: self.verdict),
        ]:
            self.enterContext(patch(f"teatree.merge_gates.own_mr_merge.{target}", value))
        for target, value in [
            ("CallCommandMergeKeystone", lambda: self.gate),
            ("NotifyWithFallbackSubstratePinger", lambda: self.pinger),
            ("ping_substrate_auto_merged", self.auto_merged_pinger),
        ]:
            self.enterContext(patch(f"teatree.merge_gates.keystone_merge.{target}", value))
        _OperatorSeams([], {_FACTORY_MR: merge_request}).patch_into(self)

    def _scan(self) -> ScanSignal:
        host = MagicMock(forge="gitlab")
        host.list_my_prs.side_effect = lambda *, author: (
            [{"web_url": _FACTORY_MR, "labels": []}] if author == "factory-bot" else []
        )
        [signal] = OwnMrMergeScanner(
            hosts=(host,),
            owner_identities=("the-owner",),
            overlay_name="t3-teatree",
            merge_guard=lambda _url: MergeGuard(allowed=True),
        ).scan()
        return signal

    def test_the_grant_of_the_overlay_owning_the_repo_merges_it(self) -> None:
        record_substrate_auto_merge_grant(_KEYSTONE_OVERLAY, "the-owner")

        signal = self._scan()

        assert signal.kind == "factory_followup.merged", signal.summary
        assert self.gate.presented == ["the-owner"]
        clear = MergeClear.objects.get()
        assert clear.blast_class == MergeClear.BlastClass.SUBSTRATE
        self.auto_merged_pinger.assert_called_once()
        call = self.auto_merged_pinger.call_args
        assert call.args == (self.pinger,)
        assert call.kwargs["pr"].url == _FACTORY_MR
        assert call.kwargs["pr"].number == 350
        assert call.kwargs["pr"].title == "Delegated substrate change"
        assert call.kwargs["clear"] == clear
        assert call.kwargs["authorizer"] == "the-owner"
        assert call.kwargs["merged_sha"] == HEAD

    def test_without_a_grant_it_stays_held_for_the_owner(self) -> None:
        signal = self._scan()

        assert signal.kind == "factory_followup.merge_refused"
        assert self.gate.presented == [""]

    def test_a_logic_merge_request_presents_no_delegation_and_sends_no_owner_notification(self) -> None:
        record_substrate_auto_merge_grant(_KEYSTONE_OVERLAY, "the-owner")
        self.verdict.blast_class = "logic"

        signal = self._scan()

        assert signal.kind == "factory_followup.merged", signal.summary
        assert self.gate.presented == [""]
        self.auto_merged_pinger.assert_not_called()


_FAILING = {
    "test_value": "FAIL: tests/t.py::test_x is REDUNDANT, pinned by tests/t.py::test_y",
    "cleanliness": "FAIL: x.py:3 smuggled Any",
}


class _TicketedFactoryHarness(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=self.ticket, url=_FACTORY_MR, repo=_FACTORY_SLUG, iid="350")
        self._factory_mr()
        self.resurrected = Resurrection(GateState.MET, "no test the target removed is back")
        self.checked: list[str] = []
        self.fetched_with: list[str] = []
        self.enterContext(
            patch(
                "teatree.merge_gates.own_mr_merge.check_resurrected",
                lambda ref, *, target_branch, head, token: (
                    self.checked.append(head),
                    self.fetched_with.append(token),
                    self.resurrected,
                )[-1],
            )
        )

    def _critics(self) -> QuerySet[CriticDispatch]:
        return CriticDispatch.objects.filter(ticket=self.ticket, transition="merge", head_sha=HEAD)

    def _coding_tasks(self) -> QuerySet[Task]:
        return Task.objects.filter(ticket=self.ticket, phase="coding")


class TestTheNoteNamesFactoryWorkRunningOnTheTicketOfAnOpenMergeRequest(_TicketedFactoryHarness):
    _CALLED_FROM: ClassVar[dict[str, str]] = {
        "planning": Ticket.State.WORK_STARTED,
        "coding": Ticket.State.PLAN_RECORDED,
    }

    def _work(self, phase: str, *, status: str = Task.Status.PENDING) -> Task:
        """Work on the ticket as a rework leaves it: back in the state the phase is called from, its MR still open."""
        if called_from := self._CALLED_FROM.get(phase):
            Ticket.objects.filter(pk=self.ticket.pk).update(state=called_from)
            self.ticket.refresh_from_db()
        session = Session.objects.create(ticket=self.ticket, agent_id=phase)
        return Task.objects.create(ticket=self.ticket, session=session, phase=phase, status=status)

    def _body(self) -> str:
        self._scan()
        return str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_coding_task_in_flight_is_named_with_what_a_push_from_it_voids(self) -> None:
        task = self._work("coding")

        body = self._body()

        assert f"coding task {task.pk} is pending" in body
        assert f"voids the review, CLEAR and attestation recorded at {HEAD[:8]}" in body

    def test_a_re_plan_in_flight_is_named_too_and_follows_the_task_state(self) -> None:
        task = self._work("planning")
        assert f"planning task {task.pk} is pending" in self._body()

        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)

        assert f"planning task {task.pk} is claimed" in self._body()
        assert len(self.merge_requests[_FACTORY_MR].gate_notes) == 1

    def test_finished_work_and_other_phases_are_not_named(self) -> None:
        self._work("coding", status=Task.Status.COMPLETED)
        self._work("reviewing")

        assert "Factory work" not in self._body()

    def test_a_merge_request_with_no_work_in_flight_has_no_work_section(self) -> None:
        assert "Factory work" not in self._body()

    def test_the_fix_round_the_keystone_starts_is_named_on_the_next_scan(self) -> None:
        merge_verdict(self.ticket, HEAD, **_FAILING)
        self._scan()

        [task] = self._coding_tasks()

        assert f"coding task {task.pk} is pending" in self._body()


class TestTheNoteNamesFactoryWorkOnAHandMadeMergeRequest(_ScannerHarness):
    """A merge request no ledger row, `pr_urls` entry or CLEAR ties to a ticket is still tied to its issue by branch."""

    def _ticket_for_issue(self, number: int, *, slug: str = _FACTORY_SLUG) -> Ticket:
        return Ticket.objects.create(
            issue_url=f"https://gitlab.com/{slug}/-/work_items/{number}",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.PLAN_RECORDED,
        )

    def _re_plan(self, ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        return Task.objects.create(ticket=ticket, session=session, phase="planning")

    def _body(self, branch: str) -> str:
        self._factory_mr(source_branch=branch)
        self._scan()
        return str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_re_plan_on_the_issue_the_branch_names_is_announced_on_the_merge_request(self) -> None:
        task = self._re_plan(self._ticket_for_issue(350))

        body = self._body("350-fix-container-check-test")

        assert f"planning task {task.pk} is pending" in body

    def test_a_branch_that_names_no_issue_announces_nothing(self) -> None:
        self._re_plan(self._ticket_for_issue(350))

        assert "Factory work" not in self._body("feature-container-check")

    def _ticket_keyed_by_the_merge_request(self) -> Ticket:
        return Ticket.objects.create(
            issue_url=_FACTORY_MR, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED
        )

    def test_a_re_plan_on_the_branch_issue_is_announced_beside_a_reviewer_role_ticket_keyed_by_the_url(self) -> None:
        Ticket.objects.create(
            issue_url=_FACTORY_MR, overlay="t3-teatree", role=Ticket.Role.REVIEWER, state=Ticket.State.NOT_STARTED
        )
        task = self._re_plan(self._ticket_for_issue(350))

        assert f"planning task {task.pk} is pending" in self._body("350-fix-container-check-test")

    def test_a_coding_task_on_the_ticket_keyed_by_the_merge_request_url_is_announced(self) -> None:
        ticket = self._ticket_keyed_by_the_merge_request()
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")

        assert f"coding task {task.pk} is pending" in self._body("feature-container-check")

    def test_reviewing_work_on_the_ticket_keyed_by_the_merge_request_url_is_not_announced(self) -> None:
        ticket = self._ticket_keyed_by_the_merge_request()
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing")

        assert "Factory work" not in self._body("feature-container-check")

    def test_the_same_issue_number_in_another_repository_announces_nothing(self) -> None:
        self._re_plan(self._ticket_for_issue(350, slug="example-group/tooling/billingapi"))

        assert "Factory work" not in self._body("350-fix-container-check-test")


class TestAParkedCriticIsShownAndReArmedOnABoundedSchedule(_TicketedFactoryHarness):
    def _park_the_critic(self, *, parked_for: timedelta) -> None:
        self._critics().update(attempts=MAX_DISPATCH_ATTEMPTS, deadline=timezone.now() - parked_for)
        Task.objects.filter(ticket=self.ticket, phase="critic_reviewing", status=Task.Status.PENDING).update(
            status=Task.Status.FAILED
        )

    def _critic_row(self) -> str:
        [row] = [
            line
            for line in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"]).splitlines()
            if line.startswith("- merge critic")
        ]
        return row

    def _critic_tasks(self) -> int:
        return Task.objects.filter(ticket=self.ticket, phase="critic_reviewing").count()

    def test_a_critic_that_died_on_every_attempt_is_parked_and_the_note_says_when_it_is_re_armed(self) -> None:
        self._scan()
        self._park_the_critic(parked_for=timedelta(minutes=1))

        assert self._scan() == ["factory_followup.critic_parked"]

        assert "critic parked" in self._critic_row()
        assert f"died on {MAX_DISPATCH_ATTEMPTS} attempts" in self._critic_row()
        assert f"re-arm 1 of {MAX_PARKED_REARMS}" in self._critic_row()
        assert self._critic_tasks() == 1

    def test_a_parked_critic_is_re_armed_once_the_delay_has_passed(self) -> None:
        self._scan()
        self._park_the_critic(parked_for=PARKED_REARM_DELAY + timedelta(minutes=1))

        assert self._scan() == ["factory_followup.critic_armed"]

        assert self._critic_tasks() == 2
        assert self._critics().get().attempts == MAX_DISPATCH_ATTEMPTS
        assert self.events == []

    def test_a_parked_critic_whose_dispatch_has_no_deadline_is_re_armed_on_the_next_scan(self) -> None:
        self._scan()
        self._park_the_critic(parked_for=timedelta(minutes=1))
        self._critics().update(deadline=None)

        assert self._scan() == ["factory_followup.critic_armed"]

        assert self._critic_tasks() == 2

    def test_every_re_arm_buys_one_attempt_and_the_next_scan_does_not_arm_a_second_critic(self) -> None:
        self._scan()
        self._park_the_critic(parked_for=PARKED_REARM_DELAY + timedelta(minutes=1))
        self._scan()

        assert self._scan() == ["factory_followup.critic_running"]

        assert self._critic_tasks() == 2

    def test_the_re_arms_are_bounded_and_the_note_then_says_they_are_spent(self) -> None:
        self._scan()
        for _ in range(MAX_PARKED_REARMS):
            self._park_the_critic(parked_for=PARKED_REARM_DELAY + timedelta(minutes=1))
            assert self._scan() == ["factory_followup.critic_armed"]
        self._park_the_critic(parked_for=PARKED_REARM_DELAY + timedelta(minutes=1))

        assert self._scan() == ["factory_followup.critic_parked"]

        assert self._critic_tasks() == 1 + MAX_PARKED_REARMS
        assert f"{MAX_PARKED_REARMS} re-arms are spent" in self._critic_row()
        assert self._critic_row().startswith("- merge critic: missing")

    def test_a_critic_that_is_only_running_is_not_called_parked(self) -> None:
        self._scan()

        self._scan()

        assert "parked" not in self._critic_row()

    def test_a_verdict_that_landed_after_the_park_is_judged_not_re_armed(self) -> None:
        self._scan()
        self._park_the_critic(parked_for=PARKED_REARM_DELAY + timedelta(minutes=1))
        merge_verdict(self.ticket, HEAD, **_PASSING)

        assert self._scan() == ["factory_followup.merged"]

        assert self._critic_tasks() == 1


class TestAFactoryMergeRequestWithAnOwningTicketWaitsForItsCriticBeforeApproval(_TicketedFactoryHarness):
    def test_with_no_verdict_the_critic_is_armed_and_nothing_is_approved_cleared_or_merged(self) -> None:
        assert self._scan() == ["factory_followup.critic_armed"]

        assert self._critics().count() == 1
        assert self.events == []
        assert not MergeClear.objects.exists()

    def test_the_armed_critic_is_given_the_exhaustive_contract_and_the_unchanged_list(self) -> None:
        self._scan()

        contract = Task.objects.get(ticket=self.ticket, phase="critic_reviewing").execution_reason

        assert EXHAUSTIVE_TEST_VALUE_RULE in contract
        assert "NIT TEXT: a NIT on the factory's own merge request is recorded, never posted" in contract
        assert "`@override`" in contract
        assert "PRIOR ROUNDS" in contract
        assert "UNCHANGED SINCE THE LAST PASS: no earlier round passed `test_value`" in contract

    def test_a_critic_that_is_running_is_not_armed_twice(self) -> None:
        self._scan()

        assert self._scan() == ["factory_followup.critic_running"]

        assert self._critics().count() == 1
        assert Task.objects.filter(ticket=self.ticket, phase="critic_reviewing").count() == 1

    def test_a_critic_that_is_running_costs_no_contract_read_on_the_next_scan(self) -> None:
        self._scan()

        with patch(
            "teatree.merge_gates.own_mr_merge.unchanged_since_pass_block", wraps=unchanged_since_pass_block
        ) as read:
            assert self._scan() == ["factory_followup.critic_running"]

        read.assert_not_called()

    def test_a_passing_verdict_clears_then_approves_then_merges_in_that_order(self) -> None:
        merge_verdict(self.ticket, HEAD, **_PASSING)

        assert self._scan() == ["factory_followup.merged"]

        assert self.events == ["clear", "approve", "merge"]
        [asked] = self.relay.asked(Verb.APPROVE)
        assert (asked.project, asked.head, asked.account) == (_FACTORY_SLUG, HEAD, OPERATOR)

    def test_a_failing_verdict_starts_one_fix_round_holding_every_citation(self) -> None:
        merge_verdict(self.ticket, HEAD, **_FAILING)

        assert self._scan() == ["factory_followup.critic_failed"]
        assert self._scan() == ["factory_followup.critic_failed"]

        assert self.events == []
        [task] = self._coding_tasks()
        for citation in ("tests/t.py::test_x is REDUNDANT, pinned by tests/t.py::test_y", "x.py:3 smuggled Any"):
            assert citation in task.execution_reason

    def test_the_fix_round_is_started_on_an_ignored_ticket_too(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.IGNORED)
        merge_verdict(self.ticket, HEAD, **_FAILING)

        assert self._scan() == ["factory_followup.critic_failed"]
        assert self._scan() == ["factory_followup.critic_failed"]

        assert self._coding_tasks().count() == 1
        assert self.events == []

    def test_a_conflicting_branch_gets_no_critic_and_one_fix_round_naming_its_target(self) -> None:
        self._factory_mr(has_conflicts=True, target_branch="release/1")

        assert self._scan() == ["factory_followup.branch_conflicts"]
        assert self._scan() == ["factory_followup.branch_conflicts"]

        assert not self._critics().exists()
        [task] = self._coding_tasks()
        assert "release/1" in task.execution_reason
        assert self.events == []

    def test_a_gate_that_is_still_open_is_reported_not_silent(self) -> None:
        self.checks = "pending"

        [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert "the pipeline is still running" in signal.summary
        assert not self._critics().exists()


@pytest.mark.usefixtures("e2e_scene")
class TestAFactoryMergeRequestThatChangesASpecWaitsForItsRunBeforeApproval(_TicketedFactoryHarness):
    def setUp(self) -> None:
        super().setUp()
        self.product_mr_url = f"https://gitlab.com/{_BOT_PRODUCT_SLUG}/-/merge_requests/350"
        self.merge_requests.pop(_FACTORY_MR)
        self.listed["factory-bot"].remove(_FACTORY_MR)
        PullRequest.objects.filter(ticket=self.ticket).update(url=self.product_mr_url, repo=_BOT_PRODUCT_SLUG)
        self._bot_product_mr(self.product_mr_url)
        self.verdict = cold_review(350, project=_BOT_PRODUCT_SLUG)
        Ticket.objects.filter(pk=self.ticket.pk).update(
            issue_url=f"https://gitlab.com/{_BOT_PRODUCT_SLUG}/-/work_items/20", repos=["example-client"]
        )
        self.ticket.refresh_from_db()
        self.ticket.merge_extra(set_keys={CUSTOMER_CHOICE_KEY: {"customer": "tenanta"}})
        Worktree.objects.create(
            overlay=FACTORY_OVERLAY,
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": "/nowhere"},
        )
        self.merge_requests[self.product_mr_url].diffs = [
            {"new_path": _SMOKE_SPEC, "old_path": _SMOKE_SPEC, "new_file": True}
        ]

    def _record_green(self, *, tenant: str, target: str = "dev") -> None:
        evidence = E2eRunEvidence(result="green", posted_url=_EVIDENCE_NOTE, target=target, tenant=tenant)
        E2eMandatoryRun.record_evidence(ticket=self.ticket, head_sha=HEAD, spec=_SMOKE_SPEC, evidence=evidence)

    def test_a_spec_with_no_run_holds_the_merge_request_and_the_note_names_the_missing_leg(self) -> None:
        [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert f"e2e runs: {_SMOKE_SPEC} on any tenant dev or qa" in signal.summary
        assert self.events == []
        assert self.keystone.issued == []
        assert self.keystone.merged == []
        [note] = self.merge_requests[self.product_mr_url].gate_notes
        assert f"e2e runs: missing — {_SMOKE_SPEC} on any tenant dev or qa" in str(note["body"])

    def test_the_run_on_its_tenants_dev_updates_the_waiting_note_and_lets_the_product_merge(self) -> None:
        [waiting] = self._signals()
        assert waiting.kind == "factory_followup.waiting"
        [note] = self.merge_requests[self.product_mr_url].gate_notes
        note_id = note["id"]
        assert "e2e runs: missing" in str(note["body"])
        assert self.events == []
        assert self.keystone.issued == []
        assert self.keystone.merged == []

        self._record_green(tenant="tenanta")

        assert self._scan() == ["factory_followup.merged"]
        [note] = self.merge_requests[self.product_mr_url].gate_notes
        assert note["id"] == note_id
        assert "e2e runs: met" in str(note["body"])
        assert self.keystone.issued
        assert self.keystone.merged == self.keystone.issued

    def _after_failed_summary_update(self, *, target: str) -> ScanSignal:
        [waiting] = self._signals()
        assert waiting.kind == "factory_followup.waiting"
        merge_request = self.merge_requests[self.product_mr_url]
        [note] = merge_request.gate_notes
        note_id = note["id"]
        self._record_green(tenant="tenanta", target=target)

        with patch.object(FakeMergeRequest, "gate_note", side_effect=httpx.ConnectError("forge down")) as unavailable:
            [signal] = self._signals()

        assert unavailable.call_count == 2
        [note] = merge_request.gate_notes
        assert note["id"] == note_id
        assert "e2e runs: missing" in str(note["body"])
        return signal

    def test_matching_posted_proof_still_merges_when_its_summary_update_fails(self) -> None:
        signal = self._after_failed_summary_update(target="dev")

        assert signal.kind == "factory_followup.merged"
        assert self.keystone.issued
        assert self.keystone.merged == self.keystone.issued

    def test_a_proof_off_the_deployed_environments_still_waits_when_its_summary_update_fails(self) -> None:
        signal = self._after_failed_summary_update(target="local")

        assert signal.kind == "factory_followup.waiting"
        assert self.keystone.issued == []
        assert self.keystone.merged == []

    def test_a_transient_summary_failure_is_retried_without_losing_the_merge_or_its_note(self) -> None:
        [waiting] = self._signals()
        assert waiting.kind == "factory_followup.waiting"
        merge_request = self.merge_requests[self.product_mr_url]
        [note] = merge_request.gate_notes
        note_id = note["id"]
        self._record_green(tenant="tenanta")
        original = FakeMergeRequest.gate_note
        unavailable = httpx.ConnectError("forge down")
        reads = 0

        def fail_once(request: FakeMergeRequest, author: str) -> dict[str, Any] | None:
            nonlocal reads
            reads += 1
            if reads == 1:
                raise unavailable
            return original(request, author)

        with patch.object(FakeMergeRequest, "gate_note", fail_once):
            assert self._scan() == ["factory_followup.merged"]

        [note] = merge_request.gate_notes
        assert note["id"] == note_id
        assert "e2e runs: met" in str(note["body"])
        assert self.keystone.issued
        assert self.keystone.merged == self.keystone.issued

    def test_a_forge_diff_that_cannot_be_read_holds_the_merge_request_unchecked(self) -> None:
        with patch.object(FakeMergeRequest, "changes", side_effect=httpx.ConnectError("forge down")):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert "e2e runs" in signal.summary
        [note] = self.merge_requests[self.product_mr_url].gate_notes
        assert "e2e runs: unchecked" in str(note["body"])
        assert self.events == []
        assert self.keystone.issued == []
        assert self.keystone.merged == []


class TestEveryScanLeavesOneStatusNoteOnAFactoryMergeRequest(_TicketedFactoryHarness):
    def _merge_request(self) -> FakeMergeRequest:
        return self.merge_requests[_FACTORY_MR]

    def test_the_note_lists_every_gate_and_a_rescan_with_no_change_writes_nothing(self) -> None:
        self._scan()
        self._scan()

        [note] = self._merge_request().gate_notes
        assert self._merge_request().writes == ["post"]
        assert str(note["body"]).startswith(GATE_NOTE_MARKER)
        for gate in (
            "branch current",
            "threads resolved",
            "CI green",
            "e2e runs",
            "cold review",
            "merge critic",
            "owner approval",
            "CLEAR",
        ):
            assert gate in str(note["body"])
        assert "the merge critic is judging this head" in str(note["body"])

    def test_a_change_edits_the_same_note(self) -> None:
        self._scan()
        merge_verdict(self.ticket, HEAD, **_PASSING)

        assert self._scan() == ["factory_followup.merged"]

        assert self._merge_request().writes == ["post", "operator-note", "put"]
        [note] = self._merge_request().gate_notes
        assert "merge critic: met" in str(note["body"])

    def test_a_held_merge_request_names_the_gate_in_its_note(self) -> None:
        self._factory_mr(has_conflicts=True)

        self._scan()

        assert "branch current: missing" in str(self._merge_request().gate_notes[0]["body"])

    def test_a_credential_that_is_not_a_declared_bot_posts_no_note_and_the_decision_stands(self) -> None:
        self._factory_mr(username="the-owner")

        [signal] = self._signals()

        assert signal.kind == "factory_followup.critic_armed"
        assert "note_unposted" in signal.summary
        assert self._merge_request().writes == []

    def test_a_note_that_cannot_be_written_never_costs_the_decision(self) -> None:
        with patch.object(FakeMergeRequest, "post_note", side_effect=RuntimeError("forge down")):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.critic_armed"
        assert "note_failed" in signal.summary


class TestADeletionOnlyPushIsJudgedByTheCarryOverBeforeAColdReviewIsArmed(_TicketedFactoryHarness):
    def setUp(self) -> None:
        super().setUp()
        self.verdict = None

    _carry_path = "teatree.merge_gates.own_mr_merge.carry_over_deletion_only"

    def _carries(self, *_args: object, **_kwargs: object) -> CarryResult:
        self.verdict = cold_review(350)
        return CarryResult(carried=True, reason="deleted tests since 1a2b3c4d")

    def test_a_carried_head_goes_on_to_the_critic_with_no_cold_review(self) -> None:
        with patch(self._carry_path, side_effect=self._carries):
            assert self._scan() == ["factory_followup.critic_armed"]

        self.armed.assert_not_called()
        assert "carried: deleted tests since 1a2b3c4d" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_carried_head_still_waits_for_its_own_checks(self) -> None:
        self.checks = "pending"

        with patch(self._carry_path, side_effect=self._carries):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert "the pipeline is still running" in signal.summary
        assert not self._critics().exists()

    def test_a_push_the_carry_refuses_gets_its_cold_review_as_before(self) -> None:
        refused = CarryResult.refused("tests/test_a.py gains 1 line(s)")

        with patch(self._carry_path, return_value=refused):
            assert self._scan() == ["factory_followup.review_armed"]

        assert "so the full chain runs" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_delta_the_forge_cannot_serve_never_stops_the_scan(self) -> None:
        with patch(self._carry_path, side_effect=RuntimeError("forge down")):
            assert self._scan() == ["factory_followup.review_armed"]

    def test_a_merge_request_with_no_ticket_is_never_carried(self) -> None:
        PullRequest.objects.all().delete()
        with patch(self._carry_path, side_effect=self._carries) as carry:
            self._scan()

        carry.assert_not_called()


_ONLY_TEST_VALUE = {"test_value": "FAIL: tests/t.py::test_x REDUNDANT", "cleanliness": "x.py:3"}


class TestTheMergeCriticRoundBoundInTheScan(_TicketedFactoryHarness):
    def _questions(self) -> "QuerySet[DeferredQuestion]":
        return DeferredQuestion.objects.filter(dedupe_marker__startswith="critic-rounds:")

    def test_three_failed_heads_ask_the_owner_once_and_start_no_more_fix_rounds(self) -> None:
        for head in ("a" * 40, "b" * 40, HEAD):
            merge_verdict(self.ticket, head, **_ONLY_TEST_VALUE)

        assert self._scan() == ["factory_followup.critic_bound"]
        assert self._scan() == ["factory_followup.critic_bound"]

        assert self._questions().count() == 1
        assert not self._coding_tasks().exists()
        assert self.events == []

    def test_three_failures_at_one_head_are_one_round_and_ask_nothing(self) -> None:
        for _ in range(3):
            merge_verdict(self.ticket, HEAD, **_ONLY_TEST_VALUE)

        assert self._scan() == ["factory_followup.critic_failed"]

        assert not self._questions().exists()
        assert self._coding_tasks().count() == 1

    def test_a_granted_waiver_lets_the_merge_request_through(self) -> None:
        merge_verdict(self.ticket, HEAD, **_ONLY_TEST_VALUE)
        CriticItemWaiver.grant(
            ticket=self.ticket, slug="test_value", approved_by="the-owner", why="the pins are deliberate"
        )

        assert self._scan() == ["factory_followup.merged"]

        assert self.events == ["clear", "approve", "merge"]

    def test_the_owners_answer_waive_it_is_applied_by_the_next_scan(self) -> None:
        for head in ("a" * 40, "b" * 40, HEAD):
            merge_verdict(self.ticket, head, **_ONLY_TEST_VALUE)
        assert self._scan() == ["factory_followup.critic_bound"]
        DeferredQuestion.objects.filter(dedupe_marker__startswith="critic-rounds:").update(
            answered_at=timezone.now(), answer_text="Waive it", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        assert self._scan() == ["factory_followup.merged"]

        assert CriticItemWaiver.objects.get().slug == "test_value"

    def test_the_status_note_carries_the_complete_failed_list(self) -> None:
        merge_verdict(self.ticket, HEAD, **_FAILING)

        self._scan()

        body = str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])
        assert "tests/t.py::test_x is REDUNDANT, pinned by tests/t.py::test_y" in body
        assert "x.py:3 smuggled Any" in body


_BACK = ("tests/test_a.py::test_x", "tests/test_a.py::TestG::test_y")


class TestTestsTheTargetRemovedAreFlaggedBeforeAnyCritic(_TicketedFactoryHarness):
    def test_a_resurrected_test_starts_one_fix_round_listing_every_one_and_arms_no_critic(self) -> None:
        self.resurrected = Resurrection(GateState.MISSING, "2 tests are back", _BACK)

        assert self._scan() == ["factory_followup.tests_resurrected"]
        assert self._scan() == ["factory_followup.tests_resurrected"]

        assert not self._critics().exists()
        [task] = self._coding_tasks()
        for test in _BACK:
            assert test in task.execution_reason
        assert self.events == []
        assert "resurrected tests: missing" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_check_that_cannot_run_is_loud_but_does_not_block_the_critic(self) -> None:
        self.resurrected = Resurrection(GateState.UNCHECKED, "there is no local clone at /x/billingapi")

        [signal] = self._signals()

        assert signal.kind == "factory_followup.critic_armed"
        assert "resurrected tests unchecked: there is no local clone" in signal.summary
        assert "resurrected tests: unchecked" in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def test_a_head_whose_tests_do_not_parse_is_checked_again_each_pass_and_never_remembered(self) -> None:
        self.resurrected = Resurrection(GateState.UNCHECKED, f"tests/test_a.py at {HEAD[:8]} does not parse")

        [first] = self._signals()
        self._scan()

        assert "resurrected tests unchecked: tests/test_a.py at" in first.summary
        assert self.checked == [HEAD, HEAD]
        assert "resurrected_tests_checked" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})

    def test_a_clean_head_is_checked_once(self) -> None:
        self._scan()
        self._scan()

        assert self.checked == [HEAD]

    def test_the_fetch_uses_the_token_the_merge_request_is_read_with(self) -> None:
        self._scan()

        assert self.fetched_with == [self.merge_requests[_FACTORY_MR].token]

    def test_a_merge_request_with_no_ticket_is_never_checked(self) -> None:
        PullRequest.objects.all().delete()

        self._scan()

        assert self.checked == []


class TestTheNoteReadsTheFactoryPipelineAsTheLoopTickDoes(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.merge_gates.own_mr_head.CodeHostQuery", CodeHostQuery))
        self.gitlab = self.enterContext(worker_tick("success"))
        self._factory_mr()

    def test_a_green_pipeline_is_a_met_ci_row_not_an_unreadable_one(self) -> None:
        assert self._scan() == ["factory_followup.merged"]

        body = str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])
        assert "CI green: met" in body
        assert "pipeline status is unreadable" not in body


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _factory_url(number: int) -> str:
    return f"{_FACTORY_MR.rsplit('/', 1)[0]}/{number}"


class TestTheScanMergesWhatIsReadyBeforeItArmsAnyReview(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.clock = _Clock()
        self.arm_seconds = 0.0
        self.enterContext(patch("teatree.merge_gates.scan_budget.time", SimpleNamespace(monotonic=self.clock)))
        self.armed.side_effect = self._arm

    def _arm(self, **_: object) -> bool:
        self.events.append("arm")
        self.clock.now += self.arm_seconds
        return True

    def _without_a_review(self, number: int, **fields: object) -> str:
        url = _factory_url(number)
        self.merge_requests[url] = FakeMergeRequest(url, **fields)
        self.listed["factory-bot"].append(url)
        self.verdicts[number] = None
        return url

    def test_a_ready_merge_request_is_merged_before_the_one_listed_ahead_of_it_is_armed(self) -> None:
        self._without_a_review(351)
        self._factory_mr()

        assert self._scan() == ["factory_followup.merged", "factory_followup.review_armed"]
        assert self.events.index("merge") < self.events.index("arm")

    def test_every_merge_request_without_a_review_is_still_armed_after_the_merges(self) -> None:
        urls = [self._without_a_review(number) for number in (351, 352)]
        self._factory_mr()

        assert self._scan() == [
            "factory_followup.merged",
            "factory_followup.review_armed",
            "factory_followup.review_armed",
        ]
        assert [call.kwargs["pr_url"] for call in self.armed.call_args_list] == urls
        assert {call.kwargs["head_sha"] for call in self.armed.call_args_list} == {HEAD}

    def test_arming_stops_once_an_arm_has_used_the_scan_budget_and_each_merge_request_left_is_named(self) -> None:
        self.arm_seconds = 45.0
        waiting = [self._without_a_review(number) for number in (351, 352, 353)]
        self._factory_mr()

        with scanner_deadline(self.clock.now + 60.0):
            signals = self._signals()

        assert [signal.kind for signal in signals] == [
            "factory_followup.merged",
            "factory_followup.review_armed",
            "factory_followup.scan_budget_spent",
            "factory_followup.scan_budget_spent",
        ]
        assert [signal.payload["mr_url"] for signal in signals[2:]] == waiting[1:]
        assert {signal.payload.get("head_sha") for signal in signals[2:]} == {HEAD}
        assert self.armed.call_count == 1

    def test_judging_stops_when_the_budget_left_cannot_cover_the_slowest_judgement_so_the_arms_still_run(self) -> None:
        waiting = [self._without_a_review(number) for number in (351, 352, 353)]
        read = self.merge_requests.__getitem__

        def slow_read(url: str) -> FakeMergeRequest:
            self.clock.now += 25.0
            return read(url)

        with (
            patch("teatree.merge_gates.own_mr_merge.GitLabMergeRequest.for_url", slow_read),
            scanner_deadline(self.clock.now + 60.0),
        ):
            signals = self._signals()

        assert [signal.kind for signal in signals] == [
            "factory_followup.scan_budget_spent",
            "factory_followup.review_armed",
            "factory_followup.review_armed",
        ]
        assert signals[0].payload["mr_url"] == waiting[2]
        assert signals[0].payload.get("head_sha") == HEAD
        assert [call.kwargs["pr_url"] for call in self.armed.call_args_list] == waiting[:2]

    def test_an_arm_that_fails_loses_neither_the_merge_nor_the_other_arms(self) -> None:
        self._without_a_review(351)
        self._without_a_review(352)
        self._factory_mr()
        self.armed.side_effect = [RuntimeError("admission failed"), True]

        with self.assertLogs("teatree.merge_gates.own_mr_merge", level="ERROR"):
            merged, wait, armed = self._signals()
            assert merged.kind == "factory_followup.merged"
            assert armed.kind == "factory_followup.review_armed"
            assert wait.kind == "factory_followup.waiting"
            assert "RuntimeError" in wait.summary
            assert wait.payload["head_sha"] == HEAD

        assert self.armed.call_count == 2

    def test_a_merge_request_held_with_no_ticket_carries_its_gate_and_exact_head(self) -> None:
        thread = {"threads": [colleague_note(resolved=False)]}
        urls = {
            number: self._without_a_review(number, **fields) for number, fields in ((351, thread), (352, {}), (353, {}))
        }
        self.checks = "failed"

        signals = self._signals()
        waits = {signal.payload["mr_url"]: signal for signal in signals}
        assert set(waits) == set(urls.values())
        for number, url in urls.items():
            assert waits[url].kind == "factory_followup.waiting"
            assert waits[url].payload["head_sha"] == HEAD
            assert ("a review thread is unresolved" if number == 351 else "the pipeline failed") in waits[url].summary
        self.armed.assert_not_called()


class TestAFixRoundAndACriticArePlacedAfterTheMergesOfTheScan(_TicketedFactoryHarness):
    def _ready_merge_request_listed_behind(self) -> None:
        url = _factory_url(351)
        self.merge_requests[url] = FakeMergeRequest(url)
        self.listed["factory-bot"].append(url)
        self.verdicts[351] = cold_review(351)

    def test_a_fix_round_is_scheduled_after_the_ready_merge_request_listed_behind_it_is_merged(self) -> None:
        merge_verdict(self.ticket, HEAD, **_FAILING)
        self._ready_merge_request_listed_behind()

        def recording(*args: object, **kwargs: object) -> object:
            self.events.append("fix_round")
            return schedule_merge_rework(*args, **kwargs)

        with patch("teatree.merge_gates.own_mr_merge.schedule_merge_rework", recording):
            assert self._scan() == ["factory_followup.merged", "factory_followup.critic_failed"]

        assert self.events.index("merge") < self.events.index("fix_round")

    def test_a_critic_is_armed_after_the_ready_merge_request_listed_behind_it_is_merged(self) -> None:
        self._ready_merge_request_listed_behind()
        enqueue = CriticDispatch.enqueue

        def recording(**kwargs: object) -> object:
            self.events.append("critic_arm")
            return enqueue(**kwargs)

        with patch.object(CriticDispatch, "enqueue", side_effect=recording):
            assert self._scan() == ["factory_followup.merged", "factory_followup.critic_armed"]

        assert self.events.index("merge") < self.events.index("critic_arm")


_PRE_OPEN_LANE = "cold-reviewer-350-pre-open"
_COLD_LANE = "cold-reviewer-350"


class _OnePreOpenReviewPerHead(_TicketedFactoryHarness):
    def setUp(self) -> None:
        super().setUp()
        ReviewVerdict.objects.all().delete()
        self.verdict = None
        self.opened_at = timezone.now()
        PullRequest.objects.filter(ticket=self.ticket).update(create_verified_at=self.opened_at)
        self.enterContext(patch("teatree.agents.review_envelope_recorder.changed_file_set_for_findings"))
        self.clean_critic = merge_verdict(self.ticket, HEAD, **_PASSING)

    def _returned(
        self,
        *,
        verdict: str = "merge_safe",
        head: str = HEAD,
        grades: list[dict[str, object]] | None = None,
        findings: list[dict[str, object]] | None = None,
        identity: str = "pre-open-self-reviewer",
    ) -> dict[str, object]:
        blocker = {"severity": "high", "kind": "blocking", "summary": "wrong result"}
        envelope: dict[str, object] = {
            "verdict": verdict,
            "reviewed_sha": head,
            "reviewer_identity": identity,
            "findings": findings if findings is not None else [blocker] if verdict == "hold" else [],
        }
        if grades is not None:
            envelope["rubric_grades"] = grades
        return {
            "review_verdict": envelope,
            "anti_vacuity": {
                "ac_coverage": "Each acceptance criterion maps to a test in the branch.",
                "proven_tests": ["tests/test_keystone.py::test_adoption"],
                "no_new_tests": False,
            },
        }

    def _self_review(self, *, ran_after_open: bool = False, **returned: Any):
        session = Session.objects.create(ticket=self.ticket, agent_id="review")
        task = Task.objects.create(ticket=self.ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(
            task=task,
            ended_at=self.opened_at + timedelta(minutes=5 if ran_after_open else -5),
            exit_code=0,
            result=self._returned(**returned),
        )
        return task

    def _verdicts(self) -> list[tuple[str, str]]:
        return [(row.reviewer_identity, row.verdict) for row in ReviewVerdict.objects.order_by("pk")]


class TestAMergeSafePreOpenSelfReviewIsTheReviewOfTheHeadItOpened(_OnePreOpenReviewPerHead):
    def test_the_scan_adopts_it_records_one_verdict_and_arms_no_cold_review(self) -> None:
        self._self_review()

        with self.captureOnCommitCallbacks(execute=False):
            assert self._scan() == ["factory_followup.review_adopted"]

        assert self._verdicts() == [(_PRE_OPEN_LANE, "merge_safe")]
        self.armed.assert_not_called()

    def test_scanning_again_records_no_second_verdict(self) -> None:
        self._self_review()

        self._scan()
        self.verdict = ReviewVerdict.objects.get(reviewer_identity=_PRE_OPEN_LANE)
        self._scan()

        assert self._verdicts() == [(_PRE_OPEN_LANE, "merge_safe")]
        self.armed.assert_not_called()

    def test_a_hold_is_never_adopted_and_the_cold_review_is_armed_as_before(self) -> None:
        self._self_review(verdict="hold")

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._verdicts() == []

    def test_a_self_review_of_an_earlier_head_is_not_adopted(self) -> None:
        self._self_review(head="1" * 40)

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._verdicts() == []

    def test_a_review_in_flight_is_left_to_finish(self) -> None:
        self._self_review()
        MRReviewLock.acquire(slug=_FACTORY_SLUG, pr_id=350, holder="loop-scanner", mr_url=_FACTORY_MR)

        self._scan()

        assert self._verdicts() == []

    def test_a_self_review_that_leaves_a_rubric_row_ungraded_is_not_adopted_and_records_nothing(self) -> None:
        Rubric.add_criteria(self.ticket, ["Adoption records one verdict at the head under the pre-open lane."])
        self._self_review(grades=[])

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._verdicts() == []

    def test_a_self_review_that_defers_a_rubric_row_is_not_adopted_and_leaves_the_row_pending(self) -> None:
        rubric = Rubric.add_criteria(self.ticket, ["The merge request description names the ticket."])
        row = rubric.criteria.get()
        self._self_review(grades=[{"ordinal": row.ordinal, "text_hash": row.text_hash, "status": "deferred"}])

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._verdicts() == []
        row.refresh_from_db()
        assert row.status == RubricCriterion.Status.PENDING

    def test_a_fully_graded_self_review_hands_its_grades_to_the_rubric(self) -> None:
        rubric = Rubric.add_criteria(self.ticket, ["Adoption records one verdict at the head under the pre-open lane."])
        row = rubric.criteria.get()
        grade = {"ordinal": row.ordinal, "text_hash": row.text_hash, "status": "pass", "rationale": "tests/t.py::t"}
        self._self_review(grades=[grade])

        assert self._scan() == ["factory_followup.review_adopted"]

        assert rubric.is_fully_passed_at(HEAD)

    def test_a_reviewer_ticket_never_adopts(self) -> None:
        self._self_review()
        Ticket.objects.filter(pk=self.ticket.pk).update(role=Ticket.Role.REVIEWER)

        self._scan()

        assert self._verdicts() == []

    def test_a_hold_whose_only_finding_says_the_mr_does_not_exist_yet_is_adopted_as_the_merge_safe_review_it_read_as(
        self,
    ) -> None:
        unopened = {"severity": "high", "kind": "blocking", "summary": "No merge request exists yet."}
        self._self_review(verdict="hold", findings=[unopened])

        assert self._scan() == ["factory_followup.review_adopted"]

        assert self._verdicts() == [(_PRE_OPEN_LANE, "merge_safe")]

    def test_a_merge_safe_review_whose_only_finding_is_a_nit_is_adopted_as_merge_safe_and_holds_nothing(self) -> None:
        self.ticket.merge_extra(set_keys={"nit_follow_up": True})
        nit = {"severity": "nit", "kind": "nit", "summary": "name the argument", "file": "a.py", "line": 3}
        self._self_review(findings=[nit])

        with patch(
            "teatree.agents.review_envelope_nits.publish_review_nits_with_recovery", return_value=None
        ) as nit_lane:
            assert self._scan() == ["factory_followup.review_adopted"]

        assert self._verdicts() == [(_PRE_OPEN_LANE, "merge_safe")]
        [(_ticket, head, [published]), _named] = nit_lane.call_args
        assert (head, published.summary) == (HEAD, "name the argument")

    def test_a_standing_hold_at_the_head_never_reaches_the_recorder(self) -> None:
        blocker = Finding(severity="high", summary="wrong result", kind="blocking", file="a.py", line=3)
        ReviewVerdict.record(
            pr_id=350,
            slug=_FACTORY_SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity=_COLD_LANE,
            findings=[blocker],
        )
        self._self_review()

        with patch("teatree.agents.self_review_adoption.record_returned_review_envelope") as record:
            self._scan()

        record.assert_not_called()
        assert self._verdicts() == [(_COLD_LANE, "hold")]


class TestARunRecordedAfterTheMrOpenedIsNotAdoptedAsThePreOpenReview(_OnePreOpenReviewPerHead):
    def setUp(self) -> None:
        super().setUp()
        self.changed_paths = ["src/teatree/core/merge/authorization.py"]
        self.enterContext(
            patch(
                "teatree.core.review.verdict_head_binding.live_head_at",
                return_value=LiveHeadRead(sha=HEAD, unreadable=False),
            )
        )

    def test_a_run_recorded_as_the_cold_lane_does_not_count_again_as_the_pre_open_lane(self) -> None:
        task = self._self_review(ran_after_open=True, identity=_COLD_LANE)
        assert record_returned_review_envelope(task, task.attempts.get().result, phase="reviewing") == ""
        self.verdict = ReviewVerdict.objects.get(reviewer_identity=_COLD_LANE)

        assert self._scan() == ["factory_followup.merged"]

        assert self._verdicts() == [(_COLD_LANE, "merge_safe")]

    def test_a_dispatched_review_that_finished_before_the_pull_request_row_existed_is_counted_once(self) -> None:
        PullRequest.objects.filter(ticket=self.ticket).delete()
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url=_FACTORY_MR, state=Ticket.State.TESTED)
        claim = AutoReviewDispatch.enqueue(
            slug=_FACTORY_SLUG, pr_id=350, head_sha=HEAD, pr_url=_FACTORY_MR, overlay="t3-teatree"
        )
        task = claim.task
        assert task.ticket_id == self.ticket.pk
        task.claim(claimed_by="worker")
        context = {"work_item": _FACTORY_MR, "documents": ["https://example.test/spec"], "analysis": "read it"}
        record_result_envelope(
            task, {**self._returned(identity=_COLD_LANE), "review_context": context}, phase="reviewing"
        )
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=self.ticket, url=_FACTORY_MR, repo=_FACTORY_SLUG, iid="350", create_verified_at=timezone.now()
        )
        self.verdict = ReviewVerdict.objects.get(reviewer_identity=_COLD_LANE)

        assert self._scan() == ["factory_followup.merged"]

        assert self._verdicts() == [(_COLD_LANE, "merge_safe")]

    def test_a_review_with_no_recorded_open_time_is_not_adopted(self) -> None:
        self._self_review()
        PullRequest.objects.filter(ticket=self.ticket).update(create_verified_at=None)

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._verdicts() == []


class TestAGuardRailDiffMergesOnOneReviewVerdict(_OnePreOpenReviewPerHead):
    def setUp(self) -> None:
        super().setUp()
        self.changed_paths = ["src/teatree/core/merge/authorization.py"]

    def _note(self) -> str:
        return str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"])

    def _reviewing_tasks(self) -> int:
        return Task.objects.filter(ticket=self.ticket, phase="reviewing").count()

    def test_the_adopted_pre_open_review_alone_merges_it_and_arms_no_cold_review(self) -> None:
        self._self_review()
        self._scan()
        self.verdict = ReviewVerdict.objects.get(reviewer_identity=_PRE_OPEN_LANE)

        assert self._scan() == ["factory_followup.merged"]
        self.armed.assert_not_called()

    def test_one_cold_review_merges_it_with_a_met_review_row(self) -> None:
        self.verdict = cold_review(350)

        assert self._scan() == ["factory_followup.merged"]
        assert f"merge_safe by {self.verdict.reviewer_identity}" in self._note()

    def test_unreadable_changed_files_do_not_hold_the_merge(self) -> None:
        self.changed_paths = []
        self.verdict = cold_review(350)

        assert self._scan() == ["factory_followup.merged"]

    def test_a_cold_review_that_holds_the_head_first_merges_and_queues_no_other_review(self) -> None:
        AutoReviewDispatch.enqueue(
            slug=_FACTORY_SLUG, pr_id=350, head_sha=HEAD, pr_url=_FACTORY_MR, overlay="t3-teatree"
        )
        self.verdict = ReviewVerdict.record(
            pr_id=350,
            slug=_FACTORY_SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity=_COLD_LANE,
        )
        queued = self._reviewing_tasks()

        assert self._scan() == ["factory_followup.merged"]
        assert self._reviewing_tasks() == queued


_OWNER_APPROVAL = approval("the-owner", AFTER_PUSH)


class TestAFactoryProductMergeRequestApprovedByTheOwnerAndAColleague(_ScannerHarness):
    def test_beside_the_owners_approval_the_clear_names_the_colleague(self) -> None:
        self._bot_product_mr(approvers=[_OWNER_APPROVAL, _COLLEAGUE_APPROVAL])

        assert self._scan() == ["factory_followup.merged"]

        [clear] = self.keystone.clears
        assert dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] == "a-colleague"


class TestAnOwnerApprovedFactoryHeadIsHeldNeverSentBackForAFixRound(_TicketedFactoryHarness):
    def test_a_failing_critic_holds_the_head_with_no_coding_task(self) -> None:
        self._factory_mr(approvers=[_OWNER_APPROVAL])
        merge_verdict(self.ticket, HEAD, **_FAILING)

        [signal] = self._signals()

        assert signal.kind == "factory_followup.critic_failed"
        assert "the owner approved this head" in signal.payload["status"]
        assert not self._coding_tasks().exists()
        assert self.events == []


class TestAnApprovedFactoryHeadThatCannotLandIsReworked(_TicketedFactoryHarness):
    def test_a_head_the_merge_train_dropped_gets_one_fix_round_naming_the_train_pipeline(self) -> None:
        train_pipeline = "https://gitlab.com/example-group/tooling/example-factory/-/pipelines/77"
        listed = [
            {"ref": "refs/merge-requests/350/train", "status": "success", "created_at": BEFORE_PUSH},
            {
                "ref": "refs/merge-requests/350/train",
                "status": "failed",
                "created_at": AFTER_PUSH,
                "web_url": train_pipeline,
            },
        ]
        self._factory_mr(approvers=[_OWNER_APPROVAL], merge_trains=True, listed_pipelines=listed)

        assert self._scan() == ["factory_followup.train_dropped"]
        assert self._scan() == ["factory_followup.train_dropped"]

        [task] = self._coding_tasks()
        assert train_pipeline in task.execution_reason
        assert "merge the target branch" in task.execution_reason
        assert self.keystone.clears == []

    def test_a_train_pipeline_of_an_earlier_head_does_not_rework_this_one(self) -> None:
        listed = [{"ref": "refs/merge-requests/350/train", "status": "failed", "created_at": BEFORE_PUSH}]
        self._factory_mr(merge_trains=True, listed_pipelines=listed)
        self.relay.joins_train = True

        assert "factory_followup.train_dropped" not in self._scan()
        assert not self._coding_tasks().exists()

    def test_a_ticketed_factory_merge_request_joins_its_train(self) -> None:
        merge_verdict(self.ticket, HEAD, **_PASSING)
        self._factory_mr(merge_trains=True)
        self.relay.joins_train = True

        signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.train_joined"]
        assert "joined the merge train" in signals[0].summary

    def _joined_the_train(self, car: str) -> None:
        """The factory's own train join at HEAD scanned "feat: a change" and recorded the car it read afterwards."""
        digest = hashlib.sha256(b"feat: a change").hexdigest()
        joined = {"head": HEAD, "digest": digest, "car": car}
        self.ticket.merge_extra(set_keys={"merge_train_scanned_text": {f"{_FACTORY_SLUG}#350": joined}})

    def _riding(self, car_id: int, title: str) -> FakeMergeRequest:
        self._factory_mr(merge_trains=True, train_status="idle", train_car_id=car_id, title=title)
        return self.merge_requests[_FACTORY_MR]

    def test_the_factorys_car_riding_with_the_text_its_scan_passed_is_left_to_the_train(self) -> None:
        self._joined_the_train("501")
        riding = self._riding(501, "feat: a change")

        assert self._scan() == ["factory_followup.on_train"]
        assert "leave_train" not in riding.writes
        assert self.keystone.clears == []

    def test_a_factory_car_with_changed_text_leaves_when_approval_is_unreadable(self) -> None:
        self._joined_the_train("501")
        riding = self._riding(501, "feat: a change, edited")

        with patch.object(FakeMergeRequest, "approvals", return_value={}):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.train_left"
        assert signal.payload["head_sha"] == HEAD
        assert signal.payload["approved_green"] is None
        assert riding.writes.count("leave_train") == 1

    def test_the_factorys_car_whose_text_changed_after_its_join_leaves_the_train(self) -> None:
        self._joined_the_train("501")
        riding = self._riding(501, "feat: a change, edited")

        assert self._scan() == ["factory_followup.train_left"]
        assert riding.writes.count("leave_train") == 1

    def test_a_car_with_changed_text_the_factory_did_not_create_stays_and_the_owner_is_told_once(self) -> None:
        self._joined_the_train("501")
        riding = self._riding(502, "feat: a change, edited")

        with patch("teatree.core.merge.car_leave.notify_user") as told:
            assert self._scan() == ["factory_followup.on_train"]

        assert "leave_train" not in riding.writes
        [notice] = told.call_args_list
        assert _FACTORY_MR in notice.args[0]
        assert notice.kwargs["idempotency_key"].endswith(f"{_FACTORY_MR}@{HEAD}")

    def test_a_factory_join_whose_car_is_unknown_stops_its_merge_path_and_touches_no_car(self) -> None:
        cases = {
            "riding with the scanned text": ({"train_status": "idle", "title": "feat: a change"}, 0),
            "riding with a changed text": ({"train_status": "idle", "title": "feat: a change, edited"}, 1),
            "joining once its pipeline passes": ({"joining_train": True, "title": "feat: a change, edited"}, 0),
        }
        for case, (fields, notices) in cases.items():
            with self.subTest(case=case), patch("teatree.core.merge.car_leave.notify_user") as told:
                self._joined_the_train("")
                self._factory_mr(merge_trains=True, train_car_id=503, **fields)

                assert self._scan() == ["factory_followup.train_car_unknown"]

                assert "leave_train" not in self.merge_requests[_FACTORY_MR].writes
                assert self.keystone.clears == []
                assert told.call_count == notices
                [row] = KnownIssue.objects.open().filter(kind=ReportKind.OWN_TRAIN_CAR_UNKNOWN)
                assert _FACTORY_MR in row.summary
                assert ("scheduled it for" in row.summary) is fields.get("joining_train", False)

    def test_a_car_no_factory_join_recorded_is_left_to_the_train_untold(self) -> None:
        riding = self._riding(504, "feat: a change, edited")

        with patch("teatree.core.merge.car_leave.notify_user") as told:
            assert self._scan() == ["factory_followup.on_train"]

        assert "leave_train" not in riding.writes
        told.assert_not_called()

    def test_an_approved_head_that_conflicts_with_its_target_gets_a_fix_round(self) -> None:
        self._factory_mr(approvers=[_OWNER_APPROVAL], has_conflicts=True)

        assert self._scan() == ["factory_followup.branch_conflicts"]
        assert self._coding_tasks().count() == 1


class TestAFactoryMergeRequestIsApprovedUnderTheAdminAccountWithNoMergeCard(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(admin_merge_approval, "admin_approval_at_head", _DECIDED_BY_AN_ADMIN))

    def test_a_ready_merge_request_is_approved_and_merged_and_no_card_asks_an_admin(self) -> None:
        self._factory_mr(title="Wire the widget rollout")

        assert self._scan() == ["factory_followup.merged"]
        assert self.relay.asked(Verb.APPROVE) != []
        assert merge_cards() == []


class TestAColleagueApprovedProductMergeRequestMergesWithNoAdminDecision(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(admin_merge_approval, "admin_approval_at_head", _DECIDED_BY_AN_ADMIN))

    def _arrange(self, kind: str, **fields: object) -> None:
        arrange = self._bot_product_mr if kind == "bot" else self._owner_mr
        arrange(title="Show the price table", **fields)

    def test_a_colleague_approval_at_the_head_merges_the_bot_and_the_owner_product_merge_request(self) -> None:
        for kind in ("bot", "owner"):
            with self.subTest(kind=kind):
                self.listed = {"the-owner": [], "factory-bot": []}
                self._arrange(kind)

                assert self._scan() == ["factory_followup.merged"]

        assert merge_cards() == []

    def test_without_a_colleague_approval_at_the_head_nothing_merges_and_no_merge_card_is_raised(self) -> None:
        for kind in ("bot", "owner"):
            with self.subTest(kind=kind):
                self.listed = {"the-owner": [], "factory-bot": []}
                self._arrange(kind, approvers=[approval("a-colleague", BEFORE_PUSH)])

                assert "factory_followup.merged" not in self._scan()

        assert self.keystone.clears == []
        assert merge_cards() == []


_RENOVATE_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/61"
_RENOVATE_IN_THE_TRAIN = "https://gitlab.com/example-group/example-product/-/merge_requests/9001"
_RENOVATES: dict[str, object] = {"author": "group_1_bot_abc", "bot": True, "source_branch": "renovate/base-images"}
_RENOVATE_FIX_TICKET = f"{_RENOVATE_MR}#renovate-fix"
_OLDER_HEAD = "a" * 40
_FIXED_HEAD = "b" * 40
_LOCKFILE_FINDING = {
    "severity": "high",
    "summary": "the lockfile pins a vulnerable range",
    "file": "package-lock.json",
    "line": 4,
}

_ADMIN_APPROVAL = approval("the-admin", AFTER_PUSH)


class _RenovateHarness(_ScannerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(admin_merge_approval, "admin_approval_at_head", _DECIDED_BY_AN_ADMIN))
        self._configure_renovate(["group_1_bot_abc"])
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0OWNER", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="the-admin", role="admin", slack_id="U0ADMIN")
        Operator.objects.create(gitlab_handle="a-colleague", role="admin", slack_id="U0COLLEAGUE")

    @staticmethod
    def _configure_renovate(logins: list[str]) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", logins)

    def _open(self, url: str = _RENOVATE_MR, **fields: object) -> None:
        opened = FakeMergeRequest(url, **{**_RENOVATES, "approvers": [], **fields})
        self.merge_requests[url] = opened
        self.open_in.setdefault(opened.slug, []).append({**opened.detail(), "web_url": url, "labels": []})

    @staticmethod
    def _verdict(
        verdict: str = ReviewVerdict.Verdict.MERGE_SAFE, *, head: str = HEAD, findings: tuple[object, ...] = ()
    ) -> ReviewVerdict:
        return ReviewVerdict.objects.create(
            pr_id=61,
            slug=_BOT_PRODUCT_SLUG,
            reviewed_sha=head,
            verdict=verdict,
            reviewer_identity=REVIEW.reviewer,
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            findings=list(findings),
        )

    def _push(self, head: str, url: str = _RENOVATE_MR) -> None:
        opened = self.merge_requests[url]
        opened.head = head
        self.open_in = {opened.slug: [{**opened.detail(), "web_url": url, "labels": []}]}

    def _cleared_by(self) -> list[str]:
        return [
            dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] for clear in self.keystone.clears
        ]

    def _run_ticket_gates_against_the_forge(self) -> None:
        self.keystone.runs_the_ticket_gates = True
        self.enterContext(patch("teatree.merge_gates.keystone_merge.call_command", django_call_command))
        host = MagicMock()
        host.fetch_live_head_sha.side_effect = lambda **_: self.merge_requests[_RENOVATE_MR].head
        host.get_pr_diff.side_effect = lambda **_: self.merge_requests[_RENOVATE_MR].changes()
        self.enterContext(patch("teatree.core.forge_host_factory.code_host_for_url", return_value=host))

    def _fix_ticket(self) -> Ticket:
        return Ticket.objects.get(issue_url=_RENOVATE_FIX_TICKET)


class TestARenovateMergeRequestMergesOnlyAfterACleanFactoryReview(_RenovateHarness):
    def test_a_fresh_spec_change_is_adopted_and_reviewed_before_it_can_be_approved(self) -> None:
        self._open(diffs=[{"new_path": "e2e/product.spec.ts"}])

        assert self._scan() == ["factory_followup.review_armed"]
        assert resolve_gated_ticket(slug=_BOT_PRODUCT_SLUG, pr_id=61) == self._fix_ticket()
        assert self.relay.requests == []

        self._verdict()
        [held] = self._signals()
        assert held.kind == "factory_followup.waiting"
        assert self.relay.requests == []
        assert self.keystone.clears == []

    def test_an_approval_alone_never_merges_it_and_a_review_of_the_head_is_armed(self) -> None:
        approvers = {
            "an admin": _ADMIN_APPROVAL,
            "the admin holding the merge account": approval("the-owner", AFTER_PUSH),
            "a listed colleague": _COLLEAGUE_APPROVAL,
        }
        for who, given in approvers.items():
            with self.subTest(who=who):
                self.open_in, self.armed = {}, MagicMock(return_value=True)
                self._open(approvers=[given])

                assert self._scan() == ["factory_followup.review_armed"]

                self.armed.assert_called_once_with(
                    slug=_BOT_PRODUCT_SLUG, pr_id=61, head_sha=HEAD, pr_url=_RENOVATE_MR, overlay="t3-teatree"
                )
                assert self.keystone.clears == []
                assert self.relay.requests == []

    def test_a_clean_review_of_the_head_is_approved_by_the_factory_then_merged_naming_the_cold_reviewer(self) -> None:
        self._open()
        self._verdict()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merged", signal.summary
        assert self.events == ["approve", "clear", "merge"]
        approved, merged = self.relay.requests
        assert (approved.verb, approved.account, approved.head) == (Verb.APPROVE, OPERATOR, HEAD)
        assert merged.verb is Verb.MERGE
        assert self._cleared_by() == [REVIEW.reviewer]
        assert json.loads(merged.receipt.payload)["colleague"]["renovate"] is True
        assert json.loads(approved.receipt.payload)["colleague"]["consent"] == RENOVATE_STANDING_DESIGN
        assert merge_cards() == []

    def test_the_clear_of_a_clean_head_passes_the_merge_gates_that_read_a_ticket(self) -> None:
        self._run_ticket_gates_against_the_forge()
        self._open(diffs=[{"new_path": "api/serializers.py"}])
        self._verdict()

        [held] = self._signals()
        assert held.kind == "factory_followup.waiting", held.summary
        owner = resolve_gated_ticket(slug=_BOT_PRODUCT_SLUG, pr_id=61)
        assert owner is not None
        assert owner.tasks.filter(phase="planning").exists()
        record_plan(owner)
        owner.tasks.update(status=Task.Status.COMPLETED)
        [held] = self._signals()
        assert held.kind == "factory_followup.waiting", held.summary
        assert owner.e2e_task_at(HEAD) is not None
        assert self.relay.requests == []
        E2eMandatoryRun.record(
            ticket=owner, head_sha=HEAD, spec="e2e/product.spec.ts", result="green", posted_url=f"{_RENOVATE_MR}#note_1"
        )
        owner.tasks.update(status=Task.Status.COMPLETED)
        waive_rubric(owner)
        owner.record_anti_vacuity_attestation(
            HEAD, "Acceptance criteria covered.", ["tests/t.py::t"], no_new_tests=False
        )
        merge_verdict(owner, HEAD, **_PASSING)

        [signal] = self._signals()
        assert signal.kind == "factory_followup.merged", signal.summary
        assert_merge_quality_verdict(slug=_BOT_PRODUCT_SLUG, pr_id=61, head_sha=HEAD)
        assert self.keystone.merged

    def test_the_approval_is_not_booked_as_a_use_of_the_standing_colleague_approval_grant(self) -> None:
        grant = OwnerGrant.objects.record(
            quote="Yes approve as me",
            source="slack:D0OWNER/1794200000.000100",
            recorded_by="coordinator",
            scope=GrantScope(gates=(COLLEAGUE_APPROVE_GATE,)),
            witness=GrantWitness(quote_found=True),
        )
        self._open()
        self._verdict()

        assert self._scan() == ["factory_followup.merged"]

        assert not OwnerGrantUse.objects.filter(grant=grant).exists()

    def test_once_the_owners_approval_is_at_the_head_it_is_not_posted_again(self) -> None:
        self._open(approvers=[approval("the-owner", AFTER_PUSH)])
        self._verdict()

        assert self._scan() == ["factory_followup.merged"]

        assert self.events == ["clear", "merge"]
        assert self._cleared_by() == [REVIEW.reviewer]

    def test_gitlabs_own_approval_rules_still_hold_a_reviewed_and_approved_merge_request(self) -> None:
        self._open(approvers=[approval("the-owner", AFTER_PUSH)], approvals_left=1)
        self._verdict()

        [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert "the approval rules still require 1 approval(s)" in signal.summary
        assert "colleague" not in signal.summary
        assert self.keystone.clears == []
        assert self.relay.requests == []

    def test_a_review_of_an_older_head_does_not_count_and_the_new_head_is_reviewed_before_any_merge(self) -> None:
        older = {
            "a clean review": {},
            "a hold": {"verdict": ReviewVerdict.Verdict.HOLD, "findings": (_LOCKFILE_FINDING,)},
        }
        for case, fields in older.items():
            with self.subTest(case=case):
                self.open_in, self.armed = {}, MagicMock(return_value=True)
                ReviewVerdict.objects.all().delete()
                self._open(approvers=[_ADMIN_APPROVAL])
                self._verdict(head=_OLDER_HEAD, **fields)

                assert self._scan() == ["factory_followup.review_armed"]

                self.armed.assert_called_once()
                assert self.keystone.clears == []
                assert self.relay.requests == []

    def test_a_hold_at_the_head_starts_one_fix_round_listing_what_it_found_and_merges_nothing(self) -> None:
        holds = {
            "a blocking finding": ((_LOCKFILE_FINDING,), "the lockfile pins a vulnerable range"),
            "no finding it could name": ((), "with no finding it could name"),
        }
        for case, (findings, listed) in holds.items():
            with self.subTest(case=case):
                ReviewVerdict.objects.all().delete()
                Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).delete()
                self.open_in = {}
                self._open(approvers=[_ADMIN_APPROVAL])
                self._verdict(ReviewVerdict.Verdict.HOLD, findings=findings)

                [signal] = self._signals()

                assert signal.kind == "factory_followup.renovate_fix"
                assert listed in signal.summary
                assert self._scan() == ["factory_followup.renovate_fix"]
                [task] = self._fix_ticket().tasks.all()
                assert listed in task.execution_reason
                assert resolve_gated_ticket(slug=_BOT_PRODUCT_SLUG, pr_id=61) == self._fix_ticket()
                self.armed.assert_not_called()
                assert self.keystone.clears == []
                assert self.relay.requests == []

    def test_the_head_a_fix_round_pushes_is_reviewed_again_and_merges_only_through_the_fix_tickets_gates(self) -> None:
        self._run_ticket_gates_against_the_forge()
        self._open(approvers=[_ADMIN_APPROVAL])
        self._verdict(head=_OLDER_HEAD)
        self._verdict(ReviewVerdict.Verdict.HOLD, findings=(_LOCKFILE_FINDING,))

        assert self._scan() == ["factory_followup.renovate_fix"]

        fix_ticket = self._fix_ticket()
        fix_ticket.tasks.all().update(status=Task.Status.COMPLETED)
        record_plan(fix_ticket)
        rubric = Rubric.add_criteria(fix_ticket, ["The lockfile no longer pins a vulnerable range."])
        rounds = fix_ticket.tasks.count()
        self._push(_FIXED_HEAD)

        assert self._scan() == ["factory_followup.review_armed"]

        self.armed.assert_called_once_with(
            slug=_BOT_PRODUCT_SLUG, pr_id=61, head_sha=_FIXED_HEAD, pr_url=_RENOVATE_MR, overlay="t3-teatree"
        )
        assert fix_ticket.tasks.count() == rounds
        assert self.keystone.clears == []
        assert self.relay.requests == []

        self._verdict(head=_FIXED_HEAD)
        fix_ticket.record_anti_vacuity_attestation(
            _FIXED_HEAD, "Each acceptance criterion maps to a test.", ["tests/t.py::t"], no_new_tests=False
        )
        [row] = rubric.criteria.all()
        grade = {"ordinal": row.ordinal, "text_hash": row.text_hash, "status": "pass", "rationale": "tests/t.py::t"}
        rubric.apply_grades([grade], grader_identity=REVIEW.reviewer, reviewed_sha=_FIXED_HEAD)

        [refused] = self._signals()

        assert refused.kind == "factory_followup.merge_refused", refused.summary
        assert "merge-quality" in refused.summary or "critic" in refused.summary, refused.summary

        merge_verdict(fix_ticket, _FIXED_HEAD, test_value="tests/t.py::t", cleanliness="x.py:3")

        [merged] = self._signals()

        assert merged.kind == "factory_followup.merged", merged.summary
        assert self.events.count("approve") == 1
        assert self.events[-1] == "merge"
        assert MergeClear.objects.get(reviewed_sha=_FIXED_HEAD).reviewer_identity == REVIEW.reviewer
        assert resolve_gated_ticket(slug=_BOT_PRODUCT_SLUG, pr_id=61) == fix_ticket
        assert_merge_quality_verdict(slug=_BOT_PRODUCT_SLUG, pr_id=61, head_sha=_FIXED_HEAD)
        assert self.keystone.merged

    def test_a_failed_renovate_hold_carries_the_pipeline_evidence(self) -> None:
        self.checks = "failed"
        self._open()
        with patch(
            "teatree.loop.scanners.own_mr_ci_facts.RedPipelineFacts.merge_hold",
            return_value="failed tests: test_round; default branch trunk: failed",
        ):
            [signal] = self._signals()
        assert signal.kind == "factory_followup.renovate_fix"
        assert "test_round" in signal.summary
        assert "trunk" in signal.payload["status"]

    def test_a_ticketless_renovate_hold_still_names_the_failed_tests(self) -> None:
        self.checks = "failed"
        self._open()
        with (
            patch.dict(os.environ, {AUTO_TICKETS_SETTING: "none"}),
            patch(
                "teatree.loop.scanners.own_mr_ci_facts.RedPipelineFacts.merge_hold",
                return_value="failed tests: test_round; default branch trunk: failed",
            ),
        ):
            [signal] = self._signals()
        assert signal.kind == "factory_followup.waiting"
        assert signal.payload["head_sha"] == HEAD
        assert "no ticket" in str(signal.payload["status"])
        assert "test_round" in str(signal.payload["status"])
        assert "default branch trunk: failed" in str(signal.payload["status"])
        assert not Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).exists()

    def test_red_checks_and_an_open_note_each_start_a_fix_round_and_pending_checks_wait(self) -> None:
        held = {
            "a red pipeline": ({}, "failed", "factory_followup.renovate_fix", "the pipeline failed"),
            "an open note": (
                {"threads": [colleague_note(resolved=False)]},
                "green",
                "factory_followup.renovate_fix",
                "note",
            ),
            "a running pipeline": ({}, "pending", "factory_followup.waiting", "the required checks are not green"),
        }
        for case, (fields, checks, kind, reason) in held.items():
            with self.subTest(case=case):
                self.open_in, self.checks = {}, checks
                ReviewVerdict.objects.all().delete()
                Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).delete()
                self._open(**fields)
                self._verdict()

                [signal] = self._signals()

                assert (signal.kind, reason in signal.summary) == (kind, True), signal.summary
                assert self.keystone.clears == []
                assert self.relay.requests == []

    def _a_failed_merge_request_with_earlier_rounds(self, earlier_rounds: int) -> Ticket:
        self.checks = "failed"
        self._open()
        self._signals()
        ticket = self._fix_ticket()
        ticket.tasks.all().delete()
        record_plan(ticket)
        for earlier in range(earlier_rounds):
            rework = schedule_merge_rework(ticket, url=_RENOVATE_MR, head=f"{earlier:040x}", lines=["a finding"])
            assert rework.task is not None
            Task.objects.filter(pk=rework.task.pk).update(status=Task.Status.COMPLETED)
        return ticket

    def _bound_cards(self) -> QuerySet[DeferredQuestion]:
        return DeferredQuestion.objects.filter(dedupe_marker__startswith="renovate-fix-bound:").order_by("pk")

    def _at_the_bound_with_its_card(self) -> tuple[Ticket, DeferredQuestion]:
        ticket = self._a_failed_merge_request_with_earlier_rounds(round_bound())
        assert [signal.kind for signal in self._signals()] == ["factory_followup.renovate_fix_bound"]
        return ticket, self._bound_cards().get()

    def _admin_answers(self, card: DeferredQuestion, answer: str) -> None:
        card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert apply_answered(question_ids=[card.pk]) == 1

    def test_no_fix_round_starts_beyond_the_bound_and_one_card_asks_an_admin_once(self) -> None:
        ticket, card = self._at_the_bound_with_its_card()

        assert [option.label for option in QuestionCard.from_row(card.evidence, card.options_json).options] == [
            "Keep fixing",
            "Smaller steps",
        ]
        assert not ticket.tasks.exclude(status=Task.Status.COMPLETED).exists()
        [rescanned] = self._signals()
        assert rescanned.kind == "factory_followup.renovate_fix_bound"
        assert self._bound_cards().count() == 1

    def test_an_admins_keep_fixing_starts_the_next_round_and_smaller_steps_narrows_it_to_the_first_finding(
        self,
    ) -> None:
        answers = {"Keep fixing": False, "Smaller steps": True}
        for answer, narrows in answers.items():
            with self.subTest(answer=answer):
                DeferredQuestion.objects.all().delete()
                Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).delete()
                self.open_in = {}
                ticket, card = self._at_the_bound_with_its_card()

                self._admin_answers(card, answer)
                [signal] = self._signals()

                assert signal.kind == "factory_followup.renovate_fix"
                [round_] = ticket.tasks.exclude(status=Task.Status.COMPLETED)
                assert ("only the first finding" in round_.execution_reason) is narrows

    def test_an_answer_that_is_not_an_admins_keep_fixing_starts_no_round_and_asks_no_second_card(self) -> None:
        answers = {
            "an admin who says leave it": ("Leave it", DeferredQuestion.ResolvedVia.SLACK, 1),
            "a person who is not an admin": ("Keep fixing", DeferredQuestion.ResolvedVia.PERSON, 0),
            "a policy default": ("Keep fixing", DeferredQuestion.ResolvedVia.POLICY, 0),
        }
        for who, (answer, via, applied) in answers.items():
            with self.subTest(who=who):
                DeferredQuestion.objects.all().delete()
                Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).delete()
                self.open_in = {}
                ticket, card = self._at_the_bound_with_its_card()

                card.apply_answer(answer, resolved_via=via)

                assert apply_answered(question_ids=[card.pk]) == applied
                assert [signal.kind for signal in self._signals()] == ["factory_followup.renovate_fix_bound"]
                assert not ticket.tasks.exclude(status=Task.Status.COMPLETED).exists()
                assert self._bound_cards().count() == 1

    def test_the_rounds_after_a_keep_fixing_answer_are_counted_afresh_and_a_second_card_follows_the_bound(self) -> None:
        ticket, card = self._at_the_bound_with_its_card()
        self._admin_answers(card, "Keep fixing")
        for later in range(round_bound()):
            rework = schedule_merge_rework(ticket, url=_RENOVATE_MR, head=f"{later + 100:040x}", lines=["a finding"])
            assert rework.task is not None
            Task.objects.filter(pk=rework.task.pk).update(status=Task.Status.COMPLETED)

        [signal] = self._signals()

        assert signal.kind == "factory_followup.renovate_fix_bound"
        assert self._bound_cards().count() == 2
        assert len({row.dedupe_marker for row in self._bound_cards()}) == 2

    def test_the_round_of_the_head_being_fixed_does_not_count_against_the_bound(self) -> None:
        self._a_failed_merge_request_with_earlier_rounds(round_bound() - 1)
        [started] = self._signals()

        [rescanned] = self._signals()

        assert (started.kind, rescanned.kind) == ("factory_followup.renovate_fix", "factory_followup.renovate_fix")
        assert "already queued" in rescanned.summary

    @contextmanager
    def _writer(self, forge: CountingForge) -> Generator[None]:
        with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
            relay = ForgeWriterRelay(socket)
            with (
                patch("teatree.approvals.operator_identity.ForgeWriterRelay", SimpleNamespace(for_venue=lambda: relay)),
                patch("teatree.approvals.operator_identity.factory_policy_applies", factory_policy_applies),
            ):
                yield

    def test_the_real_writer_takes_its_approval_and_its_merge_on_the_signed_review_of_the_head(self) -> None:
        self._open()
        self._verdict()
        forge = CountingForge(
            author="group_1_bot_abc", author_is_bot=True, source_branch="renovate/base-images", approvers=[]
        )

        def shown_by_the_forge() -> dict[str, object]:
            return {"approved_by": [approval(login, AFTER_PUSH) for login, _at in forge.approvers], "approvals_left": 0}

        with patch.object(self.merge_requests[_RENOVATE_MR], "approvals", shown_by_the_forge), self._writer(forge):
            signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.merged"], [s.summary for s in signals]
        assert [action for _method, action in forge.landed] == ["approve", "merge"]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}

    def test_another_registered_admins_approval_merges_a_factory_written_product_merge_request(self) -> None:
        self._bot_product_mr(approvers=[_ADMIN_APPROVAL])

        [signal] = self._signals()

        assert signal.kind == "factory_followup.merged"
        assert self._cleared_by() == ["the-admin"]

    def test_a_factory_written_product_merge_request_is_not_signed_as_renovates(self) -> None:
        self._bot_product_mr()

        assert self._scan() == ["factory_followup.merged"]

        [merge] = self.relay.requests
        assert json.loads(merge.receipt.payload)["colleague"]["renovate"] is False

    def test_a_reviewed_renovate_merge_request_merges_beside_a_factory_one_that_still_waits_for_a_colleague(
        self,
    ) -> None:
        self._open()
        self._verdict()
        self._bot_product_mr(approvers=[approval("the-owner", AFTER_PUSH)])

        signals = {signal.payload["mr_url"]: signal for signal in self._signals()}

        assert signals[_RENOVATE_MR].kind == "factory_followup.merged"
        assert signals[_BOT_PRODUCT_MR].kind == "factory_followup.waiting"
        assert _WAITING_FOR_A_COLLEAGUE in signals[_BOT_PRODUCT_MR].summary
        assert self._cleared_by() == [REVIEW.reviewer]

    def test_nothing_is_listed_while_no_renovate_login_is_configured(self) -> None:
        self._configure_renovate([])
        self._open()

        assert self._scan() == []

        assert self.events == []

    def test_a_merge_request_that_only_looks_like_renovates_is_left_alone(self) -> None:
        lookalikes = {
            "a person on a renovate branch": {"author": "a-colleague", "bot": False},
            "another bot branch": {"source_branch": "fix/the-price-table"},
        }
        for case, fields in lookalikes.items():
            with self.subTest(case=case):
                self.open_in = {}
                self._open(**fields)

                assert self._scan() == []

        assert self.events == []

    def test_only_the_repos_the_scanner_merges_in_are_listed_and_the_merge_train_project_is_not_asked(self) -> None:
        self._open(_RENOVATE_IN_THE_TRAIN, merge_trains=True)

        assert self._scan() == []

        asked = {call.kwargs["repo"] for call in self.host.list_prs.call_args_list}
        assert "example-group/example-client" in asked
        assert "example-group/example-product" not in asked
        assert "example-group/infra" not in asked

    def test_one_unreadable_project_does_not_stop_the_others(self) -> None:
        self._open()
        self._verdict()

        def one_fails(*, repo: str, state: str) -> list[dict[str, object]]:
            if "-settings" in repo:
                raise httpx.ConnectError(repo)
            return self.open_in.get(repo, []) if state == "open" else []

        with patch.object(self, "_open_prs", one_fails):
            assert self._scan() == ["factory_followup.merged"]

    def test_a_spent_scan_budget_lists_no_repo_for_renovate(self) -> None:
        self._open()
        self._verdict()

        with (
            self.assertLogs("teatree.merge_gates.renovate_fix", level="WARNING"),
            scanner_deadline(time.monotonic() - 1.0),
        ):
            assert self._scan() == []

        self.host.list_prs.assert_not_called()


@pytest.mark.real_start_gate
class TestARenovateMergeRequestStartsItsReviewAndItsFixRoundThroughTheStartGate(_RenovateHarness):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.merge_gates.own_mr_merge.AutoReviewTaskDispatcher", AutoReviewTaskDispatcher))

    def _tasks_of(self, url: str) -> list[tuple[str, str]]:
        return list(Task.objects.filter(ticket__issue_url=url).order_by("pk").values_list("phase", "status"))

    def test_its_review_starts_on_the_admins_listing_of_the_login_with_no_card_asked(self) -> None:
        self._open()

        assert self._scan() == ["factory_followup.review_armed"]

        assert self._tasks_of(_RENOVATE_MR) == [("reviewing", Task.Status.PENDING)]
        assert AutoReviewDispatch.objects.filter(slug=_BOT_PRODUCT_SLUG, pr_id=61, head_sha=HEAD).exists()
        reviewer = Ticket.objects.get(issue_url=_RENOVATE_MR)
        assert (start_approval(reviewer) or {}).get("source") == str(StartSource.RENOVATE_LISTING)
        assert not Ticket.objects.filter(issue_url=_RENOVATE_FIX_TICKET).exists()
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=START_TICKET_CARD).exists()

    def test_its_first_fix_round_is_a_planning_task_that_hands_the_findings_to_the_coding_task(self) -> None:
        self._open(approvers=[_ADMIN_APPROVAL])
        self._verdict(ReviewVerdict.Verdict.HOLD, findings=(_LOCKFILE_FINDING,))

        assert self._scan() == ["factory_followup.renovate_fix"]

        ticket = self._fix_ticket()
        assert self._tasks_of(_RENOVATE_FIX_TICKET) == [("planning", Task.Status.PENDING)]
        handoff = ticket.extra[PLANNING_HANDOFF_KEY]
        assert handoff["phase"] == "coding"
        assert "the lockfile pins a vulnerable range" in handoff["reason"]

    def test_an_admins_never_on_the_merge_request_keeps_it_unreviewed_and_unfixed(self) -> None:
        self._open(approvers=[_ADMIN_APPROVAL])
        ref = PrRef(_BOT_PRODUCT_SLUG, 61, "gitlab")
        tickets = [
            started_review_ticket(_RENOVATE_MR, ref, FACTORY_OVERLAY),
            started_fix_ticket(_RENOVATE_MR, _BOT_PRODUCT_SLUG, {}),
        ]
        for ticket in tickets:
            refuse_start_forever(ticket, by="slack:U0ADMIN")
        for checks in ("green", "failed"):
            with self.subTest(checks=checks):
                self.checks = checks

                [held] = self._signals()
                assert held.kind == "factory_followup.waiting"
                assert "start hold" in str(held.payload["status"])

        for ticket in tickets:
            ticket.refresh_from_db()
            assert start_approval(ticket) is None
        assert self._tasks_of(_RENOVATE_MR) == []
        assert self._tasks_of(_RENOVATE_FIX_TICKET) == []
        assert not AutoReviewDispatch.objects.exists()


class TestTheFactorysStrayNitThreadsSettleWithNoFixRound(_ScannerHarness):
    """The owner's merge pass resolves a factory nit thread still open with no code change, approved or not."""

    @staticmethod
    def nit_thread(*, resolved: bool) -> dict[str, object]:
        thread = colleague_note(resolved=resolved)
        marker = nit_point_marker(_OWNER_MR, HEAD, NitPoint("src/a.py", 4, "Rename the helper"))
        thread["notes"] = [{**note, "body": f"Nit: Rename the helper\n{marker}"} for note in notes([thread])]
        return {**thread, "id": "nit-thread"}

    def scan_resolving(self) -> list[str]:
        threads = self.merge_requests[_OWNER_MR].threads

        def resolve(_host: object, _url: str, ids: tuple[str, ...]) -> None:
            for thread in threads:
                if thread.get("id") in ids:
                    thread["notes"] = [{**note, "resolved": True} for note in notes([thread])]

        with patch("teatree.merge_gates.stray_nits.resolve_fixed_nit_threads", side_effect=resolve) as resolver:
            scanned = self._scan()
        self.resolved = resolver.call_args_list
        return scanned

    def test_an_unapproved_head_settles_its_stray_nit_thread_with_no_fix_round(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, url=_OWNER_MR, repo="example-group/example-client", iid="47")
        self._owner_mr(approvers=[], threads=[self.nit_thread(resolved=False)])

        self.scan_resolving()

        assert [call.args[2] for call in self.resolved] == [("nit-thread",)]
        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()
        assert self.keystone.merged == []

    def test_an_approved_head_settles_its_stray_nit_thread_and_merges_with_no_fix_round(self) -> None:
        self._owner_mr(threads=[self.nit_thread(resolved=False)])

        assert self.scan_resolving() == ["factory_followup.merged"]
        assert not Task.objects.filter(phase="coding").exists()

    def test_an_approved_head_whose_nit_thread_was_resolved_by_hand_merges(self) -> None:
        self._owner_mr(threads=[self.nit_thread(resolved=True)])

        assert self.scan_resolving() == ["factory_followup.merged"]
        assert self.resolved == []
