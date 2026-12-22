"""``landing_round``: the oldest ready requests merged onto one carrier that freezes them, then the round settled."""

import io
import os
import sys
import tempfile
from contextlib import AbstractContextManager
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core import forge_push
from teatree.core.backend_registry import get_backend_provider
from teatree.core.gates.merge_evidence_gate import record_confirmed_forge_merge
from teatree.core.management.commands import _landing_round_start as round_start
from teatree.core.merge import landing_round_settle
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.landing_round import REBUILD_RETRY
from teatree.core.merge.landing_round_receipts import RoundReceipts
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import PullRequest, ReviewVerdict, Ticket
from teatree.core.models.carrier_freeze import frozen_by_carrier
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.review.mr_text_publish import MrTextWriter
from teatree.started_tickets.landing_round_trigger import LandingRoundTrigger
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry
from tests._overlay_hooks import stub_overlay
from tests._start_gate import at_a_terminal
from tests.factories import PullRequestFactory, TaskFactory
from tests.teatree_core.merge.overlap_helpers import RecordingForge, git, make_three_heads, with_bare_origin

SLUG = "souliane/teatree"
CARRIER = f"https://github.com/{SLUG}/pull/99"
ADMIN = "an-admin"
REFUSED = "refused: No landing round: only an admin or the coordinator lands one; "
COLLEAGUES_READ = entry("teatree", SLUG, forge="github", product_workflow=True)


def _url(pr_id: int) -> str:
    return pull_request_url("github", SLUG, pr_id)


class LandingRoundCase(TestCase):
    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clone, shas = make_three_heads(tmp)
        with_bare_origin(self.clone)
        self.shas = {11: shas["a"], 12: shas["c"], 13: shas["b"]}
        self.tickets = {pr_id: self._ready(pr_id, sha) for pr_id, sha in self.shas.items()}
        listed = [
            {"number": n, "head": {"sha": sha}, "base": {"ref": "main"}, "body": ""} for n, sha in self.shas.items()
        ]
        self.pushed: list[str] = []
        self.published: list[str] = []
        provider = get_backend_provider()
        self.enterContext(declaring([entry("teatree", SLUG, forge="github")], factory_repo="teatree"))
        self.enterContext(patch.dict(os.environ, {"FACTORY_REPO_URL": f"https://github.com/{SLUG}.git"}))
        self.enterContext(patch.object(provider, "get_code_host_for_url", return_value=RecordingForge(listed)))
        self.enterContext(patch.object(round_start, "matching_clone", return_value=self.clone))
        self.enterContext(patch.object(forge_push, "push_branch", side_effect=self._push))
        self.enterContext(patch.object(round_start, "ensure_remote_pr", return_value={"url": CARRIER}))
        self.enterContext(patch.object(landing_round_settle, "build_publish_host", return_value=MagicMock()))
        self.enterContext(patch.object(landing_round_settle, "matching_clone", return_value=self.clone))
        self.enterContext(patch.object(MrTextWriter, "publish_description", autospec=True, side_effect=self._publish))
        admins = {"an-overlay": stub_overlay(is_admin_login=lambda login: login == ADMIN)}
        self.enterContext(patch("teatree.core.intake.interactive_operator.get_all_overlays", return_value=admins))
        self.enterContext(at_a_terminal(ADMIN))

    def _ready(self, pr_id: int, sha: str) -> Ticket:
        pull_request = PullRequestFactory(url=_url(pr_id), repo=SLUG, iid=str(pr_id))
        ReviewVerdict.objects.create(
            slug=SLUG,
            pr_id=pr_id,
            reviewed_sha=sha,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
            findings=[],
            blast_class="logic",
            gh_verify_result="green",
        )
        return pull_request.ticket

    def _push(self, *, repo: Path, branch: str, ship_opens_pr: bool, replaces: str = "") -> MagicMock:
        self.pushed.append((branch, replaces))
        return MagicMock(ok=ship_opens_pr, pushed_sha=git(repo, "rev-parse", "HEAD"))

    def _publish(self, writer: MrTextWriter, description: str) -> str:
        self.published.append(description)
        return f"chore(merge): land the round\n\n{description}"

    def _start(self, *args: str) -> str:
        out = io.StringIO()
        call_command("landing_round", "start", *args, stdout=out, stderr=out)
        return out.getvalue()


