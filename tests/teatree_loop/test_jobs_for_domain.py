"""``jobs_for_domain`` partitions the per-overlay fan-out exhaustively and disjointly.

The per-overlay scanner fan-out (:func:`teatree.loop.domain_jobs._jobs_for_overlay_backend`)
is the single source of which scanners run for one overlay. ``jobs_for_domain``
slices it by :class:`Domain` so the mini-loops consume one typed seam instead of
reaching into ``domain_jobs`` privates. These tests pin the seam's two structural
invariants: every legacy per-overlay scanner is owned by exactly one domain
(EXHAUSTIVE), and no scanner is owned by two domains (DISJOINT). A dropped domain
turns the exhaustiveness assertion RED.
"""

import dataclasses
from collections import Counter
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.config import UserSettings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE
from teatree.loop.deciders import review_intake_scanners
from teatree.loop.domain_jobs import _jobs_for_overlay_backend, jobs_for_domain
from teatree.loop.job_identity import PER_OVERLAY_DOMAINS, Domain
from teatree.loop.scanners.my_prs_ci import reset_ci_memo
from tests._declared_repos import declaring, entry
from tests.teatree_loop.scanners.test_mr_triage_scan import _channel, _reads


def _signature(job: Any) -> tuple[Any, ...]:
    scanner = job.scanner
    fields = sorted(f.name for f in dataclasses.fields(scanner)) if dataclasses.is_dataclass(scanner) else []
    args = tuple((name, _arg_value(getattr(scanner, name))) for name in fields)
    return (type(scanner).__name__, getattr(scanner, "name", ""), job.overlay, args)


def _arg_value(value: object) -> object:
    if isinstance(value, MagicMock):
        return id(value)
    if isinstance(value, (list, tuple)):
        return tuple(_arg_value(item) for item in value)
    if isinstance(value, (str, int, float, bool, bytes, type(None))):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return (
            type(value).__name__,
            tuple((f.name, _arg_value(getattr(value, f.name))) for f in dataclasses.fields(value)),
        )
    return type(value).__name__


class JobsForDomainPartitionTestCase(TestCase):
    """``jobs_for_domain`` slices the per-overlay fan-out exhaustively + disjointly."""

    @staticmethod
    def _backend() -> OverlayBackends:
        overlay = MagicMock()
        overlay.config.get_review_broadcast_channels.return_value = []
        overlay.get_followup_repos.return_value = []
        overlay.get_workspace_repos.return_value = []
        return OverlayBackends(
            name="teatree",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=MagicMock(spec=MessagingBackend),
            ready_labels=("ready",),
            overlay=overlay,
        )

    def test_per_overlay_sum_equals_legacy_builder(self) -> None:
        backend = self._backend()
        legacy = _jobs_for_overlay_backend(backend, all_backends=(backend,))
        partitioned: list[Any] = []
        for domain in PER_OVERLAY_DOMAINS:
            partitioned.extend(jobs_for_domain(domain, backend, all_backends=(backend,)))
        assert sorted(map(_signature, partitioned), key=repr) == sorted(map(_signature, legacy), key=repr)

    def test_partition_is_disjoint(self) -> None:
        backend = self._backend()
        counts: Counter[tuple[Any, ...]] = Counter()
        for domain in PER_OVERLAY_DOMAINS:
            for job in jobs_for_domain(domain, backend, all_backends=(backend,)):
                counts[_signature(job)] += 1
        double_emitted = {sig for sig, n in counts.items() if n > 1}
        assert not double_emitted

    def test_partition_is_exhaustive_no_scanner_dropped(self) -> None:
        backend = self._backend()
        legacy = {_signature(j) for j in _jobs_for_overlay_backend(backend, all_backends=(backend,))}
        owned: set[tuple[Any, ...]] = set()
        for domain in PER_OVERLAY_DOMAINS:
            owned |= {_signature(j) for j in jobs_for_domain(domain, backend, all_backends=(backend,))}
        assert legacy <= owned, f"legacy scanners owned by no domain: {legacy - owned}"

    def test_dropping_one_domain_breaks_exhaustiveness(self) -> None:
        backend = self._backend()
        legacy = {_signature(j) for j in _jobs_for_overlay_backend(backend, all_backends=(backend,))}
        owned: set[tuple[Any, ...]] = set()
        for domain in [d for d in PER_OVERLAY_DOMAINS if d is not Domain.TICKETS]:
            owned |= {_signature(j) for j in jobs_for_domain(domain, backend, all_backends=(backend,))}
        assert not legacy <= owned

    def test_ticket_domain_runs_queued_task_revalidation(self) -> None:
        names = {job.scanner.name for job in jobs_for_domain(Domain.TICKETS, self._backend())}
        assert "queued_task_freshness" in names

    def test_dispatch_domain_returns_global_set(self) -> None:
        backend = self._backend()
        dispatch_jobs = jobs_for_domain(Domain.DISPATCH, backend)
        names = {job.scanner.name for job in dispatch_jobs}
        assert names == {
            "owner_actions",
            "pending_tasks",
            "pending_pr_drain",
            "stuck_checkout_recheck",
            "incoming_events",
            "outbound_audit",
            "undelivered_notify",
            "question_backlog_nag",
            "waiting_digest",
        }
        assert all(job.overlay == "" for job in dispatch_jobs)

    def test_dispatch_excluded_from_per_overlay_domains(self) -> None:
        assert Domain.DISPATCH not in PER_OVERLAY_DOMAINS

    def test_per_overlay_domain_requires_backend(self) -> None:
        with pytest.raises(ValueError, match="per-overlay domain"):
            jobs_for_domain(Domain.TICKETS, None)


