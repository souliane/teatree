"""The unified intake tick-job builder is gated by the default-OFF triple gate.

``_issue_intake_scanner_for`` returns a scanner ONLY when the loop is opted in for
the overlay AND the in-flight concurrency budget has room; otherwise ``None`` (no
job emitted), so with the default-OFF config the domain slice is empty.

The mini-loop wires it into the live tick and routes the emitted
``issue_intake.admitted`` signal to ``t3:orchestrator`` (maker-side kickoff).
"""

import io
from contextlib import redirect_stdout
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.cli.doctor.checks_admission_pressure import _check_merge_brake
from teatree.config import UserSettings
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_governor import read_merge_signal
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, PrOpenState
from teatree.core.models import ImplementedIssueMarker, PullRequest, SkipObservation, SweepSkipStreak, Task, Ticket
from teatree.loop.dispatch import dispatch
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanner_factories import (
    _issue_disposition_scanner_for,
    _issue_intake_scanner_for,
    _triage_assessor_scanner_for,
)
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loops.issue_implementer.loop import MINI_LOOP
from tests._declared_repos import BOT_ACTIONS, declaring, entry
from tests.factories import ImplementedIssueMarkerFactory, TaskFactory, TicketFactory
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

_PATCH_TARGET = "teatree.loop.scanner_factories._effective_settings_for_overlay"


@pytest.fixture(autouse=True)
def _measured_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 3)
    monkeypatch.setattr("teatree.core.admission_governor.recorded_count", lambda: 3)
    monkeypatch.setattr(
        "teatree.core.agent_admission.read_capacity",
        lambda running: Decision(3, "measured fixture", 3, hold=False, inputs={}),
    )


@pytest.fixture(autouse=True)
def _alice_is_the_configured_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.overlay_repos.declared_identities_for_url", lambda _url: ("alice",))


@pytest.fixture
def one_measured_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 1)
    monkeypatch.setattr("teatree.core.admission_governor.recorded_count", lambda: 1)


def _backend(name: str = "acme", overlay: object = None, exclude_labels: tuple[str, ...] = ()) -> OverlayBackends:
    host = MagicMock(spec=CodeHostBackend, forge="gitlab")
    return OverlayBackends(
        name=name,
        hosts=(host,),
        messaging=None,
        ready_labels=(),
        exclude_labels=exclude_labels,
        identities=("alice",),
        overlay=overlay,
    )


def _overlay_with_repos(*, followup: list[str], merge_candidates: list[str] | None = None) -> MagicMock:
    """A minimal overlay stub exposing the repo-slug hooks the factory resolves."""
    overlay = MagicMock()
    overlay.get_followup_repos.return_value = followup
    overlay.merge_candidate_repo_slugs.return_value = merge_candidates or []
    return overlay


def _authored_host(*urls: str, author: str = "alice") -> CodeHostBackend:
    """A host whose author-scoped issue query returns *urls*, all authored by *author*."""
    host = MagicMock(spec=CodeHostBackend)
    host.current_user.return_value = "alice"
    host.list_assigned_issues.return_value = [
        {
            "web_url": url,
            "title": f"do {url}",
            "labels": [],
            "state": "open",
            "user": {"login": author},
            "assignees": [{"username": "alice"}],
        }
        for url in urls
    ]
    host.list_my_prs.return_value = []
    host.list_my_merged_prs.return_value = []
    return host


def _backend_with_host(host: CodeHostBackend, name: str = "acme") -> OverlayBackends:
    return OverlayBackends(name=name, hosts=(host,), messaging=None, ready_labels=(), identities=("alice",))


def _settings(**overrides: object) -> UserSettings:
    return UserSettings(**overrides)


def _enabled(**overrides: object) -> UserSettings:
    """The loop with one trusted author — the baseline posture."""
    return _settings(user_identity_aliases=["alice"], **overrides)


