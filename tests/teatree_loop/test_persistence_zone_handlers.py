"""Wire-level persistence for the revived agent-dispatch zones.

Each revived zone is exercised through the REAL ``dispatch() -> persist_agent_actions()``
round trip with a production-shaped ``ScanSignal`` — the previously-dropped zones
(red-card, red-MR fix, answerer, skill-drift) must now
produce a ``Ticket`` + ``Task`` on the registered ``(role, phase)``, be
idempotent, and — for the marker-bearing zones — claim their idempotency marker
at PERSIST time so a dropped/failed persist rolls the marker back for retry.

Anti-vacuity: on the pre-fix code every zone below except ``t3:reviewer`` /
``t3:orchestrator`` was dropped by ``_ZONE_HANDLERS`` (``logger.debug`` + skip),
so ``persist_agent_actions`` returned ``[]`` and created no rows — every
``created`` / ``Task.objects.filter(...)`` assertion here was RED before the fix.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.forge_url import loop_anchor_q
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import DeferredQuestion, Mode, ModeOverride, PullRequest, Task, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim
from teatree.core.models.ticket_scheduling import REREAD_FIRST_CLAUSE
from teatree.core.on_behalf_gate_recorded import owner_voice_permitted
from teatree.loop.dispatch import DispatchAction, dispatch
from teatree.loop.fix_dispatch import FIX_REASON_BY_KIND, TRUST_THE_CODE_CLAUSE
from teatree.loop.own_mr_fix_rounds import bound_marker
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.types import RawAPIDict
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests._owner_channel import assert_a_plain_card
from tests.factories import planned_ticket
from tests.teatree_core._on_behalf_gate_helpers import (
    seed_away_posture,
    seed_forbidding_posture,
    seed_permitting_posture,
)
from tests.teatree_core.merge.overlap_helpers import RecordingForge, forge_for, make_three_heads
from tests.teatree_loop._review_fixture import complete_review_task


def _listed_on_the_board(ticket: Ticket) -> bool:
    return Ticket.objects.exclude(loop_anchor_q("issue_url")).filter(pk=ticket.pk).exists()


def _agent_actions(signal: ScanSignal) -> list[DispatchAction]:
    """Dispatch a signal and return only its ``kind="agent"`` actions."""
    return [a for a in dispatch([signal]) if a.kind == "agent"]


def _author_row_keyed_on(pr_url: str) -> None:
    """The author row a red MR's fix lands on; the debug zone opens none for an MR nothing owns."""
    Ticket.objects.get_or_create(issue_url=pr_url, defaults={"overlay": "acme", "role": Ticket.Role.AUTHOR})


class TestDebugZoneRevived(TestCase):
    """``my_pr.failed`` → author ``debugging`` task + persist-time RedMrFixAttempt."""

    def setUp(self) -> None:
        self.enterContext(patch("teatree.loop.fix_dispatch._live_head", return_value="a" * 40))

    def _signal(self, *, pr_url: str = "https://example.com/o/r/pull/5") -> ScanSignal:
        _author_row_keyed_on(pr_url)
        return ScanSignal(
            kind="my_pr.failed",
            summary=f"PR failed: {pr_url}",
            payload={"pr_url": pr_url, "head_sha": "a" * 40, "overlay": "acme"},
        )

    def test_a_fresh_fix_ticket_is_planned_first_carrying_the_remedy(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal()))
        assert len(created) == 1
        task = created[0]
        assert task.phase == "planning"
        assert "Auto-scheduled red-MR fix — debug https://example.com/o/r/pull/5" in task.execution_reason
        assert task.ticket.role == Ticket.Role.AUTHOR

    def test_a_planned_fix_ticket_gets_its_debugging_task(self) -> None:
        planned_ticket(
            issue_url="https://x/pr/8", overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED
        )
        created = persist_agent_actions(_agent_actions(self._signal(pr_url="https://x/pr/8")))
        assert [task.phase for task in created] == ["debugging"]

    def test_claims_red_mr_fix_marker_at_persist_time(self) -> None:
        persist_agent_actions(_agent_actions(self._signal(pr_url="https://x/pr/9")))
        assert RedMrFixAttempt.objects.filter(pr_url="https://x/pr/9", head_sha="a" * 40).count() == 1

    def test_idempotent_across_ticks_same_sha(self) -> None:
        actions = _agent_actions(self._signal(pr_url="https://x/pr/10"))
        first = persist_agent_actions(actions)
        second = persist_agent_actions(_agent_actions(self._signal(pr_url="https://x/pr/10")))
        assert len(first) == 1
        assert second == []
        assert Task.objects.filter(ticket__issue_url="https://x/pr/10", phase="planning").count() == 1
        assert RedMrFixAttempt.objects.filter(pr_url="https://x/pr/10").count() == 1

    def test_role_conflict_does_not_burn_marker(self) -> None:
        # An existing REVIEWER ticket for the same url makes the handler drop
        # (role conflict) BEFORE the claim — the marker is never touched, so the
        # next tick retries once the conflict clears.
        Ticket.objects.create(issue_url="https://x/pr/11", overlay="acme", role=Ticket.Role.REVIEWER)
        created = persist_agent_actions(_agent_actions(self._signal(pr_url="https://x/pr/11")))
        assert created == []
        assert not RedMrFixAttempt.objects.filter(pr_url="https://x/pr/11").exists()

    def test_task_creation_failure_rolls_back_marker(self) -> None:
        # Force the Task write to fail AFTER the marker claim: the shared atomic block
        # must roll the RedMrFixAttempt row back so the dropped action does not burn its
        # idempotency marker.
        with patch.object(Ticket, "schedule_implementing", side_effect=RuntimeError("boom")):
            errors: dict[str, str] = {}
            created = persist_agent_actions(
                _agent_actions(self._signal(pr_url="https://x/pr/12")),
                errors=errors,
            )
        assert created == []
        assert not RedMrFixAttempt.objects.filter(pr_url="https://x/pr/12").exists()
        assert "persist:t3:debug" in errors