class TestStartingALandingRound(LandingRoundCase):
    def test_the_ready_requests_merge_in_order_and_the_opened_carrier_freezes_the_ones_it_carries(self) -> None:
        said = self._start()

        [(branch, _)] = self.pushed
        carrier_tip = git(self.clone, "rev-parse", branch)
        for pr_id in (11, 12):
            git(self.clone, "merge-base", "--is-ancestor", self.shas[pr_id], carrier_tip)
            assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[pr_id].pk)) == CARRIER
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[13].pk)) is None
        assert PullRequest.objects.get(url=CARRIER).ticket.extra["carries"] == [_url(11), _url(12)]
        assert self.published[0].splitlines() == [
            f"Carries: {_url(11)} {_url(12)}",
            "",
            f"1. {_url(11)} at {self.shas[11]}, carried",
            f"2. {_url(12)} at {self.shas[12]}, carried",
            f"3. {_url(13)} at {self.shas[13]}, left out: it conflicts with the requests merged before it",
        ]
        assert said.splitlines() == [
            f"Landing round opened at {CARRIER}: it carries #11, #12, frozen until it lands or closes.",
            "  left out #13: it conflicts with the requests merged before it",
        ]

    def test_a_request_left_out_by_hand_stays_out_and_nothing_is_started_when_none_is_ready(self) -> None:
        self._start("--leave-out", "11")

        assert self.published[0].splitlines()[0] == f"Carries: {_url(12)} {_url(13)}"
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[11].pk)) is None

        err = io.StringIO()
        with pytest.raises(SystemExit):
            call_command("landing_round", "start", "--leave-out", "11", stderr=err)
        assert "#12 it rides in another open round" in err.getvalue()
        assert len(self.pushed) == 1

    def test_no_round_starts_by_hand_on_a_repository_colleagues_read(self) -> None:
        err = io.StringIO()
        with declaring([COLLEAGUES_READ], factory_repo="teatree"), pytest.raises(SystemExit):
            call_command("landing_round", "start", stderr=err)

        assert f"{SLUG} is read by colleagues" in err.getvalue()
        assert self.pushed == []


class TestOnlyAnAdminOrTheCoordinatorLandsARound(LandingRoundCase):
    def _both_verbs(self) -> list[str]:
        said = []
        for verb in ("settle", "start"):
            out = io.StringIO()
            try:
                call_command("landing_round", verb, stdout=out, stderr=out)
            except SystemExit:
                said.append(f"refused: {out.getvalue()}")
            else:
                said.append(out.getvalue())
        return said

    def test_a_run_that_is_not_the_coordinator_is_refused_both_verbs_and_nothing_is_pushed(self) -> None:
        for run in (TaskFactory(phase="coding"), TaskFactory(phase="coordinating", slack_origin={})):
            with patch.dict(os.environ, {RUN_TASK_ENV: str(run.pk)}):
                said = self._both_verbs()

            assert said == [f"{REFUSED}run task #{run.pk} is not the coordinator.\n"] * 2
        assert self.pushed == []

    def test_an_agent_session_or_a_login_that_is_no_admin_is_refused_both_verbs(self) -> None:
        refused = [f"{REFUSED}the caller is no admin at a terminal.\n"] * 2
        with patch.object(sys.stdin, "isatty", return_value=False):
            assert self._both_verbs() == refused
        with at_a_terminal("a-colleague"):
            assert self._both_verbs() == refused
        assert self.pushed == []

    def test_the_coordinators_run_settles_and_starts_a_round(self) -> None:
        coordinator = TaskFactory(phase="coordinating", slack_origin={"asker_level": "admin"})
        with patch.dict(os.environ, {RUN_TASK_ENV: str(coordinator.pk)}):
            self._assert_lands_a_round(self._both_verbs())

    def test_an_admin_at_a_terminal_settles_and_starts_a_round(self) -> None:
        self._assert_lands_a_round(self._both_verbs())

    def _assert_lands_a_round(self, said: list[str]) -> None:
        assert said[0] == "No landing round carries members.\n"
        assert said[1].startswith(f"Landing round opened at {CARRIER}: it carries #11, #12")
        assert len(self.pushed) == 1


