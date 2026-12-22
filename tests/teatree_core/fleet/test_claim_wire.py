"""Wiring of the Stage 2 mutex into the issue-implementer dispatch + the ship fence.

The forge claim ref is the authority: the marker is a cache
stamped with the fencing sha (via ``cache_from_fleet_claim``), and the ship fence
(:func:`run_fleet_claim_fence_gate`) refuses to open the PR for a claim this
instance no longer holds. All against a real local bare-git origin.

The fleet acquire is wired at the dispatch layer (``IssueIntakeScanner``), not
in the model manager, so ``teatree.core.models`` keeps no dependency on the higher
``teatree.core`` coordination modules (the tach boundary).
"""

import contextlib
import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.factory.operational_health import HealthStatus, read_health
from teatree.core.fleet import claim as fleet_claim
from teatree.core.fleet import wire as fleet_claim_wire
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_verdict import CredentialSource
from teatree.core.management.commands._ship.gates import run_fleet_claim_fence_gate
from teatree.core.models import ImplementedIssueMarker, KnownIssue, Ticket, Worktree
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.instance_id import instance_id
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.types import RawAPIDict
from tests._declared_repos import FORMER_GROUP_ACTIONS, declaring, entry
from tests.teatree_core.conftest import CommandOverlay

from ._git_origin import (
    as_a_forge_remote,
    as_other_instance,
    as_twin_instance,
    git,
    init_bare,
    init_client,
    private_origin,
    ref_sha,
    run_before_upload_pack,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.backend_protocols import CodeHostBackend

_ISSUE = "https://github.com/souliane/teatree/issues/4242"
_GITLAB_ISSUE = "https://gitlab.com/souliane/teatree/-/issues/4242"
_ROUTED_TOKEN = "routed-token"
_UNPROVEN = "names this instance's id, but neither its sha nor its claim lineage matches"


@dataclass
class _EmptyQueueHost:
    """A forge that ANSWERS every discovery query with an empty queue."""

    queries: list[str] = field(default_factory=list)

    def current_user(self) -> str:
        return "souliane"

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.queries.append(f"assigned:{assignee}")
        return []


def _scanner(host: "CodeHostBackend | None" = None) -> IssueIntakeScanner:
    return IssueIntakeScanner(
        host=host or cast("CodeHostBackend", _EmptyQueueHost()), factory_identities=("souliane",), overlay_name="acme"
    )


def _route_claims(client: Path):
    """Route claim pushes at *client* (its origin is the test bare repo)."""
    return patch.object(fleet_claim_wire, "resolve_claim_repo", return_value=str(client))


@contextlib.contextmanager
def _issue_remote(client: Path, bare: Path, issue: str = _ISSUE) -> Iterator[None]:
    url = f"{issue.partition('/issues/')[0]}.git"
    forge = "github" if "github.com" in url else "gitlab"
    with (
        declaring([entry(f"core-on-{forge}", "souliane/teatree", forge=forge)]),
        as_a_forge_remote(client, bare, url=url),
    ):
        yield


def _route_credential():
    routed = ForgeTokenResolution("gitlab_token", "acme", ForgeTokenState.TOKEN, token=_ROUTED_TOKEN)
    return patch("teatree.core.forge_push.resolve_repo_token", return_value=routed)


class TestDispatchClaim(TestCase):
    def test_acquires_ref_and_stamps_fencing_sha(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)
        with _route_claims(client):
            row = _scanner()._claim(_ISSUE)

        assert row is not None
        ref = fleet_claim.claim_ref(_ISSUE)
        assert row.claim_ref_sha == ref_sha(bare, ref) != ""  # cache stamped with the live ref sha
        tip = fleet_claim.read_tip(_ISSUE, repo=str(client))
        assert tip is not None
        assert row.claim_lineage == tip.lineage != ""

    def test_claim_creation_requires_a_repository_push_grant(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)

        url = "https://gitlab.com/example-team/unlisted.git"
        with declaring(), as_a_forge_remote(client, bare, url=url), _route_claims(client), _route_credential():
            row = _scanner()._claim(_ISSUE)

        assert row is None
        assert ref_sha(bare, fleet_claim.claim_ref(_ISSUE)) == ""

    def test_former_repository_groups_can_publish_claims(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)
        for group, actions in FORMER_GROUP_ACTIONS.items():
            slug = "example-team/claims"
            url = f"https://gitlab.com/{slug}.git"
            with (
                self.subTest(group=group),
                declaring([entry("claims", slug, actions=list(actions))]),
                as_a_forge_remote(client, bare, url=url),
            ):
                claim = fleet_claim.acquire(group, repo=str(client))
                assert claim is not None
                assert ref_sha(bare, claim.ref) == claim.sha

    def test_re_stealing_our_own_expired_claim_restamps_the_lineage(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)
        earlier = fleet_claim.acquire(_ISSUE, repo=str(client), ttl_seconds=10.0, now=1000.0)
        assert earlier is not None
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE,
            "acme",
            claim_ref_sha=earlier.sha,
            claimed_by_instance=earlier.instance_id,
            claim_lineage=earlier.lineage,
        )
        with _route_claims(client):
            row = _scanner()._claim(_ISSUE)

        assert row is not None
        row.refresh_from_db()
        tip = fleet_claim.read_tip(_ISSUE, repo=str(client))
        assert tip is not None
        assert row.claim_ref_sha == tip.sha != earlier.sha
        assert row.claim_lineage == tip.lineage
        assert row.claim_lineage not in {"", earlier.lineage}

    def test_second_claim_finds_ref_held_and_stands_down(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)
        with _route_claims(client):
            first = _scanner()._claim(_ISSUE)
            # A re-tick while the claim is live: the ref exists, so no new claim
            # is granted (the loop skips — exactly-once across ticks).
            second = _scanner()._claim(_ISSUE)
        assert first is not None
        assert second is None

    def test_claims_and_heartbeats_with_the_routed_credential_the_origin_requires(self) -> None:
        bare, client = private_origin(Path(self._make_tmp()), _ROUTED_TOKEN)
        ref = fleet_claim.claim_ref(_ISSUE)
        with (
            declaring([entry("core", "souliane/teatree")]),
            as_a_forge_remote(client, bare),
            _route_claims(client),
            _route_credential(),
        ):
            row = _scanner()._claim(_ISSUE)
            assert row is not None
            claimed_sha = row.claim_ref_sha
            assert claimed_sha == ref_sha(bare, ref)

            fleet_claim_wire.heartbeat_inflight_claims("acme")

        row.refresh_from_db()
        assert row.claim_ref_sha == ref_sha(bare, ref) != claimed_sha

    def test_steals_an_expired_claim_with_the_routed_credential_the_origin_requires(self) -> None:
        bare, client = private_origin(Path(self._make_tmp()), _ROUTED_TOKEN)
        expired = fleet_claim.acquire(
            _ISSUE, repo=str(client), ttl_seconds=10.0, now=1000.0, extra_env={"GITLAB_TOKEN": _ROUTED_TOKEN}
        )
        assert expired is not None
        with (
            declaring([entry("core", "souliane/teatree")]),
            as_a_forge_remote(client, bare),
            _route_claims(client),
            _route_credential(),
        ):
            row = _scanner()._claim(_ISSUE)

        assert row is not None
        assert row.claim_ref_sha == ref_sha(bare, fleet_claim.claim_ref(_ISSUE)) != expired.sha

    def test_unreachable_ref_infra_fails_safe_no_row(self) -> None:
        tmp = Path(self._make_tmp())
        # A client whose origin points at a bare repo that does not exist: every
        # remote op errors -> FleetClaimUnavailableError -> the wire fails safe.
        client = init_client(tmp / "client", tmp / "does-not-exist.git")
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", return_value=str(client)),
        ):
            row = _scanner()._claim(_ISSUE)

        assert row is None  # failed safe: did not claim
        assert not ImplementedIssueMarker.objects.filter(issue_url=_ISSUE).exists()

    def test_missing_local_clone_records_health_fault(self) -> None:
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", return_value=""),
            patch("teatree.core.notify.notify_user"),
        ):
            assert _scanner()._claim(_ISSUE) is None

        assert not ImplementedIssueMarker.objects.filter(issue_url=_ISSUE).exists()
        fault = KnownIssue.objects.get(kind="claim_refused")
        assert "missing local clone for souliane/teatree" in fault.summary
        assert read_health().status is HealthStatus.RED

        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", return_value="/clones/teatree"),
            patch.object(fleet_claim, "acquire", return_value=None),
            patch.object(fleet_claim, "steal_if_expired", return_value=None),
        ):
            assert fleet_claim_wire.acquire_issue_claim(_ISSUE) is None
        fault.refresh_from_db()
        assert fault.resolved_at is not None

    def test_refused_push_is_one_critical_report_row_for_the_repository_and_no_direct_notification(self) -> None:
        tmp = Path(self._make_tmp())
        bare = init_bare(tmp / "origin.git")
        client = init_client(tmp / "client", bare)
        hook = bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho claim refs refused >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        with _route_claims(client), patch("teatree.core.notify.notify_user") as notify:
            assert _scanner()._claim(_ISSUE) is None
            assert _scanner()._claim(_ISSUE) is None

        assert not ImplementedIssueMarker.objects.filter(issue_url=_ISSUE).exists()
        fault = KnownIssue.objects.get(kind="claim_refused")
        assert fault.severity == KnownIssue.Severity.CRITICAL
        assert fault.auto_resolve is False
        assert "refs/teatree/claims/*" in fault.summary
        assert read_health().status is HealthStatus.RED
        KnownIssue.objects.reconcile(set(), complete=True)
        fault.refresh_from_db()
        assert fault.resolved_at is None
        # Two refusals are ONE row under the repository's fingerprint; ``report`` owns delivery.
        assert fault.fingerprint == fleet_claim_wire.claim_fault_fingerprint(_ISSUE)
        assert KnownIssue.objects.filter(kind="claim_refused").count() == 1
        notify.assert_not_called()

        hook.unlink()
        with _route_claims(client), patch("teatree.core.notify.notify_user"):
            assert _scanner()._claim(_ISSUE) is not None
        fault.refresh_from_db()
        assert fault.resolved_at is not None

    def _make_tmp(self) -> str:
        import tempfile

        return self.enterContext(tempfile.TemporaryDirectory())