@pytest.mark.real_open_heads
class TestDebugZoneHoldsOnOverlap(TestCase):
    """A red PR that conflicts with an older open PR is held, unclaimed, until the older one merges."""

    def _persist(self, pr_id: int, forge: RecordingForge) -> list[Task]:
        pr_url = f"https://github.com/acme/widget/pull/{pr_id}"
        head = self.shas[{11: "a", 12: "b"}[pr_id]]
        _author_row_keyed_on(pr_url)
        signal = ScanSignal(
            kind="my_pr.failed",
            summary=f"PR failed: {pr_url}",
            payload={"pr_url": pr_url, "head_sha": head, "overlay": "acme"},
        )
        with (
            patch("teatree.loop.fix_dispatch._live_head", return_value=head),
            patch.object(CodeHostQuery, "for_ref", return_value=SimpleNamespace(backend=forge)),
            patch("teatree.core.merge.head_overlap.matching_clone", return_value=self.clone),
        ):
            return persist_agent_actions(_agent_actions(signal))

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clone, self.shas = make_three_heads(Path(self._tmp.name))

    def test_the_newer_conflicting_pr_is_held_without_burning_its_marker(self) -> None:
        created = self._persist(12, forge_for(self.shas))

        assert created == []
        assert not RedMrFixAttempt.objects.filter(pr_url__endswith="/pull/12").exists()

    def test_the_older_pr_is_dispatched(self) -> None:
        created = self._persist(11, forge_for(self.shas))

        assert [task.phase for task in created] == ["planning"]
        assert RedMrFixAttempt.objects.filter(pr_url__endswith="/pull/11").count() == 1

    def test_an_unreadable_head_list_holds_the_fix(self) -> None:
        created = self._persist(11, RecordingForge([], unreadable=True))

        assert created == []
        assert not RedMrFixAttempt.objects.filter(pr_url__endswith="/pull/11").exists()