class TestTheLoopBundlesTheOwnersRequestsReadyForHalfAnHour(LandingRoundCase):
    def _tick(self, *, ready_for: timedelta) -> None:
        ReviewVerdict.objects.update(recorded_at=timezone.now() - ready_for)
        with patch.object(sys.stdin, "isatty", return_value=False):
            assert LandingRoundTrigger().scan() == []

    def test_requests_ready_for_29_minutes_are_left_alone(self) -> None:
        self._tick(ready_for=timedelta(minutes=29))

        assert self.pushed == []
        assert not PullRequest.objects.filter(url=CARRIER).exists()

    def test_requests_ready_for_30_minutes_join_a_round_and_nothing_asks_the_owner(self) -> None:
        self._tick(ready_for=timedelta(minutes=30))

        assert len(self.pushed) == 1
        assert self.published[0].splitlines()[0] == f"Carries: {_url(11)} {_url(12)}"
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[11].pk)) == CARRIER
        assert DeferredQuestion.objects.count() == 0

    def test_a_colleagues_repository_is_never_bundled(self) -> None:
        with declaring([COLLEAGUES_READ], factory_repo="teatree"):
            self._tick(ready_for=timedelta(hours=5))

        assert self.pushed == []
        assert not PullRequest.objects.filter(url=CARRIER).exists()