@pytest.mark.usefixtures("one_measured_seat")
class IssueIntakeGateTests(TestCase):
    def test_enabled_with_budget_builds_scanner(self) -> None:
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.max_concurrent == 1
        assert scanner.factory_identities == ("alice",)
        assert scanner.overlay_name == "acme"
        assert scanner.identities == ("alice",)

    def test_owned_repo_slugs_are_resolved_from_the_overlay(self) -> None:
        """The builder scopes intake to the overlay's own repos — the cross-repo firehose fix."""
        overlay = _overlay_with_repos(followup=["souliane/teatree"], merge_candidates=["souliane/teatree-e2e"])
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend(overlay=overlay))
        assert isinstance(scanner, IssueIntakeScanner)
        assert set(scanner.repo_slugs) == {"souliane/teatree", "souliane/teatree-e2e"}

    def test_intake_triage_and_disposition_each_keep_their_own_scope(self) -> None:
        overlay = _overlay_with_repos(followup=["o/app"], merge_candidates=["o/app-e2e"])
        backend = _backend(name="t3-teatree", overlay=overlay)
        intake = _issue_intake_scanner_for(backend)
        with declaring([entry("app", "o/app", actions=list(BOT_ACTIONS))]):
            triage = _triage_assessor_scanner_for(backend)
        with patch("teatree.loop.scanner_factories._core_checkout_slug", return_value="o/core"):
            disposition = _issue_disposition_scanner_for(backend)
        assert isinstance(intake, IssueIntakeScanner)
        assert intake.repo_slugs == ("o/app-e2e", "o/app")
        assert triage is not None
        assert triage.repo_slugs == ("o/app",)
        assert disposition is not None
        assert disposition.repo_slugs == ("o/core",)

    def test_overlay_exclude_labels_reach_the_scanner(self) -> None:
        """The field was plumbed onto the backend and read by nobody on this path."""
        backend = _backend(exclude_labels=("interactive-implementation", "on-hold"))
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(backend)
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.exclude_labels == ("interactive-implementation", "on-hold")

    def test_an_overlay_with_no_exclude_labels_leaves_the_policy_empty(self) -> None:
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.exclude_labels == ()

    def test_no_overlay_leaves_repo_slugs_empty(self) -> None:
        """A backend with no overlay keeps intake unscoped (back-compat, no crash)."""
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.repo_slugs == ()

    def test_concurrency_at_max_emits_an_observe_only_scanner(self) -> None:
        # Returning None here is what made starvation invisible — the forge was
        # never asked, so an issue that never got a slot was never even seen.
        ImplementedIssueMarkerFactory(overlay="acme")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is False

    def test_full_budget_reports_the_reason_it_claimed_nothing(self) -> None:
        # #3978: a tick that claims nothing because the budget is full used to return
        # None silently, so the loop read enabled, errorless and idle while admitting
        # nothing. The reason must reach the log naming the slots and their holders.
        url = "https://github.com/o/r/issues/900"
        TicketFactory(overlay="acme", issue_url=url, state=Ticket.State.NOT_STARTED)
        ImplementedIssueMarkerFactory(overlay="acme", issue_url=url)
        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
            self.assertLogs("teatree.loop.scanner_factories", level="WARNING") as logs,
        ):
            assert _issue_intake_scanner_for(_backend()).can_claim is False
        reported = "\n".join(logs.output)
        assert "at budget" in reported
        assert "1/1" in reported
        assert url in reported

    def test_budget_with_room_reports_nothing(self) -> None:
        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
            patch("teatree.loop.scanner_factories.logger") as log,
        ):
            assert _issue_intake_scanner_for(_backend()) is not None
        log.warning.assert_not_called()

    def test_full_budget_builds_a_heartbeat_only_scanner(self) -> None:
        # Fleet-safety Stage 2: the per-tick heartbeat must run at a full budget too,
        # or an in-flight claim expires and is stolen mid-dispatch.
        ImplementedIssueMarkerFactory(overlay="acme")  # budget full
        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
        ):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is False

    def test_with_budget_can_claim(self) -> None:
        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
        ):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_orphaned_terminal_ticket_marker_is_reconciled_and_budget_frees(self) -> None:
        """Jam: a dispatched marker whose ticket already merged strands the budget.

        Pre-fix the factory read a full ``in_flight_count`` and returned ``None``
        forever (intake permanently jammed). The tick-time reconcile releases the
        orphan to COMPLETED, so the budget frees and a scanner is built again.
        """
        url = "https://github.com/souliane/teatree/issues/42"
        TicketFactory(overlay="acme", issue_url=url, state=Ticket.State.MERGED)
        ImplementedIssueMarkerFactory(overlay="acme", issue_url=url)  # DISPATCHED, jams budget=1
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert scanner is not None

    def test_a_holder_whose_pr_merged_out_of_band_frees_the_budget(self) -> None:
        """Jam: nothing advanced the row, so the release rule never saw MERGED.

        The row is the only evidence the rule and its alarm read, so asking the forge
        for it before the budget is read is what stops one unadvanced field holding a
        slot AND silencing the alarm about it.
        """
        url = "https://github.com/souliane/teatree/issues/3978"
        ticket = TicketFactory(overlay="acme", issue_url=url, state=Ticket.State.REVIEW_REQUESTED)
        ImplementedIssueMarkerFactory(overlay="acme", issue_url=url, ticket_created=True)
        row = PullRequest.objects.create(
            ticket=ticket,
            overlay="acme",
            url="https://github.com/souliane/teatree/pull/3981",
            repo="souliane/teatree",
            iid="3981",
        )

        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
            patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.MERGED),
        ):
            scanner = _issue_intake_scanner_for(_backend())

        row.refresh_from_db()
        assert row.state == PullRequest.State.MERGED
        assert scanner is not None

    def test_an_unreadable_forge_never_blocks_the_tick(self) -> None:
        url = "https://github.com/souliane/teatree/issues/3979"
        ticket = TicketFactory(overlay="acme", issue_url=url, state=Ticket.State.REVIEW_REQUESTED)
        ImplementedIssueMarkerFactory(overlay="acme", issue_url=url, ticket_created=True)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="acme",
            url="https://github.com/souliane/teatree/pull/3982",
            repo="souliane/teatree",
            iid="3982",
        )

        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
            patch("teatree.backends.loader.pr_open_state", side_effect=RuntimeError("forge down")),
        ):
            assert _issue_intake_scanner_for(_backend()) is not None

    def test_abandoned_marker_does_not_consume_budget(self) -> None:
        ImplementedIssueMarkerFactory(overlay="acme", abandoned=True)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert _issue_intake_scanner_for(_backend()) is not None

    def test_budget_is_overlay_scoped(self) -> None:
        ImplementedIssueMarkerFactory(overlay="other")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert _issue_intake_scanner_for(_backend("acme")) is not None

    def test_hostless_backend_emits_no_scanner(self) -> None:
        backend = OverlayBackends(name="acme", hosts=(), messaging=None, ready_labels=())
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert _issue_intake_scanner_for(backend) is None

    def test_domain_slice_emits_one_scanner_when_enabled(self) -> None:
        with patch(_PATCH_TARGET, return_value=_enabled()):
            jobs = jobs_for_domain(Domain.ISSUE_IMPLEMENTER, _backend())
        assert [job.scanner.name for job in jobs] == ["issue_intake"]
        assert jobs[0].overlay == "acme"


