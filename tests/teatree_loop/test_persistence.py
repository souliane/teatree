"""Tick → DB persistence: kind=agent actions become Ticket + Task rows."""

import os
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState, ReviewState
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.review_state import ADMITTED_HEAD_KEY
from teatree.core.models import (
    BroadcastObservation,
    ConfigSetting,
    DeferredQuestion,
    ImplementedIssueMarker,
    ReviewAssignment,
    ScannedBroadcast,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.plan_decision import plan_missing_refusal
from teatree.deployment_mode import AUTO_TICKETS_SETTING
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence import persist_agent_actions
from tests._pr_open_state_stub import pr_open_state
from tests.factories import ImplementedIssueMarkerFactory
from tests.teatree_loop._review_fixture import complete_review_task


class TestPersistReviewer(TestCase):
    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def _action(
        self,
        *,
        url: str = "https://example.com/owner/repo/pull/42",
        head_sha: str = "abc123",
        overlay: str = "acme",
    ) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review needed: {url}",
            payload={"url": url, "head_sha": head_sha, "previous_sha": "", "overlay": overlay},
        )

    def test_an_ask_this_instance_opens_no_ticket_for_is_not_offered_again(self) -> None:
        url = "https://example.com/owner/repo/pull/43"
        ask = ReviewAssignment.objects.create(
            overlay="acme",
            mr_url=url,
            user_id="U_OWNER",
            channel="C_REVIEW",
            slack_ts="1700000000.000100",
            trigger=ReviewAssignment.Trigger.MENTION,
            mention_dispatch=ReviewAssignment.MentionDispatch.PENDING,
        )
        receipt = {"review_assignment_id": ask.pk, "review_assignment_ts": ask.slack_ts}
        action = DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review request: {url}",
            payload={"url": url, "mr_url": url, "overlay": "acme", **receipt},
        )

        with patch.dict(os.environ, {AUTO_TICKETS_SETTING: "none"}):
            assert persist_agent_actions([action]) == []

        ask.refresh_from_db()
        assert ask.mention_dispatch == ReviewAssignment.MentionDispatch.COVERED
        assert not Ticket.objects.filter(issue_url=url).exists()

    def test_creates_reviewer_ticket_and_reviewing_task(self) -> None:
        created = persist_agent_actions([self._action()])

        assert len(created) == 1
        task = created[0]
        assert task.phase == "reviewing"
        # reviewing is loop-dispatched → in-session (subscription-covered).
        ticket = task.ticket
        assert ticket.role == Ticket.Role.REVIEWER
        assert ticket.issue_url == "https://example.com/owner/repo/pull/42"
        assert ticket.overlay == "acme"
        extra = dict(ticket.extra)
        assert extra.pop("review_slot_day")
        assert extra == {
            "reviewed_sha": "abc123",
            "review_window_after_attempt": 0,
            "review_origin": "automatic",
            ADMITTED_HEAD_KEY: "abc123",
        }

    def _renovate_action(self, url: str, *, head_sha: str = "abc123") -> DispatchAction:
        raw = {"source_branch": "renovate/base-images", "author": {"username": "group_1_bot_abc", "bot": True}}
        action = self._action(url=url, head_sha=head_sha)
        return DispatchAction(action.kind, action.zone, action.detail, {**action.payload, "raw": raw})

    def test_a_renovate_merge_request_gets_no_reviewer_ticket_and_no_review(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        url = "https://example.com/owner/repo/pull/43"

        assert persist_agent_actions([self._renovate_action(url)]) == []

        assert not Ticket.objects.filter(issue_url=url).exists()
        assert not Task.objects.exists()

    def test_the_same_merge_request_is_reviewed_while_no_renovate_login_is_configured(self) -> None:
        [task] = persist_agent_actions([self._renovate_action("https://example.com/owner/repo/pull/45")])

        assert (task.phase, task.ticket.role) == ("reviewing", Ticket.Role.REVIEWER)

    def test_a_settled_reviewer_ticket_of_a_renovate_merge_request_is_left_as_it_is_at_a_new_head(self) -> None:
        url = "https://example.com/owner/repo/pull/44"
        task = persist_agent_actions([self._action(url=url)])[0]
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        before = Ticket.objects.get(issue_url=url)
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])

        assert persist_agent_actions([self._renovate_action(url, head_sha="def456")]) == []

        after = Ticket.objects.get(issue_url=url)
        assert (after.role, after.state, after.extra) == (before.role, before.state, before.extra)
        assert Task.objects.count() == 1

    def test_a_declined_new_head_keeps_the_markers_the_head_scanner_watches(self) -> None:
        url = "https://example.com/owner/repo/pull/42"
        task = persist_agent_actions([self._action(url=url)])[0]
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        ticket = Ticket.objects.get(issue_url=url)
        ticket.merge_extra(set_keys={"discharged_sha": "abc123", "last_review_state": "approved"})
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)

        assert persist_agent_actions([self._action(url=url, head_sha="def456")]) == []

        extra = Ticket.objects.get(issue_url=url).extra
        assert extra["discharged_sha"] == "abc123"
        assert extra["last_review_state"] == "approved"
        assert extra["reviewed_sha"] == "abc123"

    def test_a_declined_new_head_keeps_the_older_marker_pair_and_a_new_ticket_keeps_no_head(self) -> None:
        url = "https://example.com/owner/repo/pull/43"
        Ticket.objects.create(
            issue_url=url,
            overlay="acme",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "old111", "last_review_state": "approved"},
        )
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)

        assert persist_agent_actions([self._action(url=url, head_sha="new222")]) == []
        assert persist_agent_actions([self._action(url="https://example.com/owner/repo/pull/44")]) == []

        kept = Ticket.objects.get(issue_url=url).extra
        assert kept["reviewed_sha"] == "old111"
        assert kept["last_review_state"] == "approved"
        assert "reviewed_sha" not in Ticket.objects.get(issue_url="https://example.com/owner/repo/pull/44").extra

    def test_is_idempotent_within_one_call(self) -> None:
        action = self._action()
        created = persist_agent_actions([action, action])
        # Both actions point to the same URL+SHA → one Ticket, one Task.
        assert len(created) == 1
        assert Ticket.objects.filter(issue_url=action.payload["url"]).count() == 1
        assert Task.objects.filter(ticket__issue_url=action.payload["url"]).count() == 1

    def test_is_idempotent_across_calls(self) -> None:
        action = self._action()
        persist_agent_actions([action])
        second = persist_agent_actions([action])
        # Open reviewing task already exists → no new Task created.
        assert second == []
        assert Task.objects.filter(ticket__issue_url=action.payload["url"]).count() == 1

    def test_links_the_reviewer_task_back_to_its_broadcast_row(self) -> None:
        """The broadcast ledger learns which task covers it, closing its emission gate."""
        row = ScannedBroadcast.record(
            BroadcastObservation(
                channel="C0DEMOCHAN1",
                slack_ts="1779201000.000100",
                mr_urls=["https://example.com/owner/repo/pull/42"],
                classification=ScannedBroadcast.Classification.PENDING,
            )
        )
        assert row is not None
        action = self._action()
        action.payload["broadcast_id"] = row.pk

        created = persist_agent_actions([action])

        row.refresh_from_db()
        assert row.reviewer_task_id == str(created[0].pk)
        assert row.awaiting_reviewer_dispatch is False

    def test_links_an_already_open_reviewer_task_back_to_its_broadcast_row(self) -> None:
        """A re-emitted broadcast whose review is already in flight still converges."""
        action = self._action()
        first = persist_agent_actions([action])
        row = ScannedBroadcast.record(
            BroadcastObservation(
                channel="C0DEMOCHAN1",
                slack_ts="1779201499.123456",
                mr_urls=["https://example.com/owner/repo/pull/42"],
                classification=ScannedBroadcast.Classification.PENDING,
            )
        )
        assert row is not None
        action.payload["broadcast_id"] = row.pk

        assert persist_agent_actions([action]) == []

        row.refresh_from_db()
        assert row.reviewer_task_id == str(first[0].pk)

    def test_updates_reviewed_sha_when_author_pushes(self) -> None:
        first = self._action(head_sha="abc123")
        persist_agent_actions([first])
        # Author pushed new commits; complete the prior task so a new one can be scheduled.
        Task.objects.filter(ticket__issue_url=first.payload["url"]).update(status="completed")
        second = self._action(head_sha="def456")
        created = persist_agent_actions([second])

        assert len(created) == 1
        ticket = Ticket.objects.get(issue_url=first.payload["url"])
        assert ticket.extra["reviewed_sha"] == "def456"

    def test_skips_reenqueue_when_already_approved_at_same_sha(self) -> None:
        """Skip re-enqueue when an MR was already reviewed+approved out-of-band.

        A merge request may be approved without a loop reviewing Task.
        The forge approval is recorded on the reviewer ticket as
        ``last_review_state=APPROVED`` + ``reviewed_sha=<head>``. With no
        *open* reviewing Task, the old dedup (open-task-only) re-created a
        review Task every tick. When the
        recorded approval matches the current head SHA, the scan is a
        no-op.
        """
        url = "https://example.com/owner/repo/pull/77"
        Ticket.objects.create(
            issue_url=url,
            overlay="acme",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "sha-approved", "last_review_state": ReviewState.APPROVED.value},
        )

        result = persist_agent_actions([self._action(url=url, head_sha="sha-approved")])

        assert result == []
        assert Task.objects.filter(ticket__issue_url=url, phase="reviewing").count() == 0

    def test_reenqueues_when_approved_but_head_sha_moved(self) -> None:
        """A recorded approval is stale once the author pushes new commits — review the new SHA.

        No false-negative dedup: the recorded APPROVED belonged to the
        old SHA, so the new revision must still be reviewed.
        """
        url = "https://example.com/owner/repo/pull/78"
        Ticket.objects.create(
            issue_url=url,
            overlay="acme",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "old-sha", "last_review_state": ReviewState.APPROVED.value},
        )

        created = persist_agent_actions([self._action(url=url, head_sha="new-sha")])

        assert len(created) == 1
        assert created[0].phase == "reviewing"

    def test_reenqueues_when_head_sha_blank_despite_recorded_approval(self) -> None:
        """An empty head SHA cannot confirm approval parity — fail open, still review.

        A recorded ``last_review_state=APPROVED`` is only a valid dedup
        signal when it can be tied to the *current* head SHA. When the
        scanner yields a blank ``head_sha`` (parity cannot be confirmed),
        ``review_discharged_at`` returns False — the review must NOT
        be silently suppressed. Covers persistence.py:149 (the
        ``if not head_sha: return False`` fail-open guard).
        """
        url = "https://example.com/owner/repo/pull/79"
        Ticket.objects.create(
            issue_url=url,
            overlay="acme",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "sha-approved", "last_review_state": ReviewState.APPROVED.value},
        )

        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.for_ref",
            return_value=SimpleNamespace(live_head_read=lambda: LiveHeadRead.of("b" * 40)),
        ):
            created = persist_agent_actions([self._action(url=url, head_sha="")])

        assert len(created) == 1
        assert created[0].phase == "reviewing"

    def test_skips_action_without_url(self) -> None:
        action = DispatchAction(kind="agent", zone="t3:reviewer", detail="no url", payload={})
        assert persist_agent_actions([action]) == []
        assert Ticket.objects.count() == 0

    def test_does_not_promote_author_ticket_to_reviewer(self) -> None:
        url = "https://example.com/owner/repo/pull/42"
        Ticket.objects.create(issue_url=url, overlay="acme", role=Ticket.Role.AUTHOR)
        result = persist_agent_actions([self._action(url=url)])

        assert result == []  # Existing author ticket is not converted.
        assert Ticket.objects.get(issue_url=url).role == Ticket.Role.AUTHOR

    def test_no_action_disposition_stops_infinite_requeue_at_same_head(self) -> None:
        """#1077 liveness: a concluded no-action review is not re-dispatched at head.

        A dependency-bot MR with no postable/approvable action: the
        reviewer concludes via ``mark_review_no_action``. The scanner keeps
        emitting the same ``t3:reviewer`` action every tick (the MR has no
        forge reviewer assignment so the orphan sweep can never fire). With
        the fix, a subsequent ``_handle_reviewer`` at the SAME head SHA
        returns None (no re-dispatch), the reviewing Task is terminal, and
        ``last_review_state`` is the non-approved outcome.

        Anti-vacuity: pre-#1077 there is no ``mark_review_no_action``
        transition (``_handle_reviewer`` only suppresses on APPROVED), so
        this disposition cannot be recorded and the second call re-creates
        a reviewing Task — RED.
        """
        url = "https://gitlab/x/-/merge_requests/1077a"
        first = persist_agent_actions([self._action(url=url, head_sha="sha1")])
        assert len(first) == 1

        ticket = Ticket.objects.get(issue_url=url)
        ticket.mark_review_no_action()
        ticket.save()
        ticket.refresh_from_db()

        assert ticket.extra["last_review_state"] == "reviewed_no_action"
        assert ticket.extra["last_review_state"] != "approved"
        assert not Task.objects.filter(
            ticket=ticket,
            phase="reviewing",
            status__in=(Task.Status.PENDING, Task.Status.CLAIMED),
        ).exists()

        # Same url + same head SHA on the next tick → NO re-dispatch.
        second = persist_agent_actions([self._action(url=url, head_sha="sha1")])
        assert second == []
        assert (
            Task.objects.filter(
                ticket=ticket,
                phase="reviewing",
                status__in=(Task.Status.PENDING, Task.Status.CLAIMED),
            ).count()
            == 0
        )

    def test_no_action_disposition_does_not_lose_obligation_on_new_head(self) -> None:
        """#1077 no-lost-obligation: a head-SHA move re-schedules the review.

        After a no-action disposition at SHA1, the author pushes SHA2. The
        recorded ``reviewed_no_action`` belonged to SHA1 — the new revision
        MUST be reviewed again (the SHA-move reset drops the stale
        state), so ``_handle_reviewer`` re-``schedule_external_review``.
        """
        url = "https://gitlab/x/-/merge_requests/1077b"
        persist_agent_actions([self._action(url=url, head_sha="sha1")])
        ticket = Ticket.objects.get(issue_url=url)
        ticket.mark_review_no_action()
        ticket.save()

        created = persist_agent_actions([self._action(url=url, head_sha="sha2")])

        assert len(created) == 1
        assert created[0].phase == "reviewing"