class TestDebugZoneReadsOverlapOnlyWhereATaskCouldBeCreated(TestCase):
    _URL = "https://github.com/acme/widget/pull/40"
    _HEAD = "a" * 40

    def setUp(self) -> None:
        planned_ticket(issue_url=self._URL, overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)

    def _persist(
        self,
        *,
        head: str = _HEAD,
        fix_kind: str = RedMrFixAttempt.Kind.CI_RED,
        overlap: str | None = None,
    ) -> tuple[list[Task], MagicMock]:
        signal = ScanSignal(
            kind="my_pr.conflicted" if fix_kind == RedMrFixAttempt.Kind.MERGE_CONFLICT else "my_pr.failed",
            summary=f"PR needs a fix: {self._URL}",
            payload={
                "pr_url": self._URL,
                "title": "Show the delivery date on the summary page",
                "head_sha": head,
                "fix_kind": fix_kind,
                "overlay": "acme",
            },
        )
        with (
            patch("teatree.loop.fix_dispatch._live_head", return_value=head),
            patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=overlap) as refusal,
        ):
            return persist_agent_actions(_agent_actions(signal)), refusal

    def test_a_head_with_a_recorded_attempt_reads_no_overlap_and_mints_nothing(self) -> None:
        self._persist()
        Task.objects.update(status=Task.Status.COMPLETED)

        created, refusal = self._persist()

        assert created == []
        assert refusal.call_count == 0

    def test_a_fresh_head_reads_the_overlap_once_and_mints_the_fix(self) -> None:
        created, refusal = self._persist()

        assert [task.phase for task in created] == ["debugging"]
        assert [call.kwargs["ref"].pr_id for call in refusal.call_args_list] == [40]

    def test_an_overlap_refusal_holds_a_fresh_head_unclaimed(self) -> None:
        created, refusal = self._persist(overlap="wait for the older PR")

        assert created == []
        assert refusal.call_count == 1
        assert not RedMrFixAttempt.objects.filter(pr_url=self._URL).exists()

    def test_an_overlap_refusal_leaves_its_reason_on_the_ticket_and_one_log_line(self) -> None:
        with self.assertLogs("teatree.loop.own_mr_fix_rounds", level="INFO") as logs:
            self._persist(overlap="wait for the older PR")

        assert Ticket.objects.get(issue_url=self._URL).extra["overlap_refusal"] == "wait for the older PR"
        assert sum("wait for the older PR" in line for line in logs.output) == 1

    def test_the_same_refusal_on_the_next_tick_is_not_logged_again(self) -> None:
        self._persist(overlap="wait for the older PR")

        with self.assertNoLogs("teatree.loop.own_mr_fix_rounds", level="INFO"):
            self._persist(overlap="wait for the older PR")

    def test_the_fix_that_is_minted_clears_the_recorded_refusal(self) -> None:
        self._persist(overlap="wait for the older PR")

        created, _ = self._persist()

        assert [task.phase for task in created] == ["debugging"]
        assert "overlap_refusal" not in Ticket.objects.get(issue_url=self._URL).extra

    def test_a_new_head_after_an_attempt_at_the_old_one_reads_the_overlap(self) -> None:
        RedMrFixAttempt.claim(pr_url=self._URL, head_sha="b" * 40, kind=RedMrFixAttempt.Kind.CI_RED)

        created, refusal = self._persist()

        assert [task.phase for task in created] == ["debugging"]
        assert refusal.call_count == 1

    def test_an_attempt_of_the_other_kind_at_the_same_head_does_not_skip_the_overlap(self) -> None:
        RedMrFixAttempt.claim(pr_url=self._URL, head_sha=self._HEAD, kind=RedMrFixAttempt.Kind.CI_RED)

        created, refusal = self._persist(fix_kind=RedMrFixAttempt.Kind.MERGE_CONFLICT)

        assert [task.phase for task in created] == ["debugging"]
        assert refusal.call_count == 1

    def test_a_fix_already_open_for_the_pr_reads_no_overlap_whatever_the_head(self) -> None:
        first, _ = self._persist()
        assert len(first) == 1

        created, refusal = self._persist(head="c" * 40)

        assert created == []
        assert refusal.call_count == 0

    def test_a_claimed_head_past_the_round_bound_still_posts_the_owner_card_without_reading_overlap(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self._persist()
            Task.objects.filter(ticket__issue_url=self._URL).update(status=Task.Status.COMPLETED)

            created, refusal = self._persist()

        assert created == []
        assert refusal.call_count == 0
        card = DeferredQuestion.objects.get(dedupe_marker=bound_marker(self._URL))
        assert assert_a_plain_card(card).splitlines()[1] == f"<{self._URL}|Show the delivery date on the summary page>"


class TestDebugZoneLandsOnTheOwningTicket(TestCase):
    _PR = "https://github.com/o/r/pull/77"

    def setUp(self) -> None:
        self.enterContext(patch("teatree.loop.fix_dispatch._live_head", return_value="a" * 40))

    def _red(self, raw: RawAPIDict | None = None) -> list[Task]:
        payload: dict[str, object] = {"pr_url": self._PR, "head_sha": "a" * 40, "overlay": "acme"}
        if raw is not None:
            payload["raw"] = raw
        signal = ScanSignal(kind="my_pr.failed", summary=f"PR failed: {self._PR}", payload=payload)
        return persist_agent_actions(_agent_actions(signal))

    def _red_on_the_owners(self) -> list[Task]:
        with owners_merge_requests_in_scope("o/r"):
            raw = owners_listing(branch="owner/fix-77", head="a" * 40)
            raw["head"] = {"repo": {"full_name": "o/r"}}
            return self._red(raw=raw)

    def _owner(self, state: str = Ticket.State.PR_OPENED) -> Ticket:
        owner = planned_ticket(issue_url="https://github.com/o/r/issues/70", overlay="acme", state=state)
        PullRequest.objects.create(ticket=owner, url=self._PR, repo="o/r", iid="77")
        return owner

    def test_a_red_owned_pr_debugs_its_owner_and_mints_no_url_keyed_ticket(self) -> None:
        owner = self._owner()

        created = self._red()

        assert [(task.ticket_id, task.phase) for task in created] == [(owner.pk, "debugging")]
        assert not Ticket.objects.filter(issue_url=self._PR).exists()

    def test_a_later_review_of_that_pr_runs_on_a_reviewer_row_gated_on_the_owner(self) -> None:
        owner = self._owner()
        self._red()

        dispatch_row = AutoReviewDispatch.enqueue(slug="o/r", pr_id=77, head_sha="b" * 40, pr_url=self._PR)

        assert dispatch_row is not None
        assert dispatch_row.task.ticket.role == Ticket.Role.REVIEWER
        assert gated_ticket_for_review_task(dispatch_row.task) == owner

    def test_a_fix_for_a_pull_request_an_unplanned_ticket_holds_lands_on_it_with_no_duplicate_and_no_error(
        self,
    ) -> None:
        unplanned = Ticket.objects.create(
            issue_url="https://github.com/o/r/issues/70", overlay="acme", state=Ticket.State.PR_OPENED
        )
        PullRequest.objects.create(ticket=unplanned, url=self._PR, repo="o/r", iid="77")
        signal = ScanSignal(
            kind="my_pr.failed",
            summary=f"PR failed: {self._PR}",
            payload={"pr_url": self._PR, "head_sha": "a" * 40, "overlay": "acme"},
        )
        errors: dict[str, str] = {}

        created = persist_agent_actions(_agent_actions(signal), errors=errors)

        assert errors == {}
        assert [(task.ticket_id, task.phase) for task in created] == [(unplanned.pk, "debugging")]
        assert not Ticket.objects.filter(issue_url=self._PR).exists()

    def test_an_unplanned_owner_recording_the_pull_request_only_in_its_own_extra_takes_the_fix(self) -> None:
        owner = Ticket.objects.create(
            issue_url="https://github.com/o/r/issues/70",
            overlay="acme",
            state=Ticket.State.PR_OPENED,
            extra={"pr_urls": [self._PR]},
        )

        created = self._red()

        assert [(task.ticket_id, task.phase) for task in created] == [(owner.pk, "debugging")]
        assert not Ticket.objects.filter(issue_url=self._PR).exists()

    def test_the_owners_unowned_pr_is_taken_as_its_url_keyed_author_ticket(self) -> None:
        created = self._red_on_the_owners()

        assert [(task.ticket.issue_url, task.ticket.role, task.phase) for task in created] == [
            (self._PR, Ticket.Role.AUTHOR, "debugging")
        ]

    def test_an_unowned_pr_nobody_may_take_gets_no_ticket(self) -> None:
        assert self._red() == []
        assert not Ticket.objects.filter(issue_url=self._PR).exists()

    def test_a_terminal_owner_is_not_debugged_and_no_phantom_is_minted(self) -> None:
        self._owner(state=Ticket.State.MERGED)

        assert self._red() == []
        assert not Ticket.objects.filter(issue_url=self._PR).exists()


class TestSelfPrReviewZoneRevived(TestCase):
    """``self_pr_review.dispatch`` → reviewer ``reviewing`` task + persist-time marker.

    The Claude self-review fallback routes through the SAME ``t3:reviewer`` zone as
    a colleague review, but the ``self_pr`` payload flag sends it to the self-PR
    branch, which claims a per-SHA :class:`SelfPrReviewClaim`. Anti-vacuity: on the
    earlier code ``_handle_reviewer`` had no self-PR branch, so the unconditional
    scanner emit would create a fresh reviewing task every tick (the flood) instead
    of the single, per-SHA-deduped task these assertions pin.
    """

    def test_recorded_review_limit_creates_no_fourth_task(self) -> None:
        owner = Ticket.objects.create(issue_url="https://github.com/o/r/issues/70", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=owner, overlay="acme", url="https://github.com/o/r/pull/70", repo="o/r", iid="70"
        )
        for digit in "abc":
            ReviewVerdict.record(
                pr_id=70,
                slug="o/r",
                reviewed_sha=digit * 40,
                verdict="hold",
                reviewer_identity="reviewer-agent-7",
                ticket=owner,
            )
        with patch("teatree.core.review.review_arming.notify_user"):
            created = persist_agent_actions(_agent_actions(self._signal()))
        assert created == []
        assert not SelfPrReviewClaim.objects.filter(slug="o/r", pr_id=70).exists()

    def _signal(
        self,
        *,
        pr_url: str = "https://github.com/o/r/pull/70",
        pr_id: int = 70,
        head_sha: str = "selfsha1",
        variant: str = "claude:review",
    ) -> ScanSignal:
        return ScanSignal(
            kind="self_pr_review.dispatch",
            summary=f"self-PR review {pr_url}",
            payload={
                "slug": "o/r",
                "pr_id": pr_id,
                "head_sha": head_sha,
                "pr_url": pr_url,
                "url": pr_url,
                "variant": variant,
                "overlay": "acme",
                "title": "PR 70",
                "self_pr": True,
            },
        )

    def test_creates_reviewer_reviewing_task_routed_to_claude(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal()))
        assert len(created) == 1
        task = created[0]
        assert task.phase == "reviewing"
        assert task.ticket.role == Ticket.Role.REVIEWER
        assert task.ticket.extra["self_pr_review_variant"] == "claude:review"

    def test_dispatch_routes_self_pr_to_reviewer_zone(self) -> None:
        actions = _agent_actions(self._signal())
        assert [a.zone for a in actions] == ["t3:reviewer"]

    def test_claims_marker_at_persist_time(self) -> None:
        persist_agent_actions(_agent_actions(self._signal(pr_id=200, head_sha="selfsha-200")))
        assert SelfPrReviewClaim.objects.filter(slug="o/r", pr_id=200, head_sha="selfsha-200").count() == 1

    def test_idempotent_per_sha_after_task_completes(self) -> None:
        # The persist-time marker (not just the open-task check) dedups per SHA:
        # even after the first review task completes, the same SHA does NOT re-fire.
        first = persist_agent_actions(_agent_actions(self._signal(pr_id=201, head_sha="selfsha-201")))
        assert len(first) == 1
        from tests.teatree_core.conftest import record_review_context_for_test

        record_review_context_for_test(first[0].ticket)
        complete_review_task(first[0])
        second = persist_agent_actions(_agent_actions(self._signal(pr_id=201, head_sha="selfsha-201")))
        assert second == []
        assert Task.objects.filter(ticket__issue_url="https://github.com/o/r/pull/70", phase="reviewing").count() == 1

    def test_force_push_new_sha_re_reviews(self) -> None:
        first = persist_agent_actions(_agent_actions(self._signal(pr_id=202, head_sha="selfsha-202a")))
        assert len(first) == 1
        from tests.teatree_core.conftest import record_review_context_for_test

        record_review_context_for_test(first[0].ticket)
        complete_review_task(first[0])
        second = persist_agent_actions(_agent_actions(self._signal(pr_id=202, head_sha="selfsha-202b")))
        assert len(second) == 1

    def test_incomplete_payload_creates_nothing(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal(head_sha="")))
        assert created == []
        assert not SelfPrReviewClaim.objects.filter(slug="o/r", pr_id=70).exists()

    def test_role_conflict_does_not_burn_marker(self) -> None:
        Ticket.objects.create(issue_url="https://github.com/o/r/pull/73", overlay="acme", role=Ticket.Role.AUTHOR)
        created = persist_agent_actions(
            _agent_actions(self._signal(pr_url="https://github.com/o/r/pull/73", pr_id=73, head_sha="selfsha-73")),
        )
        assert created == []
        assert not SelfPrReviewClaim.objects.filter(slug="o/r", pr_id=73).exists()

    def test_task_creation_failure_rolls_back_marker(self) -> None:
        with patch(
            "teatree.loop.persistence_self_pr_review.create_phase_task",
            side_effect=RuntimeError("boom"),
        ):
            errors: dict[str, str] = {}
            created = persist_agent_actions(
                _agent_actions(self._signal(pr_url="https://github.com/o/r/pull/71", pr_id=71, head_sha="selfsha-71")),
                errors=errors,
            )
        assert created == []
        assert not SelfPrReviewClaim.objects.filter(slug="o/r", pr_id=71).exists()
        assert "persist:t3:reviewer" in errors