@pytest.mark.usefixtures("one_measured_seat")
class IntakeDeadlockIsBrokenTests(TestCase):
    """The tick ACTS on a deadlocked budget instead of waiting out every grace.

    Observed: 3/3 slots held, ``deadlocked=True``, 64 candidates waiting, 2 claims in
    24 hours. The verdict existed and only a doctor check read it, so the condition was
    detected, reported, and waited out.
    """

    def _stuck(self, number: int, *, hours: float) -> ImplementedIssueMarker:
        """A holder past the settle window but still inside its own release grace."""
        url = f"https://github.com/o/r/issues/{number}"
        ticket = TicketFactory(overlay="acme", issue_url=url, state=Ticket.State.WORK_STARTED)
        marker = ImplementedIssueMarkerFactory(overlay="acme", issue_url=url, ticket_created=True, ticket=ticket)
        ImplementedIssueMarker.objects.filter(pk=marker.pk).update(
            dispatched_at=timezone.now() - timedelta(hours=hours)
        )
        return ImplementedIssueMarker.objects.get(pk=marker.pk)

    def test_the_tick_frees_a_slot_and_claims_again(self) -> None:
        marker = self._stuck(950, hours=0.75)

        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.ABANDONED
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_a_progressing_budget_keeps_every_slot(self) -> None:
        marker = self._stuck(951, hours=0.75)
        TaskFactory(ticket=marker.ticket, status=Task.Status.PENDING)

        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.TICKET_CREATED
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is False