class JobsForDomainTaskSweepTestCase(TestCase):
    """``task_sweep`` — emitted by the legacy per-overlay builder — is owned by a domain.

    The pre-seam mini-loops dropped ``task_sweep`` (no mini-loop reproduced
    :func:`teatree.loop.scanner_factories._task_sweep_scanner_for`). The exhaustive
    partition assigns it to ``Domain.TICKETS`` (it verifies overlay-scoped Task
    rows, the same surface as the active/stale ticket scanners).
    """

    @staticmethod
    def _backend_with_python_overlay() -> OverlayBackends:
        overlay = MagicMock()
        overlay.config.get_review_broadcast_channels.return_value = []
        overlay.get_followup_repos.return_value = []
        overlay.get_workspace_repos.return_value = []
        return OverlayBackends(
            name="teatree",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=None,
            ready_labels=(),
            overlay=overlay,
        )

    def test_task_sweep_owned_by_tickets_domain(self) -> None:
        backend = self._backend_with_python_overlay()
        tickets_names = {job.scanner.name for job in jobs_for_domain(Domain.TICKETS, backend)}
        assert "task_sweep" in tickets_names


class PrSweepShipDomainTestCase(TestCase):
    """The auto-merge PR-sweep is owned by SHIP, not REVIEW.

    The review loop is ``colleague_facing`` and is skipped under
    ``autonomous_away``; ship is not. Moving the sweep to ship keeps the merge
    path alive when the operator is away. A REVIEW-domain sweep would starve it.
    """

    @staticmethod
    def _backend_with_sweep() -> OverlayBackends:
        overlay = MagicMock()
        overlay.config.get_review_broadcast_channels.return_value = []
        overlay.get_followup_repos.return_value = ["souliane/teatree"]
        overlay.get_workspace_repos.return_value = []
        return OverlayBackends(
            name="t3-teatree",
            hosts=(MagicMock(spec=CodeHostBackend, forge="github"),),
            messaging=None,
            ready_labels=("ready",),
            overlay=overlay,
        )

    @staticmethod
    def _scanner_type_names(jobs: list[Any]) -> set[str]:
        return {type(job.scanner).__name__ for job in jobs}

    def test_ship_domain_owns_the_pr_sweep(self) -> None:
        backend = self._backend_with_sweep()
        with patch("teatree.loop.domain_ship_jobs.forge_for_repo_slug", return_value="github"):
            ship = self._scanner_type_names(jobs_for_domain(Domain.SHIP, backend, all_backends=(backend,)))
        assert "PrSweepScanner" in ship
        assert "UnauditedMergeScanner" in ship

    def test_review_domain_does_not_own_the_pr_sweep(self) -> None:
        backend = self._backend_with_sweep()
        review = self._scanner_type_names(jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,)))
        assert "PrSweepScanner" not in review


class TriageSharesTheShipEnricherTestCase(TestCase):
    """The triage surveyor gets a CI source, and it is the one already in scope (#4-D2).

    GitLab's MR list payload carries no pipeline, so a triage scanner with no enricher
    reads UNKNOWN for every merge request on that forge. A SECOND enricher would give it
    one at the cost of doubling the per-tick forge reads the shared budget exists to bound.
    """

    @staticmethod
    def _backend() -> OverlayBackends:
        overlay = MagicMock()
        overlay.config.get_review_broadcast_channels.return_value = []
        overlay.get_followup_repos.return_value = []
        overlay.get_workspace_repos.return_value = []
        return OverlayBackends(
            name="t3-teatree",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=None,
            ready_labels=("ready",),
            overlay=overlay,
        )

    @staticmethod
    def _enricher_of(jobs: list[Any], scanner_type: str) -> object:
        return next(j.scanner.ci_enricher for j in jobs if type(j.scanner).__name__ == scanner_type)

    def test_the_triage_scanner_shares_the_my_prs_enricher_instance(self) -> None:
        backend = self._backend()
        jobs = jobs_for_domain(Domain.SHIP, backend, all_backends=(backend,))

        triage = self._enricher_of(jobs, "MrTriageScanner")
        assert triage is not None
        assert triage is self._enricher_of(jobs, "MyPrsScanner")