class TestScannerHeartbeatOnly(TestCase):
    """At full budget (``can_claim=False``) the scanner heartbeats but claims nothing."""

    def test_scan_heartbeats_and_claims_nothing(self) -> None:
        host = _EmptyQueueHost()
        scanner = IssueIntakeScanner(
            host=cast("CodeHostBackend", host), factory_identities=("souliane",), overlay_name="acme", can_claim=False
        )
        with patch.object(fleet_claim_wire, "heartbeat_inflight_claims") as beat:
            signals = scanner.scan()
        assert signals == []
        beat.assert_called_once_with("acme")
        # The empty result is a READ queue, not a swallowed credential outage.
        assert host.queries == ["assigned:souliane"]


class TestCacheFromFleetClaim(TestCase):
    """The marker is a CACHE of the ref: create, then reconcile to a new token."""

    def test_creates_then_updates_in_place(self) -> None:
        first = ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha="a" * 40, claimed_by_instance="box-1", claim_lineage="1" * 32
        )
        # A reclaim (steal) re-stamps the SAME cache row with the new fencing token.
        second = ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha="b" * 40, claimed_by_instance="box-2", claim_lineage="2" * 32
        )
        assert first.pk == second.pk
        second.refresh_from_db()
        assert second.claim_ref_sha == "b" * 40
        assert second.claimed_by_instance == "box-2"
        assert second.claim_lineage == "2" * 32