class TestPersistReviewerOnAnUnopenPr(TestCase):
    _URL = "https://example.com/owner/repo/pull/4847"

    def _action(self) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review needed: {self._URL}",
            payload={"url": self._URL, "head_sha": "abc123", "previous_sha": "", "overlay": "acme"},
        )

    def test_an_unreadable_pr_state_mints_nothing_and_unrecords_the_head(self) -> None:
        with pr_open_state(PrOpenState.UNKNOWN):
            assert persist_agent_actions([self._action()]) == []

        ticket = Ticket.objects.get(issue_url=self._URL)
        assert not Task.objects.filter(ticket=ticket).exists()
        assert "reviewed_sha" not in (ticket.extra or {})

    def test_a_merged_pr_mints_nothing_records_no_head_and_retires_the_ticket(self) -> None:
        with pr_open_state(PrOpenState.MERGED):
            assert persist_agent_actions([self._action()]) == []

        ticket = Ticket.objects.get(issue_url=self._URL)
        assert not Task.objects.filter(ticket=ticket).exists()
        assert "reviewed_sha" not in (ticket.extra or {})
        assert ticket.state == Ticket.State.IGNORED


class TestPersistOrchestrator(TestCase):
    def _action(
        self,
        *,
        issue_url: str = "https://example.com/owner/repo/issues/99",
        overlay: str = "acme",
        auto_start: bool = True,
    ) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:orchestrator",
            detail="Auto-start assigned issue",
            payload={"issue_url": issue_url, "auto_start": auto_start, "overlay": overlay},
        )

    def test_creates_author_ticket_and_planning_task(self) -> None:
        """Intake schedules PLANNING. Scheduling coding here fails the plan gate forever."""
        created = persist_agent_actions([self._action()])

        assert len(created) == 1
        task = created[0]
        assert task.phase == "planning"
        ticket = task.ticket
        assert ticket.role == Ticket.Role.AUTHOR
        assert ticket.issue_url == "https://example.com/owner/repo/issues/99"
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_the_only_open_session_is_the_planning_tasks_own(self) -> None:
        task = persist_agent_actions([self._action()])[0]

        open_sessions = Session.objects.filter(ticket=task.ticket, ended_at__isnull=True)
        assert list(open_sessions.values_list("pk", flat=True)) == [task.session_id]

    def test_a_nit_issue_stamps_its_ticket_for_review_and_admission(self) -> None:
        action = self._action()
        action.payload["raw"] = {"labels": [{"name": "nit"}, {"name": "backend"}]}

        created = persist_agent_actions([action])

        assert created[0].ticket.extra["nit_follow_up"] is True

    def test_the_scheduled_task_is_not_refused_by_the_plan_gate(self) -> None:
        """The acceptance criterion, stated as the gate itself rather than as the phase name."""
        task = persist_agent_actions([self._action()])[0]

        assert plan_missing_refusal(task.ticket, phase=task.phase) is None

    def test_links_claimed_marker_to_ticket_and_moves_it_to_ticket_created(self) -> None:
        """The dispatch handler is the intended writer of ``TICKET_CREATED`` (previously unwritten)."""
        url = "https://example.com/owner/repo/issues/77"
        marker = ImplementedIssueMarkerFactory(overlay="acme", issue_url=url)
        assert marker.state == ImplementedIssueMarker.State.DISPATCHED

        created = persist_agent_actions([self._action(issue_url=url)])

        assert len(created) == 1
        ticket = created[0].ticket
        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.TICKET_CREATED
        assert marker.ticket_id == ticket.pk

    def test_completed_marker_is_not_resurrected_on_reruns(self) -> None:
        """A terminal marker must never be dragged back into the in-flight budget."""
        url = "https://example.com/owner/repo/issues/78"
        marker = ImplementedIssueMarkerFactory(overlay="acme", issue_url=url, completed=True)

        persist_agent_actions([self._action(issue_url=url)])

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.COMPLETED

    def test_skips_when_auto_start_is_false(self) -> None:
        result = persist_agent_actions([self._action(auto_start=False)])
        assert result == []
        assert Ticket.objects.count() == 0

    def test_skips_pending_task_signal_without_issue_url(self) -> None:
        # pending_task signals also dispatch to t3:orchestrator but the Task already exists.
        action = DispatchAction(
            kind="agent",
            zone="t3:orchestrator",
            detail="pending task",
            payload={"task_id": 42},  # no issue_url, no auto_start
        )
        assert persist_agent_actions([action]) == []

    def test_short_verb_code_task_blocks_duplicate_coding_task(self) -> None:
        """Audit: _has_open_task must match any accepted phase spelling.

        A pre-existing short-verb ``code`` task (the unnormalized spelling
        ``tasks create <id> code`` stores) is an open coding task. Pre-fix,
        ``_has_open_task`` used a raw ``phase="coding"`` filter and missed
        it, so the orchestrator would create a *duplicate* coding task.
        """
        action = self._action()
        first = persist_agent_actions([action])
        assert len(first) == 1
        ticket = first[0].ticket
        # Re-stamp the existing task with the short-verb spelling and
        # reset the ticket so the auto-start path is re-evaluated.
        Task.objects.filter(ticket=ticket).update(phase="code", status=Task.Status.PENDING)
        ticket.state = Ticket.State.NOT_STARTED
        ticket.save()

        again = persist_agent_actions([action])

        assert again == [], (
            "a short-verb 'code' PENDING task did not block a duplicate coding task; _has_open_task compared raw phase"
        )
        assert Task.objects.filter(ticket=ticket).count() == 1