class IssueIntakeMiniLoopTests(TestCase):
    """The mini-loop is the live-tick entry point — enabled→dispatch, disabled→inert."""

    def setUp(self) -> None:
        patcher = patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        FleetClaimStub().install(self)

    def test_mini_loop_identity(self) -> None:
        assert MINI_LOOP.name == "issue_implementer"
        assert MINI_LOOP.off_live_tick is False

    def test_no_backends_is_inert(self) -> None:
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert MINI_LOOP.build_jobs(backends=None) == []

    def test_governor_deferral_names_its_reading_and_summary_gate(self) -> None:
        host = _authored_host("https://github.com/souliane/teatree/issues/101")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend_with_host(host))
        assert scanner is not None
        with (
            self.assertLogs("teatree.loop.scanners.issue_intake", level="INFO") as logs,
            patch(
                "teatree.core.agent_admission.agent_admission_denied_reason",
                return_value="load 30 at/over the 20 watermark on 10 core(s) (container reading)",
            ),
        ):
            assert scanner.scan() == []
        output = "\n".join(logs.output)
        assert "governor DENIED admission: load 30 at/over the 20 watermark on 10 core(s) (container reading)" in output
        assert "held_by=governor" in output

    def test_budget_deferral_names_its_summary_gate(self) -> None:
        host = _authored_host("https://github.com/souliane/teatree/issues/102")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend_with_host(host))
        assert scanner is not None
        with (
            self.assertLogs("teatree.loop.scanners.issue_intake", level="INFO") as logs,
            patch.object(IssueIntakeScanner, "_budget_exhausted", return_value=True),
        ):
            assert scanner.scan() == []
        assert "held_by=budget" in "\n".join(logs.output)

    def test_without_intake_repo_row_claims_both_owned_repos(self) -> None:
        overlay = _overlay_with_repos(followup=["o/app"], merge_candidates=["o/app-e2e"])
        backend = _backend(overlay=overlay)
        host = backend.host
        host.current_user.return_value = "alice"
        host.list_my_prs.return_value = []
        host.list_my_merged_prs.return_value = []
        host.list_assigned_issues.return_value = [
            {
                "web_url": f"https://github.com/o/{repo}/issues/{number}",
                "title": "do it",
                "labels": [],
                "state": "open",
                "user": {"login": "stranger"},
                "assignees": [{"username": "alice"}],
            }
            for repo, number in (("app", 10), ("app-e2e", 11))
        ]
        scanner = _issue_intake_scanner_for(backend)
        assert isinstance(scanner, IssueIntakeScanner)
        with patch.object(IssueIntakeScanner, "_governor_denied", return_value=False):
            signals = scanner.scan()

        assert scanner.repo_slugs == ("o/app-e2e", "o/app")
        assert {signal.payload["url"] for signal in signals} == {
            "https://github.com/o/app/issues/10",
            "https://github.com/o/app-e2e/issues/11",
        }
        assert host.list_assigned_issues.call_args.kwargs["repo_slugs"] == scanner.repo_slugs

    def test_enabled_loop_claims_unlabelled_trusted_issue_and_dispatches_to_orchestrator(self) -> None:
        url = "https://github.com/souliane/teatree/issues/100"
        host = _authored_host(url)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            jobs = MINI_LOOP.build_jobs(backends=[_backend_with_host(host)])
        assert [job.scanner.name for job in jobs] == ["issue_intake"]

        with (
            self.assertLogs("teatree.loop.scanners.issue_intake", level="INFO") as tick_logs,
            patch.object(IssueIntakeScanner, "_governor_denied", return_value=False),
        ):
            signals = [signal for job in jobs for signal in job.scanner.scan()]
        assert "admitted=1 claimed=1 deferred=0" in "\n".join(tick_logs.output)
        claimed = [s for s in signals if s.kind == "issue_intake.admitted"]
        assert [s.payload["url"] for s in claimed] == [url]

        actions = dispatch(claimed)
        agent_zones = [a.zone for a in actions if a.kind == "agent"]
        assert agent_zones == ["t3:orchestrator"]
        assert any(a.kind == "statusline" and a.zone == "action_needed" for a in actions)

    def test_claimed_issue_persists_orchestrator_planning_task(self) -> None:
        """A claimed auto-implement issue must produce the orchestrator dispatch — a real Ticket + planning Task.

        Regression: the scanner claimed the issue (an
        ``ImplementedIssueMarker`` row was written) and ``dispatch`` emitted the
        ``t3:orchestrator`` agent action, but the emitted payload omitted
        ``auto_start`` — so the shared ``_handle_orchestrator`` persistence handler
        (which returns ``None`` unless ``auto_start is True``) silently dropped it.
        No ``Ticket``/``Task`` was ever created and the claim stranded. This asserts
        the WHOLE path scan → dispatch → persist yields the phase Task. That phase is
        ``planning``: the plan gate refuses a coder on an unplanned ticket, so
        a coding Task minted here could only fail.
        """
        url = "https://github.com/souliane/teatree/issues/100"
        host = _authored_host(url)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            jobs = MINI_LOOP.build_jobs(backends=[_backend_with_host(host)])
        signals = [signal for job in jobs for signal in job.scanner.scan()]
        claimed = [s for s in signals if s.kind == "issue_intake.admitted"]

        created = persist_agent_actions(dispatch(claimed))

        assert len(created) == 1
        task = created[0]
        assert task.phase == "planning"
        assert task.ticket.role == Ticket.Role.AUTHOR
        assert task.ticket.issue_url == url

    def test_claimed_issue_dispatch_never_double_dispatches(self) -> None:
        """Re-persisting the same claimed-issue dispatch is a no-op (idempotency)."""
        url = "https://github.com/souliane/teatree/issues/100"
        host = _authored_host(url)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            jobs = MINI_LOOP.build_jobs(backends=[_backend_with_host(host)])
        claimed = [s for job in jobs for s in job.scanner.scan() if s.kind == "issue_intake.admitted"]
        actions = dispatch(claimed)

        first = persist_agent_actions(actions)
        second = persist_agent_actions(actions)

        assert len(first) == 1
        assert second == []
        assert Task.objects.filter(ticket__issue_url=url, phase="planning").count() == 1


