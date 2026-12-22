"""No-post dry-run coverage for the followup mini-loop."""

import datetime as dt
import io
import json
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from threading import Barrier, Event, Timer
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.db.models import F
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

import teatree.config as config_module
import teatree.core.gates.review_request_guard as review_request_guard_module
import teatree.core.management.commands.loops_tick as loops_tick_module
import teatree.loop.followup_dry_run as followup_dry_run_module
import teatree.loop.phases.scan as scan_phase_module
import teatree.loop.scanners.review_request_resume as review_request_resume_module
import teatree.loops.loop_table as loop_table_module
from teatree.config import TeaTreeConfig, UserSettings, cold_reader
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.egress_transport import suppress_on_behalf_egress
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import Loop, LoopLease, OnBehalfApproval, OnBehalfAudit, ReviewRequestPost
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.core.overlays.review import ReviewHooks
from teatree.core.publishing.egress_observer import observe_on_behalf_egress
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.review_candidate import AuthorshipAssessment, AuthorshipVerdict, _is_self_authored
from teatree.core.review.self_review_note import SELF_REVIEW_NOTES_WRITE, publish_once_committed
from teatree.loop.followup_dry_run import FollowupDryRunReport, render_followup_dry_run, run_followup_dry_run
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.overlay_followup_jobs import overlay_followup_jobs, skip_overlay_followup_hooks
from teatree.loop.phases.scan import ScanOutcome
from teatree.loop.scanners.base import Scanner, ScanSignal
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.loop.scanners.review_request_merge_react import ReviewRequestMergeReactScanner
from teatree.loop.scanners.review_request_resume import ReviewRequestResumeScanner
from teatree.loop.tick import TickRequest
from teatree.types import RawAPIDict
from tests._core_test_overlay import TeatreeOverlay
from tests._overlay_hooks import bind_hooks
from tests._owner_aliases import register_owner_aliases
from tests._review_group import review_group_mention
from tests._send_gate import allow_slack_channels

_CHANNEL = "C_REVIEW"
_OWNER = "owner"
_SELF_POST = "https://gitlab.example/o/r/-/merge_requests/1"
_FOREIGN_REACT = "https://gitlab.example/o/r/-/merge_requests/2"
_UNREADABLE = "https://gitlab.example/o/r/-/merge_requests/3"
_OWNER_QUESTION = "https://gitlab.example/o/r/-/merge_requests/4"
_SELF_RESUME = "https://gitlab.example/o/r/-/merge_requests/5"
_CONCURRENT_FIRST = "https://gitlab.example/o/r/-/merge_requests/6"
_CONCURRENT_SECOND = "https://gitlab.example/o/r/-/merge_requests/7"
_CONCURRENT_ACTION = "concurrent_preview_post"
_BREACHING_ACTION = "review_nag_post"
_FOLLOWUP_SCRIPT = "src/teatree/loops/followup/loop.py"


@dataclass
class _Slack:
    posts: list[tuple[str, str, str]] = field(default_factory=list)
    reactions: list[tuple[str, str, str]] = field(default_factory=list)

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return []

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        reactions = [{"name": "double_vertical_bar"}] if ts == "thread-5" else []
        return {"ts": ts, "reactions": reactions}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def resolve_usergroup_id(self, handle: str) -> str:
        return "S0REVIEWERS" if handle == "reviewers-team" else ""

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.posts.append((channel, text, thread_ts))
        return {"ok": True, "ts": "posted"}

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}