class TestPersistIgnoredKinds(TestCase):
    def test_ignores_non_agent_actions(self) -> None:
        action = DispatchAction(
            kind="statusline",
            zone="in_flight",
            detail="PR open",
            payload={"url": "https://example.com/pr/1"},
        )
        assert persist_agent_actions([action]) == []
        assert Ticket.objects.count() == 0

    def test_ignores_unknown_agent_zone(self) -> None:
        action = DispatchAction(
            kind="agent",
            zone="t3:unknown",
            detail="?",
            payload={"url": "https://example.com/x"},
        )
        assert persist_agent_actions([action]) == []
        assert Ticket.objects.count() == 0


class TestReviewerCacheUpdate(TestCase):
    """Completing the reviewing task on a reviewer ticket records the reviewed SHA + state on the ticket."""

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def test_mark_reviewed_externally_writes_scanner_cache(self) -> None:
        action = DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail="Review",
            payload={"url": "https://github.com/example/repo/pull/7", "head_sha": "a" * 40, "overlay": "acme"},
        )
        created = persist_agent_actions([action])
        assert len(created) == 1
        task = created[0]
        from tests.teatree_core.conftest import record_review_context_for_test

        record_review_context_for_test(task.ticket)
        complete_review_task(task)

        # The discharge lands on its own key, never on ``last_review_state`` — that one is
        # the scanner's cache of what the FORGE reported, and it is overwritten with the
        # live value every scan.
        ticket = Ticket.objects.get(role=Ticket.Role.REVIEWER, issue_url="https://github.com/example/repo/pull/7")
        assert ticket.extra["reviewed_sha"] == "a" * 40
        assert ticket.extra["discharged_sha"] == "a" * 40