class TestMergeStallGatesNewIntake(TestCase):
    """Intake claims nothing new while nothing is landing.

    The constraint that matters is downstream: when every open PR is one the merge
    sweep keeps refusing, another claimed issue cannot help and only deepens the pile.
    The gate reads the sweep's OWN streak rows, so it costs two counts and no forge
    call, and it releases itself the moment one PR starts moving again.
    """

    def _pile_up(self, *, count: int, stuck: int) -> None:
        for i in range(count):
            ticket = TicketFactory(overlay="acme", issue_url=f"https://github.com/o/r/issues/{800 + i}")
            PullRequest.objects.create(
                ticket=ticket,
                overlay="acme",
                url=f"https://github.com/o/r/pull/{800 + i}",
                repo="o/r",
                iid=str(800 + i),
            )
            if i < stuck:
                SweepSkipStreak.objects.create(
                    slug="o/r",
                    pr_id=800 + i,
                    reason="ci red",
                    tick_count=5,
                    overlay="acme",
                )

    def test_a_fully_stuck_pipeline_claims_nothing_new_and_says_why(self) -> None:
        self._pile_up(count=3, stuck=3)
        with (
            patch(_PATCH_TARGET, return_value=_enabled()),
            self.assertLogs("teatree.loop.scanner_factories", level="WARNING") as logs,
        ):
            scanner = _issue_intake_scanner_for(_backend())
        assert scanner is None or scanner.can_claim is False
        reported = "\n".join(logs.output)
        assert "merge sweep" in reported
        assert "3 of 3" in reported

    def test_ci_verdict_flap_reaches_threshold_without_unknown_lookup_braking_intake(self) -> None:
        self._pile_up(count=3, stuck=0)
        for iid in (800, 801, 802):
            for reason in ("ci_pending", "ci_red", "required_checks_indeterminate"):
                SweepSkipStreak.objects.observe(SkipObservation(slug="o/r", pr_id=iid, reason=reason, overlay="acme"))

        assert read_merge_signal(overlay="acme").stuck_prs == 0
        assert _check_merge_brake() is True
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert _issue_intake_scanner_for(_backend()).can_claim is True

        for iid in (800, 801, 802):
            SweepSkipStreak.objects.observe(SkipObservation(slug="o/r", pr_id=iid, reason="ci_red", overlay="acme"))
        signal = read_merge_signal(overlay="acme")
        assert signal.stalled
        assert signal.stuck_refs == ("o/r#800", "o/r#801", "o/r#802")
        output = io.StringIO()
        with redirect_stdout(output):
            assert _check_merge_brake() is False
        assert "o/r#800" in output.getvalue()
        with patch(_PATCH_TARGET, return_value=_enabled()):
            assert _issue_intake_scanner_for(_backend()).can_claim is False

    def test_one_pr_still_moving_lets_intake_keep_claiming(self) -> None:
        self._pile_up(count=3, stuck=2)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_a_small_pile_never_brakes(self) -> None:
        self._pile_up(count=2, stuck=2)
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_a_streak_recorded_under_a_differently_cased_slug_still_counts(self) -> None:
        """A forge slug is case-insensitive, so `O/R` and `o/r` name the same repo.

        Matching the two sides exactly makes every streak miss, `stuck_prs` reads 0, the
        brake never fires and the gate fails toward MORE claiming — the one direction it
        exists to prevent. The repo-wide rule is `__iexact` (`PullRequestQuerySet.for_pr`).
        """
        self._pile_up(count=3, stuck=0)
        for i in range(3):
            SweepSkipStreak.objects.create(
                slug="O/R",
                pr_id=800 + i,
                reason="ci red",
                tick_count=5,
                overlay="acme",
            )

        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())

        assert scanner is None or scanner.can_claim is False, "a case difference must not silence the brake"