class TestRedCardZoneRevived(TestCase):
    """``red_card.signal`` → author corrective ``coding`` task, row_id stamped."""

    def _signal(self, *, row_id: int = 42) -> ScanSignal:
        return ScanSignal(
            kind="red_card.signal",
            summary="RED CARD (red_circle) from U1",
            payload={
                "row_id": row_id,
                "signal_kind": "red_circle",
                "user_id": "U1",
                "signal_text": ":red_circle:",
                "offending_message_text": "the offending message",
                "overlay": "acme",
            },
        )

    def test_creates_corrective_task_and_stamps_row_id(self) -> None:
        # On the pre-fix code red_card fell into _handle_orchestrator, whose
        # ``auto_start is not True`` guard returned None — nothing was created (RED).
        created = persist_agent_actions(_agent_actions(self._signal(row_id=42)))
        assert len(created) == 1
        task = created[0]
        assert task.phase == "planning"
        assert "Auto-scheduled RED CARD corrective action" in task.execution_reason
        assert task.ticket.role == Ticket.Role.AUTHOR
        assert task.ticket.extra["red_card_signal_id"] == 42
        assert task.ticket.issue_url == "redcard://signal/42"
        assert _listed_on_the_board(task.ticket)

    def test_idempotent_across_ticks(self) -> None:
        first = persist_agent_actions(_agent_actions(self._signal(row_id=43)))
        second = persist_agent_actions(_agent_actions(self._signal(row_id=43)))
        assert len(first) == 1
        assert second == []