class TestSettlingALandingRound(LandingRoundCase):
    def setUp(self) -> None:
        super().setUp()
        self._start()
        [(self.branch, _)] = self.pushed

    def _forge(self, *, merge: PrMergeState, checks: dict[int, str], head: str = "") -> AbstractContextManager[object]:
        def for_ref(ref: PrRef, **_: object) -> MagicMock:
            query = MagicMock()
            query.pr_merge_state.return_value = merge if ref.pr_id == 99 else PrMergeState("CLOSED", "")
            query.live_head_sha.return_value = head or git(self.clone, "rev-parse", self.branch)
            query.required_checks_status.side_effect = lambda head_sha=None: checks.get(ref.pr_id, "green")
            return query

        return patch.object(CodeHostQuery, "for_ref", side_effect=for_ref)

    def _settle(self, *, merge: PrMergeState, checks: dict[int, str], head: str = "") -> str:
        out = io.StringIO()
        with self._forge(merge=merge, checks=checks, head=head):
            call_command("landing_round", "settle", stdout=out)
        return out.getvalue()

    def _outcomes(self) -> list[tuple[str, str]]:
        receipts = RoundReceipts.of(PullRequest.objects.get(url=CARRIER).ticket)
        assert receipts is not None
        return [(receipt.url, receipt.outcome) for receipt in receipts.receipts]

    def test_failing_combined_checks_take_out_the_member_whose_own_checks_fail_and_rebuild_the_round(self) -> None:
        before = git(self.clone, "rev-parse", self.branch)

        said = self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"})

        assert self._outcomes() == [(_url(11), "isolated"), (_url(12), "carried"), (_url(13), "left out")]
        assert self.pushed[-1] == (self.branch, before)
        git(self.clone, "merge-base", "--is-ancestor", self.shas[12], self.branch)
        assert git(self.clone, "branch", "--list", self.branch, "--contains", self.shas[11]) == ""
        assert self.published[-1].splitlines()[0] == f"Carries: {_url(12)}"
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[11].pk)) is None
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[12].pk)) == CARRIER
        assert f"{_url(11)} is taken out" in said

    def test_taking_out_the_last_member_pushes_nothing_and_releases_it(self) -> None:
        self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"})
        pushes = len(self.pushed)

        said = self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed"})

        assert self._outcomes() == [(_url(11), "isolated"), (_url(12), "isolated"), (_url(13), "left out")]
        assert len(self.pushed) == pushes
        assert self.published[-1].splitlines()[0] == "Carries:"
        assert frozen_by_carrier(Ticket.objects.get(pk=self.tickets[12].pk)) is None
        assert "nothing is left to carry" in said

    def test_passing_combined_checks_change_nothing(self) -> None:
        said = self._settle(merge=PrMergeState("OPEN", ""), checks={99: "pending", 12: "failed"})

        assert self._outcomes() == [(_url(11), "carried"), (_url(12), "carried"), (_url(13), "left out")]
        assert len(self.pushed) == 1
        assert "are pending" in said

    def test_two_ticks_on_the_same_failed_head_rebuild_and_push_the_round_once(self) -> None:
        before = git(self.clone, "rev-parse", self.branch)
        self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"}, head=before)

        said = self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"}, head=before)

        assert self.pushed[1:] == [(self.branch, before)]
        assert self._outcomes() == [(_url(11), "isolated"), (_url(12), "carried"), (_url(13), "left out")]
        assert before in said

    def test_a_rebuild_the_forge_refuses_holds_the_round_with_its_cause_until_the_retry_is_due(self) -> None:
        failed = {99: "failed", 11: "failed"}
        on_the_forge = git(self.clone, "rev-parse", self.branch)
        refusal = MagicMock(ok=False, detail="the forge refused the push")
        with patch.object(forge_push, "push_branch", return_value=refusal) as push:
            self._settle(merge=PrMergeState("OPEN", ""), checks=failed, head=on_the_forge)
            said = self._settle(merge=PrMergeState("OPEN", ""), checks=failed, head=on_the_forge)
            assert push.call_count == 1
            carrier = PullRequest.objects.get(url=CARRIER).ticket
            receipts = RoundReceipts.of(carrier)
            assert receipts is not None
            assert "the forge refused the push" in receipts.held
            assert self._outcomes() == [(_url(11), "carried"), (_url(12), "carried"), (_url(13), "left out")]
            assert "the forge refused the push" in said

            with patch.object(timezone, "now", return_value=timezone.now() + REBUILD_RETRY):
                self._settle(merge=PrMergeState("OPEN", ""), checks=failed, head=on_the_forge)
            assert push.call_count == 2

    def test_the_loop_never_rebuilds_a_round_on_a_repository_colleagues_read(self) -> None:
        failed = self._forge(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"})
        with (
            declaring([COLLEAGUES_READ], factory_repo="teatree"),
            failed,
            patch.object(sys.stdin, "isatty", return_value=False),
        ):
            assert LandingRoundTrigger().scan() == []

        assert len(self.pushed) == 1
        assert self._outcomes() == [(_url(11), "carried"), (_url(12), "carried"), (_url(13), "left out")]

    def test_a_round_settled_by_hand_is_held_not_rebuilt_on_a_repository_colleagues_read(self) -> None:
        with declaring([COLLEAGUES_READ], factory_repo="teatree"):
            said = self._settle(merge=PrMergeState("OPEN", ""), checks={99: "failed", 11: "failed"})

        assert len(self.pushed) == 1
        assert self._outcomes() == [(_url(11), "carried"), (_url(12), "carried"), (_url(13), "left out")]
        receipts = RoundReceipts.of(PullRequest.objects.get(url=CARRIER).ticket)
        assert receipts is not None
        assert f"{SLUG} is read by colleagues" in receipts.held
        assert "held" in said

    def test_a_merged_round_lands_only_the_members_whose_change_is_on_the_target(self) -> None:
        git(self.clone, "checkout", "-q", "-b", "landed", "origin/main")
        git(self.clone, "cherry-pick", self.shas[11])
        git(self.clone, "push", "-q", "origin", "landed:main")
        merged = PrMergeState("MERGED", git(self.clone, "rev-parse", "landed"))
        PullRequest.objects.filter(url__in=[_url(11), _url(12)]).update(state=PullRequest.State.CLOSED)

        self._settle(merge=merged, checks={})

        assert self._outcomes() == [(_url(11), "landed"), (_url(12), "missing from the target"), (_url(13), "left out")]
        with patch.object(CodeHostQuery, "for_ref", side_effect=lambda ref, **_: _merged_only(ref, merged)):
            assert record_confirmed_forge_merge(Ticket.objects.get(pk=self.tickets[11].pk))
            assert not record_confirmed_forge_merge(Ticket.objects.get(pk=self.tickets[12].pk))


def _merged_only(ref: PrRef, merged: PrMergeState) -> MagicMock:
    query = MagicMock()
    query.pr_merge_state.return_value = merged if ref.pr_id == 99 else PrMergeState("CLOSED", "")
    return query