class TestCrossOverlayLeak(TestCase):
    """Loop persistence attributes a ticket to its URL owner.

    The loop persistence path must attribute a ticket to the overlay that
    *owns* its URL, not the scanning overlay's tag — otherwise the ticket
    leaks into the wrong overlay's statusline zone and ``Ticket.save()``
    never corrects it (the explicit non-empty overlay disables
    ``_infer_overlay``).
    """

    _URL = "https://gitlab.example.com/team/widgets/-/merge_requests/7"

    def _reviewer_action(self, scan_tag: str) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review needed: {self._URL}",
            payload={"url": self._URL, "head_sha": "deadbee", "previous_sha": "", "overlay": scan_tag},
        )

    def _orchestrator_action(self, scan_tag: str) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:orchestrator",
            detail="Auto-start assigned issue",
            payload={"issue_url": self._URL, "auto_start": True, "overlay": scan_tag},
        )

    def test_reviewer_ticket_attributed_to_url_owner_not_scan_tag(self) -> None:
        # The scanning overlay is "gh"; the URL is owned by "gl".
        with patch(
            "teatree.core.overlay_loader.infer_overlay_for_url",
            return_value="gl",
        ):
            persist_agent_actions([self._reviewer_action(scan_tag="gh")])
        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.overlay == "gl", (
            f"reviewer ticket leaked into the scanning overlay's zone: "
            f"overlay={ticket.overlay!r}, expected 'gl' (the URL owner)"
        )

    def test_orchestrator_ticket_attributed_to_url_owner_not_scan_tag(self) -> None:
        with patch(
            "teatree.core.overlay_loader.infer_overlay_for_url",
            return_value="gl",
        ):
            persist_agent_actions([self._orchestrator_action(scan_tag="gh")])
        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.overlay == "gl"

    def test_falls_back_to_scan_tag_when_inference_inconclusive(self) -> None:
        # No registered overlay owns the URL → inference returns "" →
        # the scan tag is the only signal we have; keep it.
        with patch(
            "teatree.core.overlay_loader.infer_overlay_for_url",
            return_value="",
        ):
            persist_agent_actions([self._reviewer_action(scan_tag="gh")])
        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.overlay == "gh"

    def test_existing_misattributed_row_is_reconciled(self) -> None:
        # A pre-existing row persisted with the wrong (scanning) overlay.
        Ticket.objects.create(
            issue_url=self._URL,
            overlay="gh",
            role=Ticket.Role.REVIEWER,
        )
        with patch(
            "teatree.core.overlay_loader.infer_overlay_for_url",
            return_value="gl",
        ):
            persist_agent_actions([self._reviewer_action(scan_tag="gh")])
        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.overlay == "gl", (
            "an already-persisted cross-overlay-leaked row was not reconciled to its URL owner"
        )

    def test_inconclusive_inference_never_blanks_existing_attribution(self) -> None:
        # Invariant: an empty inference must not wipe a set overlay.
        Ticket.objects.create(
            issue_url=self._URL,
            overlay="gl",
            role=Ticket.Role.REVIEWER,
        )
        with patch(
            "teatree.core.overlay_loader.infer_overlay_for_url",
            return_value="",
        ):
            persist_agent_actions([self._reviewer_action(scan_tag="gh")])
        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.overlay == "gl"