class ShipDomainCiReadBudgetTestCase(TestCase):
    def setUp(self) -> None:
        reset_ci_memo()
        self.addCleanup(reset_ci_memo)

    @staticmethod
    def _ship_scanners(count: int) -> dict[str, Any]:
        host = MagicMock(spec=CodeHostBackend)
        host.list_my_prs.return_value = [
            {
                "web_url": f"https://github.com/example/repo/pull/{number}",
                "iid": number,
                "title": f"PR {number}",
                "sha": f"{number:040d}",
            }
            for number in range(1, count + 1)
        ]
        overlay = MagicMock()
        overlay.get_workspace_repos.return_value = []
        backend = OverlayBackends(name="teatree", hosts=(host,), overlay=overlay, identities=("author",))
        with patch(
            "teatree.loop.scanner_factories._allowed_url_prefixes_for_host", return_value=("https://github.com/",)
        ):
            jobs = jobs_for_domain(Domain.SHIP, backend, all_backends=(backend,))
        return {job.scanner.name: job.scanner for job in jobs}

    def _scan(self, count: int) -> list[str]:
        return [str(signal.payload["status"]) for signal in self._ship_scanners(count)["my_prs"].scan()]

    def _scan_own_prs_then_triage(self, count: int) -> None:
        scanners = self._ship_scanners(count)
        scanners["my_prs"].scan()
        with _channel(), _reads():
            scanners["mr_triage"].scan()

    def test_eight_open_prs_get_eight_ci_reads_in_one_tick(self) -> None:
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query:
            query.return_value.required_checks_status.return_value = "green"
            statuses = self._scan(8)

        assert query.call_count == 8
        assert statuses == ["success"] * 8

    def test_six_open_prs_keep_their_existing_read_count(self) -> None:
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query:
            query.return_value.required_checks_status.return_value = "green"
            statuses = self._scan(6)

        assert query.call_count == 6
        assert statuses == ["success"] * 6

    def test_reads_stop_at_the_ceiling_and_resume_next_tick(self) -> None:
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query:
            query.return_value.required_checks_status.return_value = "green"
            first_tick = self._scan(17)
            first_tick_reads = query.call_count
            second_tick = self._scan(17)

        assert first_tick_reads == 12
        assert first_tick == ["success"] * 12 + [""] * 5
        assert query.call_count == 24
        assert second_tick == ["success"] * 7 + [""] * 5 + ["success"] * 5

    def test_an_unreadable_forge_costs_one_read_per_open_pr_across_both_scanners(self) -> None:
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query:
            query.return_value.required_checks_status.return_value = CHECKS_UNREADABLE
            self._scan_own_prs_then_triage(8)

        assert query.call_count == 8

    def test_a_pr_behind_an_unreadable_backlog_is_read_the_next_tick(self) -> None:
        def forge_for(ref: Any) -> MagicMock:
            verdict = CHECKS_UNREADABLE if ref.pr_id <= 12 else "green"
            return MagicMock(required_checks_status=MagicMock(return_value=verdict))

        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", side_effect=forge_for) as query:
            first_tick = self._scan(13)
            second_tick = self._scan(13)

        assert first_tick == [""] * 13
        assert second_tick[-1] == "success"
        assert query.call_count == 24


_SETTINGS_PATCH_TARGET = "teatree.loop.scanner_factories._effective_settings_for_overlay"


class ReviewDomainUnifiedIntakeTestCase(TestCase):
    """``Domain.REVIEW`` is the SINGLE review intake — self + colleague.

    Self-authored and colleague PRs are both ALWAYS admitted (the ``ReviewerPrsScanner`` carries the
    colleague ones), whatever the preset. The one self-PR scanner is ``self_pr_review``. There is no
    separate self_review domain.
    """

    @staticmethod
    def _backend() -> OverlayBackends:
        overlay = MagicMock()
        overlay.config.get_github_token.return_value = ""
        overlay.config.get_review_broadcast_channels.return_value = []
        overlay.get_followup_repos.return_value = ["souliane/teatree"]
        overlay.get_workspace_repos.return_value = []
        return OverlayBackends(
            name="t3-teatree",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=None,
            ready_labels=("ready",),
            overlay=overlay,
        )

    def _review_names(self, backend: OverlayBackends) -> set[str]:
        return {job.scanner.name for job in jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,))}

    def test_self_and_colleague_scanners_are_both_always_admitted(self) -> None:
        names = self._review_names(self._backend())
        assert {"self_pr_review", "reviewer_prs"} <= set(names)

    def test_the_colleague_scanner_lists_the_repositories_its_overlay_names(self) -> None:
        backend = self._backend()
        assert backend.overlay is not None
        jobs = jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,))
        [scanner] = [job.scanner for job in jobs if job.scanner.name == "reviewer_prs"]
        with declaring([entry("project", "team/project", actions=["read", "review", "review_unasked"])]):
            assert scanner.reviews_unrequested("team/project")

    def test_the_delivery_reaction_builds_the_scanner_the_review_loop_runs(
        self,
    ) -> None:
        backend = self._backend()
        assert backend.overlay is not None
        with patch("teatree.loop.deciders.iter_overlay_backends", return_value=[backend]):
            [built] = review_intake_scanners()
            jobs = jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,))
        [polled] = [job.scanner for job in jobs if job.scanner.name == "reviewer_prs"]
        assert built == polled

    def test_no_separate_self_review_domain(self) -> None:
        assert not hasattr(Domain, "SELF_REVIEW")