class TestAutoStartOrchestratorSchedulesPlanning(TestCase):
    """An auto-started issue is routed to planning; no coding task is minted on it."""

    def _signal(self, *, url: str = "https://x/issue/900", author: str = "") -> ScanSignal:
        return ScanSignal(
            kind="issue_intake.admitted",
            summary=f"Admitted for auto-implement: {url}",
            payload={"url": url, "auto_start": True, "overlay": "acme", "author": author},
        )

    def test_auto_start_ticket_gets_a_planning_task(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal()))

        assert len(created) == 1
        task = created[0]
        assert task.phase == "planning"
        assert task.ticket.role == Ticket.Role.AUTHOR
        assert not Task.objects.filter(ticket=task.ticket, phase="coding").exists()

    def test_gitlab_author_is_recorded_on_new_ticket(self) -> None:
        url = "https://gitlab.com/acme/app/-/issues/901"
        created = persist_agent_actions(_agent_actions(self._signal(url=url, author="ALIce")))
        assert created[0].ticket.requested_by == "gitlab:alice"

    def test_existing_ticket_gets_missing_github_author_without_overwriting(self) -> None:
        url = "https://github.com/acme/app/issues/902"
        ticket = Ticket.objects.create(issue_url=url, overlay="acme")
        persist_agent_actions(_agent_actions(self._signal(url=url, author="ALIce")))
        ticket.refresh_from_db()
        assert ticket.requested_by == "github:alice"
        persist_agent_actions(_agent_actions(self._signal(url=url, author="Bob")))
        ticket.refresh_from_db()
        assert ticket.requested_by == "github:alice"


class TestSkillDriftZoneRevived(TestCase):
    def _signal(self, *, repo: str = "/repos/skills", file_path: str = "code/SKILL.md") -> ScanSignal:
        return ScanSignal(
            kind="skill_drift_detected",
            summary=f"drift {file_path}",
            payload={"repo": repo, "file_path": file_path, "finding_fingerprint": "fp1", "overlay": "acme"},
        )

    def test_creates_author_planning_task_carrying_the_drift_fix(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal()))
        assert len(created) == 1
        assert created[0].phase == "planning"
        assert "Auto-scheduled skill-drift fix — code/SKILL.md" in created[0].execution_reason
        assert created[0].ticket.role == Ticket.Role.AUTHOR
        assert _listed_on_the_board(created[0].ticket)