class TestShipFenceGate(TestCase):
    """``run_fleet_claim_fence_gate`` — the outward-write fence at ``pr create``."""

    def _tmp(self) -> Path:
        import tempfile

        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _ship_setup(self, tmp: Path) -> tuple[Ticket, Worktree, fleet_claim.Claim, Path]:
        bare = init_bare(tmp / "origin.git")
        holder = init_client(tmp / "holder", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        ticket, worktree = self._fenced_ticket(holder, claim)
        self.enterContext(_issue_remote(holder, bare))
        return ticket, worktree, claim, bare

    def _fenced_ticket(self, holder: Path, claim: fleet_claim.Claim) -> tuple[Ticket, Worktree]:
        ticket = Ticket.objects.create(overlay="acme", issue_url=claim.work_key, state=Ticket.State.SELF_REVIEWED)
        worktree = Worktree.objects.create(
            ticket=ticket, overlay="acme", repo_path=str(holder), branch="feat", extra={"worktree_path": str(holder)}
        )
        # Build the marker through the REAL production path — the manager NEVER sets
        # the ticket FK, so the fence must resolve it by the marker's (issue_url,
        # overlay) natural key, exactly as it will in production.
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            claim.work_key,
            "acme",
            claim_ref_sha=claim.sha,
            claimed_by_instance=claim.instance_id,
            claim_lineage=claim.lineage,
        )
        return ticket, worktree

    @staticmethod
    def _relinquish(state: str) -> None:
        ImplementedIssueMarker.objects.filter(issue_url=_ISSUE, overlay="acme").update(state=state)

    def _steal_as_another_instance(self, tmp: Path, bare: Path) -> None:
        with as_other_instance(tmp / "rival-data"):
            assert fleet_claim.steal_if_expired(_ISSUE, repo=str(init_client(tmp / "rival", bare)), now=1e12)

    def _our_tenure(self, tmp: Path, issue: str, *, begun_by: str) -> tuple[Ticket, Worktree, Path]:
        bare = init_bare(tmp / "origin.git")
        holder = init_client(tmp / "holder", bare)
        if begun_by == "steal":
            with as_other_instance(tmp / "rival-data"):
                expired = fleet_claim.acquire(
                    issue, repo=str(init_client(tmp / "rival", bare)), ttl_seconds=10.0, now=1000.0
                )
            assert expired is not None
        with _route_claims(holder):
            marker = _scanner()._claim(issue)
        assert marker is not None
        assert marker.claim_lineage
        ticket = Ticket.objects.create(overlay="acme", issue_url=issue, state=Ticket.State.SELF_REVIEWED)
        worktree = Worktree.objects.create(
            ticket=ticket, overlay="acme", repo_path=str(holder), branch="feat", extra={"worktree_path": str(holder)}
        )
        self.enterContext(_issue_remote(holder, bare, issue))
        return ticket, worktree, bare

    @staticmethod
    def _twin_steals(tmp: Path, bare: Path, issue: str) -> None:
        with as_twin_instance(tmp / "twin-data"):
            assert fleet_claim.steal_if_expired(issue, repo=str(init_client(tmp / "twin", bare)), now=1e12)

    def _refusal(self, ticket: Ticket, worktree: Worktree) -> str:
        failure = run_fleet_claim_fence_gate(ticket, worktree)
        assert failure is not None
        assert failure["allowed"] is False
        return failure["error"]

    def test_passes_when_claim_still_held(self) -> None:
        tmp = self._tmp()
        ticket, worktree, _claim, _bare = self._ship_setup(tmp)
        assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_reads_the_issue_clone_when_the_checkout_is_absent(self) -> None:
        tmp = self._tmp()
        bare = init_bare(tmp / "origin.git")
        holder = init_client(tmp / "teatree", bare)
        claim = fleet_claim.acquire(_GITLAB_ISSUE, repo=str(holder))
        assert claim is not None
        ticket, worktree = self._fenced_ticket(tmp / "checkout-on-another-run", claim)

        with as_a_forge_remote(holder, bare), patch.object(fleet_claim_wire, "clone_root", return_value=tmp):
            assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_passes_on_a_private_origin_with_the_routed_credential(self) -> None:
        bare, holder = private_origin(self._tmp(), _ROUTED_TOKEN)
        claim = fleet_claim.acquire(_GITLAB_ISSUE, repo=str(holder), extra_env={"GITLAB_TOKEN": _ROUTED_TOKEN})
        assert claim is not None
        ticket, worktree = self._fenced_ticket(holder, claim)
        with as_a_forge_remote(holder, bare):
            with pytest.raises(fleet_claim.FleetClaimUnavailableError, match="credential refused"):
                fleet_claim.read_tip(_GITLAB_ISSUE, repo=str(holder))

            with _route_credential():
                assert run_fleet_claim_fence_gate(ticket, worktree) is None
        assert ref_sha(bare, claim.ref) == claim.sha

    def test_blocks_when_another_instance_stole_the_claim(self) -> None:
        tmp = self._tmp()
        ticket, worktree, _claim, bare = self._ship_setup(tmp)
        self._steal_as_another_instance(tmp, bare)

        assert "another instance now holds the fleet claim ref" in self._refusal(ticket, worktree)

    def test_passes_when_this_instance_moved_the_ref_past_the_recorded_sha(self) -> None:
        # This instance's own heartbeat landed but its new sha never reached the marker.
        tmp = self._tmp()
        ticket, worktree, claim, bare = self._ship_setup(tmp)
        beat = fleet_claim.heartbeat(claim, repo=worktree.repo_path)
        assert isinstance(beat, fleet_claim.Claim)
        assert ref_sha(bare, claim.ref) == beat.sha != claim.sha

        assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_passes_for_a_relinquished_marker_whose_ref_this_instance_still_holds(self) -> None:
        ticket, worktree, claim, _bare = self._ship_setup(self._tmp())
        assert isinstance(fleet_claim.heartbeat(claim, repo=worktree.repo_path), fleet_claim.Claim)
        for state in ImplementedIssueMarker.State.relinquished():
            with self.subTest(state=state):
                self._relinquish(state)
                assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_blocks_a_relinquished_marker_whose_claim_ref_is_gone(self) -> None:
        ticket, worktree, claim, bare = self._ship_setup(self._tmp())
        fleet_claim.release(claim, repo=worktree.repo_path)
        assert ref_sha(bare, claim.ref) == ""
        for state in ImplementedIssueMarker.State.relinquished():
            with self.subTest(state=state):
                self._relinquish(state)
                assert "the fleet claim ref this instance held no longer exists" in self._refusal(ticket, worktree)

    def test_a_claim_abandoned_on_a_deleted_ref_stays_refused(self) -> None:
        ticket, worktree, claim, _bare = self._ship_setup(self._tmp())
        fleet_claim.release(claim, repo=worktree.repo_path)
        assert "no longer exists" in self._refusal(ticket, worktree)

        with patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: worktree.repo_path):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        marker = ImplementedIssueMarker.objects.get(issue_url=_ISSUE, overlay="acme")
        assert marker.state == ImplementedIssueMarker.State.ABANDONED
        assert "no longer exists" in self._refusal(ticket, worktree)

    def test_blocks_a_relinquished_marker_whose_claim_another_instance_holds(self) -> None:
        tmp = self._tmp()
        ticket, worktree, _claim, bare = self._ship_setup(tmp)
        self._relinquish(ImplementedIssueMarker.State.ABANDONED)
        self._steal_as_another_instance(tmp, bare)

        assert "another instance now holds the fleet claim ref" in self._refusal(ticket, worktree)

    def test_blocks_an_in_flight_marker_whose_claim_ref_is_gone(self) -> None:
        tmp = self._tmp()
        ticket, worktree, claim, bare = self._ship_setup(tmp)
        fleet_claim.release(claim, repo=worktree.repo_path)
        assert ref_sha(bare, claim.ref) == ""

        assert "the fleet claim ref this instance held no longer exists" in self._refusal(ticket, worktree)

    def test_a_ref_deleted_mid_read_refuses_as_missing(self) -> None:
        ticket, worktree, claim, bare = self._ship_setup(self._tmp())
        run_before_upload_pack(Path(worktree.repo_path), {2: f'git --git-dir="{bare}" update-ref -d {claim.ref}'})

        assert "the fleet claim ref this instance held no longer exists" in self._refusal(ticket, worktree)

    def test_reads_the_current_claim_when_the_earlier_commit_is_cached(self) -> None:
        tmp = self._tmp()
        ticket, worktree, held, bare = self._ship_setup(tmp)
        holder = Path(worktree.repo_path)
        git(holder, "fetch", "origin", held.ref)
        self._steal_as_another_instance(tmp, bare)
        rival_sha = ref_sha(bare, held.ref)
        git(bare, "update-ref", held.ref, held.sha)
        run_before_upload_pack(holder, {2: f'git --git-dir="{bare}" update-ref {held.ref} {rival_sha}'})

        assert "another instance" in self._refusal(ticket, worktree)

    def test_a_sibling_checkout_holding_the_old_ref_cannot_supply_the_issue_claim(self) -> None:
        tmp = self._tmp()
        ticket, _, held, bare = self._ship_setup(tmp)
        sibling_origin = init_bare(tmp / "sibling.git")
        git(sibling_origin, "fetch", str(bare), f"{held.ref}:{held.ref}")
        sibling = init_client(tmp / "sibling", sibling_origin)
        self._steal_as_another_instance(tmp, bare)
        worktree = Worktree(ticket=ticket, repo_path=str(sibling), extra={"worktree_path": str(sibling)})

        with patch.object(fleet_claim_wire, "clone_root", return_value=tmp):
            assert "resolve the checkout for the fleet claim" in self._refusal(ticket, worktree)

    def test_blocks_a_tip_another_instance_wrote_under_this_tenures_lineage(self) -> None:
        tmp = self._tmp()
        ticket, worktree, claim, bare = self._ship_setup(tmp)
        with as_other_instance(tmp / "rival-data"):
            rival = fleet_claim.heartbeat(
                replace(claim, instance_id=instance_id()), repo=str(init_client(tmp / "rival", bare))
            )
        assert isinstance(rival, fleet_claim.Claim)
        assert rival.lineage == claim.lineage
        assert rival.instance_id != claim.instance_id

        assert "another instance now holds the fleet claim ref" in self._refusal(ticket, worktree)

    def test_blocks_when_the_claim_record_at_the_tip_names_no_holder(self) -> None:
        tmp = self._tmp()
        ticket, worktree, claim, _bare = self._ship_setup(tmp)
        nameless = replace(claim, instance_id="")
        assert isinstance(fleet_claim.heartbeat(nameless, repo=worktree.repo_path), fleet_claim.Claim)

        assert "carries no readable claim record" in self._refusal(ticket, worktree)

    def test_blocks_a_tip_a_twin_installation_wrote_under_this_instance_id(self) -> None:
        tmp = self._tmp()
        states = (ImplementedIssueMarker.State.DISPATCHED, ImplementedIssueMarker.State.ABANDONED)
        for n, (begun_by, state) in enumerate(itertools.product(("acquire", "steal"), states), start=1):
            with self.subTest(begun_by=begun_by, state=state):
                issue = f"https://github.com/acme/widget/issues/{n}"
                case = tmp / f"{begun_by}-{state}"
                ticket, worktree, bare = self._our_tenure(case, issue, begun_by=begun_by)
                ImplementedIssueMarker.objects.filter(issue_url=issue).update(state=state)
                self._twin_steals(case, bare, issue)

                assert _UNPROVEN in self._refusal(ticket, worktree)

    def test_a_twin_that_recreates_a_deleted_ref_is_unproven_and_abandons_the_marker(self) -> None:
        tmp = self._tmp()
        ticket, worktree, bare = self._our_tenure(tmp, _ISSUE, begun_by="acquire")
        git(bare, "update-ref", "-d", fleet_claim.claim_ref(_ISSUE))
        with as_twin_instance(tmp / "twin-data"):
            assert fleet_claim.acquire(_ISSUE, repo=str(init_client(tmp / "twin", bare))) is not None

        assert _UNPROVEN in self._refusal(ticket, worktree)
        with _route_claims(Path(worktree.repo_path)):
            fleet_claim_wire.heartbeat_inflight_claims("acme")
        marker = ImplementedIssueMarker.objects.get(issue_url=_ISSUE, overlay="acme")
        assert marker.state == ImplementedIssueMarker.State.ABANDONED

    def test_a_marker_without_lineage_keeps_strict_sha_equality(self) -> None:
        tmp = self._tmp()
        bare = init_bare(tmp / "origin.git")
        holder = init_client(tmp / "holder", bare)
        acquired = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert acquired is not None
        legacy = replace(acquired, lineage="")
        ticket, worktree = self._fenced_ticket(holder, legacy)
        self.enterContext(_issue_remote(holder, bare))

        with self.subTest("the ref is still at the recorded sha"):
            assert run_fleet_claim_fence_gate(ticket, worktree) is None
        assert isinstance(fleet_claim.heartbeat(legacy, repo=str(holder)), fleet_claim.Claim)
        with self.subTest("a pre-lineage beat moved the ref"):
            assert _UNPROVEN in self._refusal(ticket, worktree)

    def test_ticket_with_issue_url_but_no_marker_is_a_no_op(self) -> None:
        tmp = self._tmp()
        init_bare(tmp / "origin.git")
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.SELF_REVIEWED)
        worktree = Worktree.objects.create(
            ticket=ticket, overlay="acme", repo_path=str(tmp), branch="feat", extra={"worktree_path": str(tmp)}
        )
        assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_ticket_without_issue_url_is_a_no_op(self) -> None:
        # A ticket with no issue_url cannot carry a fleet claim to fence — short-circuit.
        tmp = self._tmp()
        ticket = Ticket.objects.create(overlay="acme", state=Ticket.State.SELF_REVIEWED)
        worktree = Worktree.objects.create(
            ticket=ticket, overlay="acme", repo_path=str(tmp), branch="feat", extra={"worktree_path": str(tmp)}
        )
        assert run_fleet_claim_fence_gate(ticket, worktree) is None

    def test_fence_fails_closed_when_ref_infra_unreachable(self) -> None:
        tmp = self._tmp()
        broken = init_client(tmp / "broken", tmp / "absent.git")  # origin absent -> ls-remote raises
        claim = fleet_claim.acquire(_ISSUE, repo=str(init_client(tmp / "holder", init_bare(tmp / "origin.git"))))
        assert claim is not None
        ticket, worktree = self._fenced_ticket(broken, claim)
        self.enterContext(_issue_remote(broken, tmp / "absent.git"))

        error = self._refusal(ticket, worktree)
        assert "list the fleet claim ref" in error
        assert fleet_claim.claim_ref(_ISSUE) in error
        assert "another instance" not in error

    def test_fence_fails_closed_with_no_clone_to_read_the_ref_from(self) -> None:
        # The cwd is a clone whose origin holds this very claim, so only the guard refuses.
        tmp = self._tmp()
        holder = init_client(tmp / "holder", init_bare(tmp / "origin.git"))
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.SELF_REVIEWED)
        worktree = Worktree.objects.create(ticket=ticket, overlay="acme", repo_path="", branch="feat")
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )

        with contextlib.chdir(holder):
            assert "resolve the checkout for the fleet claim" in self._refusal(ticket, worktree)

    def test_names_a_failed_fetch_after_the_ref_was_listed(self) -> None:
        ticket, worktree, held, _bare = self._ship_setup(self._tmp())
        run_before_upload_pack(Path(worktree.repo_path), {2: "{ echo 'claim fetch refused' >&2; exit 1; }"})

        error = self._refusal(ticket, worktree)

        assert "fetch the fleet claim record" in error
        assert held.ref in error
        assert "claim fetch refused" in error

    def test_names_a_failed_record_read_after_the_ref_was_fetched(self) -> None:
        ticket, worktree, held, _bare = self._ship_setup(self._tmp())
        real_git = fleet_claim._git

        def git_read(repo: str, args: list[str], *, env: dict[str, str] | None = None) -> CompletedProcess[str]:
            if args[0] == "log":
                return CompletedProcess(args, 1, "", "claim log could not read the commit")
            return real_git(repo, args, env=env)

        with patch.object(fleet_claim, "_git", side_effect=git_read):
            error = self._refusal(ticket, worktree)

        assert "read the fleet claim record" in error
        assert held.ref in error
        assert "claim log could not read the commit" in error