class IssueImplementerDomainPartitionTestCase(TestCase):
    """``ISSUE_IMPLEMENTER`` joins the partition without breaking it.

    :func:`_issue_intake_scanner_for` returns ``None`` when the overlay has the
    gate off, so the per-overlay sum is then byte-for-byte equal to the legacy
    builder (the parity invariant). When enabled — the shipped posture
    — it owns exactly the one scanner the partition seam emits, the single
    source both fan-out paths consume.
    """

    @staticmethod
    def _backend() -> OverlayBackends:
        host = MagicMock(spec=CodeHostBackend)
        return OverlayBackends(
            name="teatree",
            hosts=(host,),
            messaging=MagicMock(spec=MessagingBackend),
            ready_labels=("ready",),
            identities=("alice",),
        )

    def test_member_of_per_overlay_partition(self) -> None:
        assert Domain.ISSUE_IMPLEMENTER in PER_OVERLAY_DOMAINS

    def test_enabled_slice_owns_exactly_the_issue_intake_scanner(self) -> None:
        backend = self._backend()
        with patch(
            _SETTINGS_PATCH_TARGET,
            return_value=UserSettings(),
        ):
            slice_jobs = jobs_for_domain(Domain.ISSUE_IMPLEMENTER, backend)
            legacy = _jobs_for_overlay_backend(backend, all_backends=(backend,))
        assert [job.scanner.name for job in slice_jobs] == ["issue_intake"]
        # Enabled, the legacy aggregator carries exactly the one slice scanner —
        # both fan-out paths derive from this same partition slice (no divergence).
        legacy_ii = [j for j in legacy if j.scanner.name == "issue_intake"]
        assert len(legacy_ii) == 1
        assert _signature(legacy_ii[0]) == _signature(slice_jobs[0])

    def test_enabled_partition_still_disjoint(self) -> None:
        backend = self._backend()
        with patch(
            _SETTINGS_PATCH_TARGET,
            return_value=UserSettings(),
        ):
            counts: Counter[tuple[Any, ...]] = Counter()
            for domain in PER_OVERLAY_DOMAINS:
                for job in jobs_for_domain(domain, backend, all_backends=(backend,)):
                    counts[_signature(job)] += 1
        assert not {sig for sig, n in counts.items() if n > 1}


class TriageAssessorDomainPartitionTestCase(TestCase):
    """``TRIAGE_ASSESSOR`` joins the partition without breaking it.

    :func:`_triage_assessor_scanner_for` returns ``None`` when the overlay has the
    gate off, so the per-overlay sum is then byte-for-byte equal to the legacy
    builder. When enabled — the shipped posture — it owns exactly the
    one scanner the partition seam emits, the single source both fan-out paths
    consume.
    """

    @staticmethod
    def _backend() -> OverlayBackends:
        host = MagicMock(spec=CodeHostBackend)
        return OverlayBackends(
            name="teatree",
            hosts=(host,),
            messaging=MagicMock(spec=MessagingBackend),
            ready_labels=("ready",),
            identities=("alice",),
        )

    def test_member_of_per_overlay_partition(self) -> None:
        assert Domain.TRIAGE_ASSESSOR in PER_OVERLAY_DOMAINS

    def test_enabled_slice_owns_exactly_the_triage_assessor_scanner(self) -> None:
        backend = self._backend()
        with patch(_SETTINGS_PATCH_TARGET, return_value=UserSettings()):
            slice_jobs = jobs_for_domain(Domain.TRIAGE_ASSESSOR, backend)
            legacy = _jobs_for_overlay_backend(backend, all_backends=(backend,))
        assert [job.scanner.name for job in slice_jobs] == ["triage_assessor"]
        legacy_ta = [j for j in legacy if j.scanner.name == "triage_assessor"]
        assert len(legacy_ta) == 1
        assert _signature(legacy_ta[0]) == _signature(slice_jobs[0])