class TestAReviewWithNoRecordedHeadIsNeverMinted(TestCase):
    """The producers re-emit every tick and ``_handle_reviewer`` has no failure memory.

    53 refusals arrived on 53 DISTINCT tasks, so the recurrence was never a retry — it was a
    brand-new task minted each tick. Refusing at the mint seam is what closes that engine;
    refusing only at dispatch would leave a fresh FAILED task on the board every tick.
    """

    _URL = "https://example.com/owner/repo/pull/4225"

    def setUp(self) -> None:
        self.enterContext(
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.for_ref",
                return_value=SimpleNamespace(live_head_read=lambda: LiveHeadRead.of("")),
            )
        )

    def _action(self) -> DispatchAction:
        return DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review needed: {self._URL}",
            payload={"url": self._URL, "head_sha": "", "previous_sha": "", "overlay": "acme"},
        )

    def test_no_reviewing_task_is_minted_for_a_pull_request_with_no_head(self) -> None:
        assert persist_agent_actions([self._action()]) == []
        assert Task.objects.filter(ticket__issue_url=self._URL).count() == 0

    def test_the_reviewer_ticket_survives_so_a_later_head_still_mints(self) -> None:
        persist_agent_actions([self._action()])

        ticket = Ticket.objects.get(issue_url=self._URL)
        assert ticket.role == Ticket.Role.REVIEWER

    def test_a_second_emission_mints_no_second_task(self) -> None:
        persist_agent_actions([self._action()])
        persist_agent_actions([self._action()])

        assert Task.objects.filter(ticket__issue_url=self._URL).count() == 0

    def test_unreadable_forge_on_an_open_pull_request_mints_nothing_and_warns_on_both_emissions(self) -> None:
        with (
            pr_open_state(PrOpenState.OPEN),
            self.assertLogs("teatree.loop.persistence_reviewer", level="WARNING") as logs,
        ):
            persist_agent_actions([self._action()])
            persist_agent_actions([self._action()])

        assert DeferredQuestion.objects.count() == 0
        assert Task.objects.filter(ticket__issue_url=self._URL).count() == 0
        assert [line for line in logs.output if "forge head unreadable" in line] == logs.output
        assert len(logs.output) == 2

    def test_a_whitespace_only_head_is_read_from_the_forge_not_stamped(self) -> None:
        action = self._action()
        action.payload["head_sha"] = "   "

        with pr_open_state(PrOpenState.OPEN), self.assertLogs("teatree.loop.persistence_reviewer", level="WARNING"):
            assert persist_agent_actions([action]) == []

        assert "reviewed_sha" not in (Ticket.objects.get(issue_url=self._URL).extra or {})

    def test_missing_action_head_reads_forge_and_mints_review(self) -> None:
        head = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4"
        with (
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.for_ref",
                return_value=SimpleNamespace(live_head_read=lambda: LiveHeadRead.of(head)),
            ),
            pr_open_state(PrOpenState.OPEN),
        ):
            created = persist_agent_actions([self._action()])

        assert len(created) == 1
        assert created[0].phase == "reviewing"
        assert created[0].ticket.extra["reviewed_sha"] == head
        assert DeferredQuestion.objects.count() == 0

    def test_a_later_emission_carrying_the_head_mints_normally(self) -> None:
        persist_agent_actions([self._action()])
        head = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4"

        with pr_open_state(PrOpenState.OPEN):
            created = persist_agent_actions(
                [
                    DispatchAction(
                        kind="agent",
                        zone="t3:reviewer",
                        detail=f"Review needed: {self._URL}",
                        payload={"url": self._URL, "head_sha": head, "previous_sha": "", "overlay": "acme"},
                    )
                ]
            )

        assert len(created) == 1
        assert created[0].phase == "reviewing"