def _tempdir(tc: TestCase) -> Path:
    import tempfile

    return Path(tc.enterContext(tempfile.TemporaryDirectory()))


class TestHeartbeatSweep(TestCase):
    """`heartbeat_inflight_claims` keeps in-flight claims un-stealable (Stage 2, B1)."""

    def test_heartbeat_keeps_a_live_claim_un_stealable(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        # Holder claims at t=1000 with a SHORT ttl -> the ORIGINAL claim expires at
        # t=1100. Without the heartbeat a steal at t=2000 would succeed (RED).
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder), ttl_seconds=100.0, now=1000.0)
        assert claim is not None
        marker = ImplementedIssueMarker.objects.create(issue_url=_ISSUE, overlay="acme", claim_ref_sha=claim.sha)
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)),
            patch("teatree.core.fleet.claim.time.time", return_value=1090.0),
        ):
            fleet_claim_wire.heartbeat_inflight_claims("acme")
        # The heartbeat re-affirmed the claim at t=1090 with the full (4h) TTL, so a
        # steal at t=2000 now finds it LIVE and stands down — GREEN only with B1.
        assert fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), now=2000.0) is None
        marker.refresh_from_db()
        assert marker.claim_ref_sha != claim.sha  # the ref was re-pointed
        assert marker.state != ImplementedIssueMarker.State.ABANDONED

    def test_heartbeat_abandons_a_stolen_claim(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder), ttl_seconds=10.0, now=1000.0)
        assert claim is not None
        marker = ImplementedIssueMarker.objects.create(issue_url=_ISSUE, overlay="acme", claim_ref_sha=claim.sha)
        # A rival instance steals the expired claim: the ref moves off the holder's sha.
        with as_other_instance(tmp / "rival-data"):
            assert fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), ttl_seconds=10.0, now=5000.0)
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)),
        ):
            fleet_claim_wire.heartbeat_inflight_claims("acme")
        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.ABANDONED

    def test_heartbeat_abandons_a_claim_a_twin_installation_stole(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        with _route_claims(holder):
            marker = _scanner()._claim(_ISSUE)
        assert marker is not None
        with as_twin_instance(tmp / "twin-data"):
            assert fleet_claim.steal_if_expired(_ISSUE, repo=str(init_client(tmp / "twin", bare)), now=1e12)

        with _route_claims(holder):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.ABANDONED

    def test_heartbeat_resyncs_a_marker_whose_own_beat_went_unrecorded(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        marker = ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )
        unrecorded = fleet_claim.heartbeat(claim, repo=str(holder))
        assert isinstance(unrecorded, fleet_claim.Claim)
        with patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.DISPATCHED
        assert marker.claim_ref_sha == ref_sha(bare, claim.ref) != claim.sha

    def test_an_old_code_beat_passes_and_the_next_beat_restores_the_lineage(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        marker = ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )
        old_code_beat = fleet_claim.heartbeat(replace(claim, lineage=""), repo=str(holder))
        assert isinstance(old_code_beat, fleet_claim.Claim)
        ImplementedIssueMarker.objects.filter(pk=marker.pk).update(claim_ref_sha=old_code_beat.sha)
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.SELF_REVIEWED)
        self.enterContext(_issue_remote(holder, bare))
        assert fleet_claim_wire.ticket_claim_loss(ticket, str(holder)) is None

        with patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        tip = fleet_claim.read_tip(_ISSUE, repo=str(holder))
        assert tip is not None
        assert tip.lineage == claim.lineage
        marker.refresh_from_db()
        assert marker.claim_ref_sha == tip.sha != old_code_beat.sha

    def test_a_pre_lineage_markers_beat_writes_no_lineage(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        marker = ImplementedIssueMarker.objects.create(issue_url=_ISSUE, overlay="acme", claim_ref_sha=claim.sha)

        with patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        tip = fleet_claim.read_tip(_ISSUE, repo=str(holder))
        marker.refresh_from_db()
        assert tip is not None
        assert marker.claim_ref_sha == tip.sha != claim.sha
        assert tip.lineage == marker.claim_lineage == ""

    def test_heartbeat_skips_a_declined_marker(self) -> None:
        """An operator let this one go — refreshing its claim keeps a sibling out."""
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder), ttl_seconds=100.0, now=1000.0)
        assert claim is not None
        ImplementedIssueMarker.objects.create(
            issue_url=_ISSUE,
            overlay="acme",
            claim_ref_sha=claim.sha,
            state=ImplementedIssueMarker.State.DECLINED,
        )
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)),
            patch("teatree.core.fleet.claim.time.time", return_value=1090.0),
        ):
            fleet_claim_wire.heartbeat_inflight_claims("acme")
        # Un-refreshed, the original claim expired at t=1100, so the rival takes it.
        assert fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), now=2000.0) is not None

    def test_heartbeat_leaves_a_completed_claim_to_lapse(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder), ttl_seconds=100.0, now=1000.0)
        assert claim is not None
        ImplementedIssueMarker.objects.create(
            issue_url=_ISSUE, overlay="acme", claim_ref_sha=claim.sha, state=ImplementedIssueMarker.State.COMPLETED
        )
        with patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(holder)):
            fleet_claim_wire.heartbeat_inflight_claims("acme")

        assert ref_sha(bare, claim.ref) == claim.sha

    def test_heartbeat_skips_a_marker_when_no_repo_resolves(self) -> None:
        marker = ImplementedIssueMarker.objects.create(issue_url=_ISSUE, overlay="acme", claim_ref_sha="a" * 40)
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: ""),
        ):
            fleet_claim_wire.heartbeat_inflight_claims("acme")
        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.DISPATCHED  # untouched, not abandoned

    def test_heartbeat_leaves_claim_when_infra_unreachable(self) -> None:
        tmp = _tempdir(self)
        client = init_client(tmp / "c", tmp / "absent.git")  # valid local repo, absent origin
        marker = ImplementedIssueMarker.objects.create(issue_url=_ISSUE, overlay="acme", claim_ref_sha="a" * 40)
        with (
            patch.object(fleet_claim_wire, "resolve_claim_repo", lambda _: str(client)),
        ):
            fleet_claim_wire.heartbeat_inflight_claims("acme")  # transient: leave for retry, never abandon
        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.DISPATCHED
        assert marker.claim_ref_sha == "a" * 40