class TestAnswererZoneRevived(TestCase):
    def _signal(self, *, event_id: int = 55) -> ScanSignal:
        return ScanSignal(
            kind="incoming_event.task_needed",
            summary="task request (answering): what is X?",
            payload={"event_id": event_id, "phase": "answering", "detail": "what is X?", "target_ref": ""},
        )

    def test_creates_author_answering_task(self) -> None:
        created = persist_agent_actions(_agent_actions(self._signal()))
        assert len(created) == 1
        assert created[0].phase == "answering"
        assert created[0].ticket.role == Ticket.Role.AUTHOR
        assert _listed_on_the_board(created[0].ticket)


class TestCorrectionZonesClassifyKindFix(TestCase):
    """Correction-origin zones stamp ``kind=FIX`` so the S2 signal + DoD gate see them.

    On the pre-wire code every correction ticket defaulted to ``FEATURE`` — the
    fix-record DoD gate never fired and S2 read a vacuous FEATURE-only world.
    Answerer tickets are NOT corrections and stay ``FEATURE``.
    """

    def _created_ticket(self, signal: ScanSignal) -> Ticket:
        created = persist_agent_actions(_agent_actions(signal))
        assert len(created) == 1
        return created[0].ticket

    def test_red_card_ticket_is_fix(self) -> None:
        signal = ScanSignal(
            kind="red_card.signal",
            summary="RED CARD",
            payload={"row_id": 71, "signal_kind": "red_circle", "signal_text": ":red_circle:", "overlay": "acme"},
        )
        assert self._created_ticket(signal).kind == Ticket.Kind.FIX

    def test_skill_drift_ticket_is_fix(self) -> None:
        signal = ScanSignal(
            kind="skill_drift_detected",
            summary="drift",
            payload={"repo": "/r", "file_path": "a/SKILL.md", "finding_fingerprint": "fp71", "overlay": "acme"},
        )
        assert self._created_ticket(signal).kind == Ticket.Kind.FIX

    def test_answerer_ticket_stays_feature(self) -> None:
        signal = ScanSignal(
            kind="incoming_event.task_needed",
            summary="task request (answering): what is X?",
            payload={"event_id": 71, "phase": "answering", "detail": "what is X?"},
        )
        assert self._created_ticket(signal).kind == Ticket.Kind.FEATURE


class TestFailLoudOnUnhandledZone(TestCase):
    def test_unhandled_zone_records_persist_error(self) -> None:
        # An agent zone that is neither handled nor persisted-at-source is a
        # DROPPED dispatch — it must surface in errors (action_needed), not a
        # silent logger.debug.
        action = DispatchAction(kind="agent", zone="t3:never-registered", detail="?", payload={"url": "x"})
        errors: dict[str, str] = {}
        created = persist_agent_actions([action], errors=errors)
        assert created == []
        assert errors["persist:t3:never-registered"]

    def test_handled_zone_records_no_error(self) -> None:
        # Anti-vacuity: a genuinely-handled zone must NOT record a spurious error.
        signal = ScanSignal(kind="my_pr.failed", summary="x", payload={"pr_url": "https://x/pr/1", "head_sha": "s1"})
        errors: dict[str, str] = {}
        persist_agent_actions(_agent_actions(signal), errors=errors)
        assert errors == {}

    def test_pending_task_reemission_is_a_silent_no_op(self) -> None:
        # A pending_task re-emission (carrying task_id) of a persisted-at-source
        # zone is a deliberate no-op — no row, no error.
        action = DispatchAction(
            kind="agent", zone="t3:coder", detail="pending", payload={"task_id": 99, "phase": "coding"}
        )
        errors: dict[str, str] = {}
        created = persist_agent_actions([action], errors=errors)
        assert created == []
        assert errors == {}


class TestFullDispatchPersistWire(TestCase):
    def test_every_revived_zone_yields_exactly_one_task(self) -> None:
        """One end-to-end sweep: each revived zone's signal yields exactly one Task."""
        _author_row_keyed_on("https://w/pr/1")
        signals = [
            ScanSignal(
                kind="my_pr.failed",
                summary="x",
                payload={"pr_url": "https://w/pr/1", "head_sha": "a" * 40, "overlay": "o"},
            ),
            ScanSignal(
                kind="red_card.signal",
                summary="x",
                payload={"row_id": 300, "signal_kind": "red_circle", "overlay": "o"},
            ),
            ScanSignal(
                kind="skill_drift_detected", summary="x", payload={"repo": "/r", "file_path": "f.md", "overlay": "o"}
            ),
            ScanSignal(
                kind="incoming_event.task_needed",
                summary="x",
                payload={"event_id": 400, "phase": "answering", "detail": "q"},
            ),
        ]
        actions = [a for s in signals for a in dispatch([s]) if a.kind == "agent"]
        with patch("teatree.loop.fix_dispatch._live_head", return_value="a" * 40):
            created = persist_agent_actions(actions)
        assert len(created) == len(signals), f"expected one task per revived zone, got {[t.phase for t in created]}"