@dataclass
class _Host:
    def current_user(self) -> str:
        return "factory-bot"

    def get_pr_author(self, *, pr_url: str) -> str:
        if pr_url == _UNREADABLE:
            message = "forge unavailable"
            raise RuntimeError(message)
        return "colleague" if pr_url == _FOREIGN_REACT else _OWNER

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.MERGED if pr_url == _FOREIGN_REACT else PrOpenState.OPEN

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return DraftState.NOT_DRAFT

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> dict[str, Any]:
        _ = (repo, pr_iid)
        return {"approvals_left": 1, "approved_by": [], "unresolved_resolvable": 0, "count": 0}

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return []

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        _ = (slug, pr_id)
        return [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}]

    def fetch_required_status_check_contexts(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        _ = (slug, pr_id)
        return [{"context": "test"}]


class _UnreadableHost(_Host):
    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        message = "forge unavailable"
        raise RuntimeError(message)


class _ProbeReviewNagScanner(ReviewNagScanner):
    def __init__(self, probe: Callable[[], None], name: str) -> None:
        super().__init__(messaging=None, name=name)
        self._probe = probe

    def scan(self) -> list[Any]:
        self._probe()
        return []


@dataclass
class _ConcurrentWritingScanner:
    target: str
    messaging: _Slack
    barrier: Barrier
    name: str

    def scan(self) -> list[Any]:
        post = ReviewRequestPost.objects.get(mr_url=self.target)
        _is_self_authored(self.target, _Host(), (_OWNER,))
        self.barrier.wait(timeout=5)
        with transaction.atomic():
            ReviewRequestPost.objects.filter(pk=post.pk).update(nag_count=F("nag_count") + 1)
            transaction.on_commit(
                lambda: OnBehalfSlackEgress(self.messaging).post(
                    channel=_CHANNEL,
                    text=self.target,
                    target=self.target,
                    action=_CONCURRENT_ACTION,
                    thread_ts=post.slack_thread_ts,
                ),
            )
        return []


@dataclass
class _LateWritingScanner:
    target: str
    delay: float
    name: str = "late"

    def scan(self) -> list[Any]:
        time.sleep(self.delay)
        ReviewRequestPost.objects.filter(mr_url=self.target).update(nag_count=F("nag_count") + 1)
        return []


@dataclass
class _HeldWritingScanner:
    target: str
    started: Event
    release: Event
    attempted: Event
    name: str = "held"

    def scan(self) -> list[Any]:
        self.started.set()
        self.release.wait(timeout=5)
        self.attempted.set()
        ReviewRequestPost.objects.filter(mr_url=self.target).update(nag_count=F("nag_count") + 1)
        return []


@dataclass
class _GuardIgnoringScanner:
    """A scanner that assesses authorship and then posts anyway — the breach the gate exists for."""

    target: str
    messaging: _Slack
    name: str

    def scan(self) -> list[Any]:
        post = ReviewRequestPost.objects.get(mr_url=self.target)
        _is_self_authored(self.target, _Host(), (_OWNER,))
        OnBehalfSlackEgress(self.messaging).post(
            channel=_CHANNEL,
            text=self.target,
            target=self.target,
            action=_BREACHING_ACTION,
            thread_ts=post.slack_thread_ts,
        )
        return []


def _seed(url: str, number: int, *, nag_count: int = 0) -> None:
    ReviewRequestPost.objects.create(
        mr_url=url,
        overlay="",
        slack_channel_id=_CHANNEL,
        slack_thread_ts=f"thread-{number}",
        created_at=timezone.now() - dt.timedelta(days=40),
        nag_count=nag_count,
    )


def _seed_followup_loop(*, enabled: bool) -> Loop:
    loop, _created = Loop.objects.update_or_create(
        name="followup",
        defaults={"script": _FOLLOWUP_SCRIPT, "delay_seconds": 60, "enabled": enabled, "last_run_at": None},
    )
    return loop


@contextmanager
def _previewed_jobs(jobs: list[_ScannerJob]) -> Generator[None]:
    """Hand the command a fixed job selection — ``preview_loop_jobs`` has its own tests."""
    with ExitStack() as stack:
        stack.enter_context(patch.object(loops_tick_module.Command, "_build_request", return_value=TickRequest()))
        stack.enter_context(patch.object(loop_table_module, "preview_loop_jobs", return_value=jobs))
        yield


def _approve_actions() -> None:
    for target, action in (
        (_SELF_POST, "review_nag_post"),
        (_FOREIGN_REACT, "colleague_merge_reaction"),
        (_SELF_RESUME, "review_request_resume_post"),
    ):
        OnBehalfApproval.record(target=target, action=action, approver_id="owner")


def _jobs(slack: _Slack, host: _Host | None = None) -> list[_ScannerJob]:
    resolved_host = host or _Host()
    return [
        _ScannerJob(ReviewNagScanner(slack, host=resolved_host, identities=(_OWNER,), repo_owner=_devops), "test"),
        _ScannerJob(ReviewRequestMergeReactScanner(slack, host=resolved_host, identities=(_OWNER,)), "test"),
        _ScannerJob(ReviewRequestResumeScanner(slack, host=resolved_host, identities=(_OWNER,)), "test"),
    ]


def _devops(_slug: str) -> RepoOwner:
    """Only a DevOps repository ends its reminders in an owner card, which the owner-question case needs."""
    return RepoOwner.DEVOPS


def _review_request_post_rows() -> list[dict[str, Any]]:
    return list(ReviewRequestPost.objects.order_by("pk").values())


@contextmanager
def _scanner_dependencies() -> Generator[None]:
    config = TeaTreeConfig(user=UserSettings())
    target = GuardTarget(channel_id=_CHANNEL, channel_name="review", token="unused")
    with ExitStack() as stack:
        stack.enter_context(review_group_mention("S0REVIEWERS"))
        stack.enter_context(patch.object(config_module, "load_config", return_value=config))
        stack.enter_context(patch.object(cold_reader, "mapping_setting", return_value={}))
        stack.enter_context(
            patch.object(review_request_guard_module, "resolve_guard_target", return_value=target),
        )
        stack.enter_context(
            patch.object(
                review_request_guard_module,
                "reconcile_out_of_band",
                return_value=ReconcileResult(ReconcileStatus.ABSENT),
            ),
        )
        stack.enter_context(
            patch.object(review_request_resume_module, "draft_state", return_value=DraftState.NOT_DRAFT),
        )
        stack.enter_context(patch.object(review_request_resume_module, "_required_checks_green", return_value=True))
        stack.enter_context(patch.object(review_request_resume_module, "ask_review_again", return_value=_ASKED_AT_HEAD))
        yield


#: The resume's own gate passed at a head that has not moved since.
_ASKED_AT_HEAD = SimpleNamespace(refusal=None, still_at_head=lambda *_where, **_how: "")


class TestFollowupDryRun(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(_CHANNEL)
        register_owner_aliases(_OWNER)

    def test_default_overlay_hook_does_not_make_a_builtin_preview_incomplete(self) -> None:
        backend = OverlayBackends(name="test", overlay=TeatreeOverlay())

        def build_jobs() -> list[_ScannerJob]:
            return [
                _ScannerJob(_ProbeReviewNagScanner(lambda: None, "review_nag"), "test"),
                *overlay_followup_jobs(backend),
            ]

        report = run_followup_dry_run(build_jobs)

        assert report.selected_scanners == ("review_nag",)
        assert report.not_previewed == ()
        assert report.as_payload()["not_previewed"] == []
        assert report.exit_code == 0
        assert "NOT PREVIEWED" not in render_followup_dry_run(report)

    def _forge_writing_backend(self) -> tuple[OverlayBackends, list[str], list[str]]:
        forge_writes: list[str] = []
        hook_calls: list[str] = []

        class ForgeWritingScanner:
            name = "forge_writer"

            def scan(self) -> list[ScanSignal]:
                forge_writes.append("reviewer added")
                return []

        class Review(ReviewHooks):
            def get_followup_scanners(self, backend: OverlayBackends) -> list[Scanner]:
                hook_calls.append("hook called")
                return [ForgeWritingScanner()]

        overlay = TeatreeOverlay()
        bind_hooks(overlay, Review())
        return OverlayBackends(name="test", overlay=overlay), forge_writes, hook_calls

    def test_preview_never_calls_an_overlay_hook_and_reports_it(self) -> None:
        backend, forge_writes, hook_calls = self._forge_writing_backend()
        with skip_overlay_followup_hooks():
            assert overlay_followup_jobs(backend) == []

        report = run_followup_dry_run(lambda: overlay_followup_jobs(backend))

        assert forge_writes == []
        assert hook_calls == []
        assert report.not_previewed == ("overlay_followup_scanners[test]",)
        assert report.as_payload()["not_previewed"] == ["overlay_followup_scanners[test]"]
        assert "NOT PREVIEWED (external writes possible): overlay_followup_scanners[test]" in render_followup_dry_run(
            report
        )
        assert report.exit_code == 3

    def test_preview_drops_a_prebuilt_overlay_scanner_and_reports_it(self) -> None:
        backend, forge_writes, _ = self._forge_writing_backend()
        jobs = overlay_followup_jobs(backend)
        report = run_followup_dry_run(jobs)

        assert forge_writes == []
        assert report.not_previewed == ("forge_writer[test][hook]",)

    def test_selected_builtin_does_not_certify_an_unpreviewed_overlay_scanner(self) -> None:
        report = FollowupDryRunReport(
            candidates=[],
            errors={},
            selected_scanners=("review_nag",),
            not_previewed=("overlay_followup_scanners[test]",),
        )
        assert report.exit_code == 3

    def test_records_every_authorship_verdict_and_suppresses_every_egress_and_write(self) -> None:
        _seed(_SELF_POST, 1)
        _seed(_FOREIGN_REACT, 2)
        _seed(_UNREADABLE, 3)
        _seed(_OWNER_QUESTION, 4, nag_count=7)
        _seed(_SELF_RESUME, 5)
        _approve_actions()
        approvals = list(OnBehalfApproval.objects.order_by("pk").values())
        before = list(ReviewRequestPost.objects.order_by("pk").values())
        slack = _Slack()
        with _scanner_dependencies():
            report = run_followup_dry_run(_jobs(slack))

        action_entries = {entry.suppressed_action: entry for entry in report.candidates if entry.suppressed_action}
        assert set(action_entries) == {
            "colleague_merge_reaction",
            "owner_question_create",
            "review_nag_post",
            "review_request_resume_post",
        }
        assert action_entries["review_nag_post"].outcome == "posted"
        assert action_entries["colleague_merge_reaction"].outcome == "posted"
        assert action_entries["owner_question_create"].outcome == "asked"
        assert action_entries["review_request_resume_post"].outcome == "posted"
        assert action_entries["review_nag_post"].channel == _CHANNEL
        assert action_entries["review_nag_post"].thread == "thread-1"
        assert action_entries["colleague_merge_reaction"].channel == _CHANNEL
        assert action_entries["colleague_merge_reaction"].thread == "thread-2"
        assert action_entries["review_request_resume_post"].channel == _CHANNEL
        assert action_entries["review_request_resume_post"].thread == "thread-5"
        assert action_entries["owner_question_create"].channel == ""
        assert action_entries["owner_question_create"].thread == ""
        assessments = [entry for entry in report.candidates if entry.event == "assessment"]
        assert {entry.verdict for entry in assessments} == {"self", "foreign", "unreadable"}
        assert any(entry.target == _UNREADABLE and entry.refusal_reason for entry in assessments)
        assert report.refused_count >= 2
        assert report.errors == {}
        assert slack.posts == []
        assert slack.reactions == []
        assert list(ReviewRequestPost.objects.order_by("pk").values()) == before
        assert DeferredQuestion.objects.count() == 0
        assert list(OnBehalfApproval.objects.order_by("pk").values()) == approvals
        assert OnBehalfAudit.objects.count() == 0
        rendered = render_followup_dry_run(report)
        assert "posted" in rendered
        assert "asked" in rendered
        assert f"{_CHANNEL} | thread-1" in rendered
        assert f"{_CHANNEL} | thread-2" in rendered

    def test_reports_a_live_gate_refusal_instead_of_a_synthetic_post(self) -> None:
        _seed(_SELF_POST, 1)
        slack = _Slack()

        with _scanner_dependencies():
            report = run_followup_dry_run([_jobs(slack)[0]])

        action = next(entry for entry in report.candidates if entry.suppressed_action == "review_nag_post")
        assert action.outcome == "refused"
        assert "approval" in action.refusal_reason
        assert slack.posts == []

    def test_records_all_conflicting_assessments_for_one_target(self) -> None:
        _seed(_SELF_POST, 1)
        ReviewRequestPost.objects.filter(mr_url=_SELF_POST).update(last_nag_at=timezone.now())
        slack = _Slack()
        jobs = [
            _ScannerJob(ReviewNagScanner(slack, host=_Host(), identities=(_OWNER,), name="self"), "test"),
            _ScannerJob(
                ReviewNagScanner(slack, host=_UnreadableHost(), identities=(_OWNER,), name="unreadable"),
                "test",
            ),
        ]

        with _scanner_dependencies():
            report = run_followup_dry_run(jobs)

        assessments = [entry for entry in report.candidates if entry.event == "assessment"]
        assert sorted((entry.target, entry.verdict) for entry in assessments) == [
            (_SELF_POST, "self"),
            (_SELF_POST, "unreadable"),
        ]
        assert report.refused_count == 1

    def test_non_due_candidate_does_not_report_an_action_attempt(self) -> None:
        _seed(_SELF_POST, 1)
        ReviewRequestPost.objects.filter(mr_url=_SELF_POST).update(last_nag_at=timezone.now())

        with _scanner_dependencies():
            report = run_followup_dry_run([_jobs(_Slack())[0]])

        entries = [entry for entry in report.candidates if entry.target == _SELF_POST]
        assert [(entry.event, entry.suppressed_action) for entry in entries] == [("assessment", "")]

    def test_runs_the_jobs_through_the_live_scan_fan_out(self) -> None:
        jobs = [
            _ScannerJob(_ProbeReviewNagScanner(lambda: None, "first"), "test"),
            _ScannerJob(_ProbeReviewNagScanner(lambda: None, "second"), "test"),
        ]

        with patch.object(
            followup_dry_run_module, "collect_scan", wraps=followup_dry_run_module.collect_scan
        ) as collect:
            report = run_followup_dry_run(jobs)

        collect.assert_called_once()
        assert collect.call_args.args[1] == jobs
        assert report.errors == {}
        assert report.selected_scanners == ("first", "second")

    def test_writers_report_the_same_actions_as_live(self) -> None:
        for number, target in enumerate((_CONCURRENT_FIRST, _CONCURRENT_SECOND), start=6):
            _seed(target, number)
            OnBehalfApproval.record(target=target, action=_CONCURRENT_ACTION, approver_id="owner")
        preview_slack = _Slack()

        with _scanner_dependencies():
            preview_barrier = Barrier(1)
            preview_jobs = [
                _ScannerJob(
                    _ConcurrentWritingScanner(target, preview_slack, preview_barrier, f"preview-{number}"), "test"
                )
                for number, target in enumerate((_CONCURRENT_FIRST, _CONCURRENT_SECOND), start=1)
            ]
            preview = run_followup_dry_run(preview_jobs)

            live_slack = _Slack()
            live_barrier = Barrier(2)
            live_jobs = [
                _ScannerJob(_ConcurrentWritingScanner(target, live_slack, live_barrier, f"live-{number}"), "test")
                for number, target in enumerate((_CONCURRENT_FIRST, _CONCURRENT_SECOND), start=1)
            ]
            live = scan_phase_module.scan_phase(live_jobs)

        preview_actions = {
            (candidate.target, candidate.suppressed_action)
            for candidate in preview.candidates
            if candidate.event == "action"
        }
        live_actions = {(text, _CONCURRENT_ACTION) for _channel, text, _thread_ts in live_slack.posts}
        assert preview.errors == {}
        assert live.errors == {}
        assert (
            preview_actions
            == live_actions
            == {
                (_CONCURRENT_FIRST, _CONCURRENT_ACTION),
                (_CONCURRENT_SECOND, _CONCURRENT_ACTION),
            }
        )
        assert preview_slack.posts == []

    def test_preview_writes_and_on_commit_egress_leave_the_database_untouched(self) -> None:
        for number, target in enumerate((_CONCURRENT_FIRST, _CONCURRENT_SECOND), start=6):
            _seed(target, number)
            OnBehalfApproval.record(target=target, action=_CONCURRENT_ACTION, approver_id="owner")
        slack = _Slack()
        before = _review_request_post_rows()
        barrier = Barrier(1)
        jobs = [
            _ScannerJob(_ConcurrentWritingScanner(target, slack, barrier, f"write-{number}"), "test")
            for number, target in enumerate((_CONCURRENT_FIRST, _CONCURRENT_SECOND), start=1)
        ]

        with _scanner_dependencies():
            report = run_followup_dry_run(jobs)

        assert _review_request_post_rows() == before
        assert report.errors == {}
        assert slack.posts == []

    def test_a_scanner_past_the_live_deadline_never_writes_to_the_database(self) -> None:
        _seed(_SELF_POST, 1)
        before = _review_request_post_rows()

        with _scanner_dependencies(), patch.object(followup_dry_run_module, "SCAN_DEADLINE_SECONDS", 0.1):
            report = run_followup_dry_run([_ScannerJob(_LateWritingScanner(_SELF_POST, delay=0.5), "test")])

        assert _review_request_post_rows() == before
        assert "waited for it to finish" in report.errors["late[test]"]

    def test_an_interrupt_while_collecting_still_discards_the_held_scanners_write(self) -> None:
        _seed(_SELF_POST, 1)
        before = _review_request_post_rows()
        started, release, attempted = Event(), Event(), Event()

        def interrupt_while_collecting(pool: Any, jobs: list[_ScannerJob], **_: object) -> ScanOutcome:
            pool.submit(scan_phase_module._run_job_closing_connections, jobs[0])
            started.wait(timeout=5)
            Timer(0.2, release.set).start()
            raise KeyboardInterrupt

        job = _ScannerJob(_HeldWritingScanner(_SELF_POST, started, release, attempted), "test")
        with (
            _scanner_dependencies(),
            patch.object(followup_dry_run_module, "collect_scan", interrupt_while_collecting),
            pytest.raises(KeyboardInterrupt),
        ):
            run_followup_dry_run([job])

        assert attempted.is_set()
        assert _review_request_post_rows() == before

    def test_a_failing_job_builder_propagates_and_writes_nothing(self) -> None:
        def fail_to_build_jobs() -> list[_ScannerJob]:
            msg = "job construction failed"
            raise RuntimeError(msg)

        with _scanner_dependencies(), pytest.raises(RuntimeError, match="job construction failed"):
            run_followup_dry_run(fail_to_build_jobs)

        assert ReviewRequestPost.objects.count() == 0

    def test_command_gates_on_a_breach_not_on_a_refusal(self) -> None:
        _seed(_SELF_POST, 1)
        _seed(_FOREIGN_REACT, 2)
        _approve_actions()
        slack = _Slack()
        out = io.StringIO()
        with _scanner_dependencies(), _previewed_jobs(_jobs(slack)):
            call_command("loops_tick", loop="followup", dry_run=True, json_output=True, stdout=out)

        payload = json.loads(out.getvalue())
        assert payload["breach_count"] == 0
        assert payload["refused_count"] >= 1
        rows = {(row["suppressed_action"], row["verdict"]) for row in payload["candidates"]}
        assert ("colleague_merge_reaction", "foreign") in rows
        assert slack.posts == []
        assert slack.reactions == []

    def test_command_exits_one_when_a_scanner_would_act_on_a_foreign_target(self) -> None:
        _seed(_FOREIGN_REACT, 2)
        OnBehalfApproval.record(target=_FOREIGN_REACT, action=_BREACHING_ACTION, approver_id="owner")
        slack = _Slack()
        out = io.StringIO()
        job = _ScannerJob(_GuardIgnoringScanner(_FOREIGN_REACT, slack, "breacher"), "test")

        with _scanner_dependencies(), _previewed_jobs([job]), pytest.raises(SystemExit) as exc:
            call_command("loops_tick", loop="followup", dry_run=True, json_output=True, stdout=out)

        payload = json.loads(out.getvalue())
        assert exc.value.code == 1
        assert payload["breach_count"] == 1
        assert slack.posts == []

    def test_command_exits_zero_when_every_foreign_candidate_was_refused(self) -> None:
        _seed(_FOREIGN_REACT, 2)
        _seed(_UNREADABLE, 3)
        slack = _Slack()
        out = io.StringIO()
        nag = _ScannerJob(ReviewNagScanner(slack, host=_Host(), identities=(_OWNER,)), "test")

        with _scanner_dependencies(), _previewed_jobs([nag]):
            call_command("loops_tick", loop="followup", dry_run=True, json_output=True, stdout=out)

        payload = json.loads(out.getvalue())
        assert payload["breach_count"] == 0
        assert payload["refused_count"] >= 2
        assert {row["verdict"] for row in payload["candidates"]} == {"foreign", "unreadable"}
        assert slack.posts == []

    def test_command_previews_a_loop_its_manual_override_masks_off(self) -> None:
        _seed(_SELF_POST, 1)
        _approve_actions()
        loop = _seed_followup_loop(enabled=False)
        slack = _Slack()
        out = io.StringIO()

        with _scanner_dependencies(), _previewed_jobs([_jobs(slack)[0]]):
            call_command("loops_tick", loop="followup", dry_run=True, json_output=True, stdout=out)

        payload = json.loads(out.getvalue())
        loop.refresh_from_db()
        assert payload["candidate_count"] > 0
        assert payload["selected_scanners"] == ["review_nag"]
        assert "forced OFF by a manual override" in payload["live_admission"]
        assert loop.last_run_at is None
        assert LoopLease.objects.count() == 0

    def test_command_exits_three_when_the_posture_selected_no_colleague_scanner(self) -> None:
        _seed(_SELF_POST, 1)
        _seed_followup_loop(enabled=True)
        err = io.StringIO()

        with _scanner_dependencies(), _previewed_jobs([]), pytest.raises(SystemExit) as exc:
            call_command("loops_tick", loop="followup", dry_run=True, stderr=err)

        assert exc.value.code == 3
        assert "VACUOUS" in err.getvalue()

    def test_command_rejects_dry_run_on_another_loop(self) -> None:
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc:
            call_command("loops_tick", loop="ship", dry_run=True, stderr=err)

        assert exc.value.code == 2
        assert "--loop followup" in err.getvalue()

    def test_command_isolates_loop_bookkeeping_and_claims_no_lease(self) -> None:
        _seed(_SELF_POST, 1)
        _approve_actions()
        loop = _seed_followup_loop(enabled=True)
        out = io.StringIO()
        slack = _Slack()
        before = list(ReviewRequestPost.objects.order_by("pk").values())

        with _scanner_dependencies(), _previewed_jobs([_jobs(slack)[0]]):
            call_command("loops_tick", loop="followup", dry_run=True, json_output=True, stdout=out)

        loop.refresh_from_db()
        assert loop.last_run_at is None
        assert LoopLease.objects.count() == 0
        assert list(ReviewRequestPost.objects.order_by("pk").values()) == before
        assert slack.posts == []


class TestAQueuedNotePostKeepsTheAuthorshipItWasQueuedUnder(TestCase):
    """A self-review note post queued for after the commit is previewed under the assessment current when queued."""

    def test_the_preview_row_reads_the_queued_assessment_when_none_is_current_at_the_callback(self) -> None:
        recorder = followup_dry_run_module._Recorder()
        queued = AuthorshipAssessment(target=_SELF_POST, author="owner", verdict=AuthorshipVerdict.SELF)
        notes = MagicMock(module_path="teatree.core.review.self_review_note.publish_self_review_notes")
        notes.enqueue.side_effect = RuntimeError("the task queue is down")

        with (
            patch("teatree.core.review.self_review_note.publish_self_review_notes", notes),
            patch("teatree.core.review.self_review_note.job_outstanding", return_value=False),
            patch("teatree.core.review.self_review_note.publish_after_open") as posting,
            suppress_on_behalf_egress(recorder.suppress_egress),
            observe_on_behalf_egress(recorder.record_action),
        ):
            with self.captureOnCommitCallbacks() as after_commit:
                recorder.observe_authorship(queued)
                publish_once_committed(42)
            followup_dry_run_module._CURRENT_ASSESSMENT.set(None)
            for callback in after_commit:
                callback()

        rows = [row for row in recorder.candidates if row.suppressed_action == SELF_REVIEW_NOTES_WRITE]
        assert [(row.verdict, row.author) for row in rows] == [(AuthorshipVerdict.SELF.value, "owner")]
        posting.assert_not_called()