#: A landed push, so a fence test observes the fence and never a push-refusal detour.
_LANDED = PushOutcome(ok=True, branch="feat", remote="origin", credential_source=CredentialSource.AMBIENT)


def _record_push(seen: list[dict[str, object]]) -> "Callable[..., PushOutcome]":
    def push(**kwargs: object) -> PushOutcome:
        seen.append(kwargs)
        return _LANDED

    return push


@pytest.mark.usefixtures("readable_ship_tree", "passed_change_checks")
class TestExecuteShipFence(TestCase):
    """B2: ``execute_ship`` re-fences and aborts (no push, no PR) under a stolen claim."""

    def test_push_and_open_aborts_without_pushing_when_claim_stolen(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.PR_OPENED)
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )
        with as_other_instance(tmp / "rival-data"):
            assert fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), now=1e12) is not None

        from teatree.core.runners.ship import ShipExecutor

        pushed: list[dict[str, object]] = []
        executor = ShipExecutor(ticket)
        with (
            _issue_remote(holder, bare),
            patch.object(ShipExecutor, "_check_branch_currency", return_value=None),
            patch("teatree.core.runners.ship.push_branch", side_effect=_record_push(pushed)),
        ):
            checkout = Worktree(ticket=ticket, repo_path=str(holder), branch="feat")
            result = executor._push_and_open(ticket, {}, cast("object", None), checkout)

        assert result.ok is False
        assert "another instance now holds the fleet claim ref" in result.detail
        assert pushed == []  # fenced CLOSED before the push — never pushed under a lost claim

    def test_re_fences_between_the_push_and_the_pr_open(self) -> None:
        # The push and the PR-open are two distinct outward writes; a claim stolen in
        # the gap between them must abort the ship BEFORE the create.
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.PR_OPENED)
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )

        from teatree.core.runners.ship import ShipExecutor

        def _steal_during_push(**_kw: object) -> PushOutcome:
            # a rival steals the claim in the gap between the push and the PR-open
            with as_other_instance(tmp / "rival-data"):
                fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), now=1e12)
            return _LANDED

        host = MagicMock()
        host.current_user.return_value = "souliane"
        host.is_assignable.return_value = False
        executor = ShipExecutor(ticket)
        with (
            _issue_remote(holder, bare),
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"acme": CommandOverlay()}),
            patch.object(ShipExecutor, "_check_branch_currency", return_value=None),
            patch("teatree.core.runners.ship.push_branch", side_effect=_steal_during_push),
        ):
            checkout = Worktree(ticket=ticket, repo_path=str(holder), branch="feat")
            result = executor._push_and_open(ticket, {}, host, checkout)

        assert result.ok is False
        assert "another instance now holds the fleet claim ref" in result.detail