class TestMergeSignalCountsOnlyLivePrs(TestCase):
    """The stuck count reads streaks against the LIVE PR set, per overlay.

    ``SweepSkipStreak.resolve`` fires only on a live ``pr_sweep.*`` signal for that exact
    ``(slug, pr_id)``, so a PR that merged or closed outside the sweep leaves its row
    behind forever. Counting rows independently of the live set lets those fossils brake a
    pipeline whose every open PR is healthy.
    """

    def _live_pr(self, *, overlay: str, repo: str, iid: int) -> None:
        ticket = TicketFactory(overlay=overlay, issue_url=f"https://github.com/{repo}/issues/{iid}")
        PullRequest.objects.create(
            ticket=ticket,
            overlay=overlay,
            url=f"https://github.com/{repo}/pull/{iid}",
            repo=repo,
            iid=str(iid),
        )

    def test_streaks_left_by_settled_prs_never_brake_a_healthy_pipeline(self) -> None:
        for i in range(3):
            self._live_pr(overlay="acme", repo="o/r", iid=900 + i)
        for i in range(5):
            SweepSkipStreak.objects.create(slug="o/r", pr_id=700 + i, reason="ci red", tick_count=9, overlay="acme")

        signal = read_merge_signal(overlay="acme")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())

        assert not signal.stalled, "fossil streak rows must not report a healthy pipeline as stalled"
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_two_casings_of_one_pr_count_once_against_the_live_set(self) -> None:
        """The unique constraint is case-SENSITIVE, so one PR can hold two streak rows.

        Counting streaks by row while the live set is counted by de-duplicated key lets
        that one PR contribute 2 to ``stuck_prs`` and 1 to ``open_prs`` — a brake fired on
        arithmetic, with a healthy moving PR still in the pile.
        """
        for iid in (800, 801, 802):
            self._live_pr(overlay="acme", repo="o/r", iid=iid)
        for slug in ("o/r", "O/R"):
            SweepSkipStreak.objects.create(slug=slug, pr_id=800, reason="ci red", tick_count=9, overlay="acme")
        SweepSkipStreak.objects.create(slug="o/r", pr_id=801, reason="ci red", tick_count=9, overlay="acme")

        signal = read_merge_signal(overlay="acme")
        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend())

        assert signal.open_prs == 3
        assert signal.stuck_prs == 2, "two casings of one PR are one stuck PR, not two"
        assert not signal.stalled, "PR 802 is healthy and moving — the pipeline is not stalled"
        assert isinstance(scanner, IssueIntakeScanner)
        assert scanner.can_claim is True

    def test_a_stall_in_one_overlay_leaves_another_overlay_claiming(self) -> None:
        for i in range(3):
            self._live_pr(overlay="other", repo="x/y", iid=500 + i)
            SweepSkipStreak.objects.create(slug="x/y", pr_id=500 + i, reason="conflict", tick_count=9, overlay="other")

        with patch(_PATCH_TARGET, return_value=_enabled()):
            scanner = _issue_intake_scanner_for(_backend("acme"))

        braked = scanner is None or scanner.can_claim is False
        assert not braked, "a stall in 'other' must not brake intake in 'acme'"