class TestFixDispatchRereadsTheLiveHead(TestCase):
    """A fix dispatch re-reads the PR head first; a moved head settles the attempt and mints nothing."""

    _PR = "https://github.com/acme/repo/pull/301"
    _SCANNED = "a" * 40

    def _persist(self, *, live_head: str, fix_kind: str = RedMrFixAttempt.Kind.CI_RED) -> list[Task]:
        planned_ticket(issue_url=self._PR, overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        signal = ScanSignal(
            kind="my_pr.conflicted" if fix_kind == RedMrFixAttempt.Kind.MERGE_CONFLICT else "my_pr.failed",
            summary="PR needs a fix",
            payload={"pr_url": self._PR, "head_sha": self._SCANNED, "fix_kind": fix_kind, "overlay": "acme"},
        )
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.for_ref",
            return_value=SimpleNamespace(live_head_read=lambda: LiveHeadRead.of(live_head)),
        ):
            return persist_agent_actions(_agent_actions(signal))

    def test_a_moved_head_mints_no_task_and_spends_no_attempt(self) -> None:
        created = self._persist(live_head="b" * 40)
        assert created == []
        assert not Task.objects.filter(ticket__issue_url=self._PR).exists()
        assert not RedMrFixAttempt.objects.filter(pr_url=self._PR, head_sha=self._SCANNED).exists()

    def test_an_unmoved_head_mints_the_fix_task(self) -> None:
        assert [task.phase for task in self._persist(live_head=self._SCANNED)] == ["debugging"]

    def test_an_unreadable_head_defers_the_fix_and_spends_no_attempt(self) -> None:
        assert self._persist(live_head="") == []
        assert not RedMrFixAttempt.objects.filter(pr_url=self._PR).exists()

    def test_the_conflict_fix_carries_the_fixer_brief(self) -> None:
        (task,) = self._persist(live_head=self._SCANNED, fix_kind=RedMrFixAttempt.Kind.MERGE_CONFLICT)
        assert f"verified at {self._SCANNED}" in task.execution_reason
        assert TRUST_THE_CODE_CLAUSE in task.execution_reason
        assert "MERGING the target branch" in task.execution_reason


class TestEveryFixKindHasAScheduledRemedy(TestCase):
    """``FIX_REASON_BY_KIND`` ↔ ``RedMrFixAttempt.Kind`` parity.

    ``_handle_debug`` indexes the table with the payload's resolved fix kind, which
    ``fix_kind_of`` guarantees is one of the ledger's kinds — so a kind added to the
    ledger without a remedy here is a ``KeyError`` at persist time, on the dispatch
    path, where it surfaces as a dropped fix rather than a failure.
    """

    def test_the_remedy_table_covers_exactly_the_ledger_kinds(self) -> None:
        assert set(FIX_REASON_BY_KIND) == set(RedMrFixAttempt.Kind.values)

    def test_every_remedy_names_the_merge_request_it_is_scheduled_for(self) -> None:
        # Each reason is formatted with ``pr_url``; one that drops the placeholder
        # would schedule a task naming no merge request.
        assert all("{pr_url}" in reason for reason in FIX_REASON_BY_KIND.values())