class TestEnsurePrFence(TestCase):
    """B3: the orphan-branch PR-create is fenced under a stolen claim."""

    def test_orphan_pr_gate_blocks_under_a_lost_claim(self) -> None:
        tmp = _tempdir(self)
        bare = init_bare(tmp / "o.git")
        holder = init_client(tmp / "holder", bare)
        thief = init_client(tmp / "thief", bare)
        claim = fleet_claim.acquire(_ISSUE, repo=str(holder))
        assert claim is not None
        ticket = Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=Ticket.State.SELF_REVIEWED)
        ImplementedIssueMarker.objects.cache_from_fleet_claim(
            _ISSUE, "acme", claim_ref_sha=claim.sha, claimed_by_instance=claim.instance_id, claim_lineage=claim.lineage
        )
        with as_other_instance(tmp / "rival-data"):
            assert fleet_claim.steal_if_expired(_ISSUE, repo=str(thief), now=1e12) is not None

        from teatree.core.management.commands._ensure_pr import _owning_ticket_pre_create_gate

        with (
            _issue_remote(holder, bare),
            patch("teatree.core.management.commands._ensure_pr.check_pr_budget"),
            patch("teatree.core.management.commands._ensure_pr.evaluate_ship_diff_gates", return_value=None),
        ):
            result = _owning_ticket_pre_create_gate(
                ticket, "souliane/teatree", str(holder), "feat", cast("object", None)
            )

        assert result is not None
        assert "refusing to open a PR" in result["error"]
        assert "another instance now holds the fleet claim ref" in result["error"]