class TestReviewFindingsFixReasonFollowsThePosture(TestCase):
    def _reason(
        self,
        *,
        permitted: bool | None,
        pr_id: int,
        own_mr_replies: bool = False,
        signal_kind: str = "my_pr.findings_to_fix",
        fix_kind: str = RedMrFixAttempt.Kind.REVIEW_FINDINGS,
    ) -> str:
        pr_url = f"https://gitlab.com/group/repo/-/merge_requests/{pr_id}"
        planned_ticket(issue_url=pr_url, overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        if permitted is True:
            seed_permitting_posture()
        elif own_mr_replies:
            seed_away_posture("own_mr_replies")
        elif permitted is False:
            seed_forbidding_posture()
        signal = ScanSignal(
            kind=signal_kind,
            summary="Review findings need a fix",
            payload={
                "pr_url": pr_url,
                "head_sha": f"{pr_id:040d}",
                "fix_kind": fix_kind,
                "overlay": "acme",
            },
        )
        with patch("teatree.loop.fix_dispatch._live_head", return_value=f"{pr_id:040d}"):
            created = persist_agent_actions(_agent_actions(signal))
        assert len(created) == 1
        assert created[0].phase == "debugging"
        return created[0].execution_reason

    def test_a_permitting_posture_asks_for_thread_answers_one_push_and_resolution(self) -> None:
        reason = self._reason(permitted=True, pr_id=201)
        assert "https://gitlab.com/group/repo/-/merge_requests/201" in reason
        assert "Never answer a finding on our own MR with another comment" not in reason
        assert "push once" in reason
        assert "Fixed in <short sha>." in reason
        assert " and resolve it" in reason
        assert "t3 review reply-to-discussion" in reason
        assert "t3 review resolve-discussion" in reason
        assert "answer questions and push-backs in their own thread" in reason
        assert "if either refuses, post nothing by another route" in reason
        assert "recorded findings and merge-critic items are not" in reason
        expected = (
            "Skip any thread whose latest reply is already ours",
            "reply only after the push has landed",
            "Answer, reply and resolve only via",
        )
        assert not [text for text in expected if text not in reason]
        assert "top-level comment" in reason
        assert "change reviewers" in reason

    def test_afk_allowing_own_mr_replies_asks_for_thread_answers(self) -> None:
        reason = self._reason(permitted=None, pr_id=209, own_mr_replies=True)

        assert "t3 review reply-to-discussion" in reason
        assert "Never answer a finding on our own MR with another comment" not in reason

    def test_a_forbidding_posture_says_fix_and_push_only(self) -> None:
        reason = self._reason(permitted=False, pr_id=202)
        assert "IMPLEMENT" in reason
        assert "push once" in reason
        assert "Never reply to or resolve a thread" in reason
        assert "answer questions" not in reason
        assert "reply-to-discussion" not in reason
        assert "resolve-discussion" not in reason
        assert "Fixed in" not in reason
        assert "Never answer a finding on our own MR with another comment" in reason
        assert "Escalate only if the fix cannot proceed" in reason

    def test_an_unresolvable_posture_says_fix_and_push_only(self) -> None:
        ModeOverride.objects.all().delete()
        Mode.objects.all().delete()
        assert owner_voice_permitted() is False
        assert colleague_action_allowed("review_request_post") is True
        reason = self._reason(permitted=None, pr_id=203)
        assert "push once" in reason
        assert "Never reply to or resolve a thread" in reason
        assert "reply-to-discussion" not in reason

    def test_review_findings_re_read_the_branch_before_acting_whatever_the_posture(self) -> None:
        for pr_id, permitted in ((209, True), (210, False)):
            reason = self._reason(permitted=permitted, pr_id=pr_id)
            assert reason.count(REREAD_FIRST_CLAUSE) == 1

    def test_the_other_fix_kinds_carry_no_re_read_clause(self) -> None:
        for pr_id, signal_kind, fix_kind in (
            (211, "my_pr.failed", RedMrFixAttempt.Kind.CI_RED),
            (212, "my_pr.conflicted", RedMrFixAttempt.Kind.MERGE_CONFLICT),
        ):
            reason = self._reason(permitted=False, pr_id=pr_id, signal_kind=signal_kind, fix_kind=fix_kind)
            assert REREAD_FIRST_CLAUSE not in reason

    def test_other_fix_kinds_keep_their_remedy_under_a_permitting_posture(self) -> None:
        for pr_id, signal_kind, fix_kind in (
            (204, "my_pr.failed", RedMrFixAttempt.Kind.CI_RED),
            (205, "my_pr.conflicted", RedMrFixAttempt.Kind.MERGE_CONFLICT),
        ):
            reason = self._reason(permitted=True, pr_id=pr_id, signal_kind=signal_kind, fix_kind=fix_kind)
            pr_url = f"https://gitlab.com/group/repo/-/merge_requests/{pr_id}"
            assert FIX_REASON_BY_KIND[fix_kind].format(pr_url=pr_url) in reason

    def test_posture_is_not_read_when_role_or_open_work_blocks_debugging(self) -> None:
        for pr_id, role, open_work in (
            (206, Ticket.Role.REVIEWER, False),
            (207, Ticket.Role.AUTHOR, True),
        ):
            pr_url = f"https://gitlab.com/group/repo/-/merge_requests/{pr_id}"
            ticket = planned_ticket(issue_url=pr_url, overlay="acme", role=role, state=Ticket.State.PLAN_RECORDED)
            if open_work:
                ticket.schedule_implementing("debugging", reason="existing work")
            signal = ScanSignal(
                kind="my_pr.findings_to_fix",
                summary="Review findings need a fix",
                payload={
                    "pr_url": pr_url,
                    "head_sha": f"{pr_id:040d}",
                    "fix_kind": "review_findings",
                    "overlay": "acme",
                },
            )
            with patch("teatree.loop.fix_dispatch.colleague_action_allowed") as read_posture:
                created = persist_agent_actions(_agent_actions(signal))
            assert created == []
            read_posture.assert_not_called()

    def test_posture_read_failure_rolls_back_the_fix_claim(self) -> None:
        pr_url = "https://gitlab.com/group/repo/-/merge_requests/208"
        planned_ticket(issue_url=pr_url, overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        signal = ScanSignal(
            kind="my_pr.findings_to_fix",
            summary="Review findings need a fix",
            payload={"pr_url": pr_url, "head_sha": f"{208:040d}", "fix_kind": "review_findings", "overlay": "acme"},
        )
        errors: dict[str, str] = {}
        with (
            patch("teatree.loop.fix_dispatch._live_head", return_value=f"{208:040d}"),
            patch("teatree.loop.fix_dispatch.colleague_action_allowed", side_effect=RuntimeError("posture unreadable")),
        ):
            created = persist_agent_actions(_agent_actions(signal), errors=errors)
        assert created == []
        assert not RedMrFixAttempt.objects.filter(pr_url=pr_url).exists()
        assert "posture unreadable" in errors["persist:t3:debug"]
