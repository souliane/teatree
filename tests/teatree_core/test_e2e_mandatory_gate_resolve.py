"""Resolver building ``GateInputs`` from a ticket.

``resolve_gate_inputs`` is the wiring seam the ship-gate and §17.4 CLEAR call:
it asks the active overlay to classify the diff and binds to the reviewed head
SHA. The pure gate decision is tested separately; this verifies the classifier
verdict is attached to the right tree.
"""

from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import bypass_is_allowed, resolve_gate_inputs
from teatree.core.gates.e2e_repo_scope import covers_repo
from teatree.core.management.commands._clear_repository_scope import _has_repo_scope
from teatree.core.merge.ticket_gates import merge_e2e_refusal
from teatree.core.model_registries import _mandatory_e2e_review
from teatree.core.models import E2eMandatoryRun, Ticket
from teatree.core.overlays.review import ReviewHooks
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError
from tests._overlay_hooks import StubOverlay

_SHA = "1" * 40


def _unreadable_diff() -> list[str]:
    raise CommandFailedError(["git", "diff"], 128, "", "fatal: bad revision 'origin/main...HEAD'")


class _ImpactingReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        return bool(changed_files)


class _ImpactingOverlay(_ImpactingReview, StubOverlay):
    pass


class _SafeReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        return False


class _SafeOverlay(_SafeReview, StubOverlay):
    pass


class _RepoExemptReview(ReviewHooks):
    """Impacting on every path, yet declaring one repo free of display surface."""

    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        _ = changed_files
        return True

    def mandatory_e2e_exempt_repo_slugs(self) -> tuple[str, ...]:
        return ("acme-eng/skills",)


class _RepoExemptOverlay(_RepoExemptReview, StubOverlay):
    pass


class _RepoScopedReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        return bool(changed_files)

    def mandatory_e2e_repo_slugs(self) -> tuple[str, ...]:
        return ("acme/web",)


class _RepoScopedOverlay(_RepoScopedReview, StubOverlay):
    pass


class _OverlappingReview(_RepoScopedReview):
    def mandatory_e2e_exempt_repo_slugs(self) -> tuple[str, ...]:
        return ("acme/web",)


class _OverlappingOverlay(_OverlappingReview, StubOverlay):
    pass


class _NoBypassReview(_ImpactingReview):
    def e2e_bypass_allowed(self) -> bool:
        return False


class _NoBypassOverlay(_NoBypassReview, StubOverlay):
    pass


class TestResolveGateInputs(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/30", overlay="t3-teatree")

    def test_impacting_overlay_marks_inputs_impacting(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=lambda: ["app/views.py"], head_sha=_SHA)
        assert inputs.display_impacting is True
        assert inputs.head_sha == _SHA

    def test_safe_overlay_marks_inputs_non_impacting(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SafeOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=lambda: ["app/views.py"], head_sha=_SHA)
        assert inputs.display_impacting is False

    def test_an_unresolvable_overlay_propagates_the_failed_read(self) -> None:
        with (
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", side_effect=ImproperlyConfigured("no overlay")),
            pytest.raises(ImproperlyConfigured, match=r"[Oo]verlay"),
        ):
            resolve_gate_inputs(self.ticket, read_diff=lambda: ["app/tests/test_x.py"], head_sha=_SHA)


class TestWhetherTheOverlayAcceptsABypass(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/32", overlay="t3-teatree")

    def test_an_overlay_that_rules_the_bypass_out_marks_the_inputs(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_NoBypassOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=lambda: ["app/views.py"], head_sha=_SHA)

        assert inputs.display_impacting is True
        assert inputs.bypass_allowed is False

    def test_an_unreadable_diff_keeps_the_bypass_ruled_out(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_NoBypassOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=_unreadable_diff, head_sha=_SHA)

        assert "bad revision" in inputs.unread_diff
        assert inputs.bypass_allowed is False

    def test_an_overlay_that_says_nothing_accepts_the_bypass(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=lambda: ["app/views.py"], head_sha=_SHA)

        assert inputs.bypass_allowed is True

    def test_an_overlay_that_cannot_be_loaded_cannot_authorize_a_bypass(self) -> None:
        with (
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", side_effect=ImproperlyConfigured("no overlay")),
            pytest.raises(ImproperlyConfigured, match=r"[Oo]verlay"),
        ):
            bypass_is_allowed(self.ticket)


class TestUnreadableDiff(TestCase):
    """A diff that could not be read is presumed impacting and says so; it is never an empty diff."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/31", overlay="t3-teatree")

    def test_an_unreadable_diff_is_presumed_impacting_even_for_a_safe_overlay(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SafeOverlay()):
            inputs = resolve_gate_inputs(self.ticket, read_diff=_unreadable_diff, head_sha=_SHA)

        assert inputs.display_impacting is True
        assert "bad revision" in inputs.unread_diff

    def test_a_repo_without_display_surface_reads_no_diff(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.example.com/acme-eng/skills/-/work_items/46")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_RepoExemptOverlay()):
            inputs = resolve_gate_inputs(ticket, read_diff=_unreadable_diff, head_sha=_SHA)

        assert inputs.display_impacting is False
        assert inputs.unread_diff == ""


class TestRepoLevelExemption(TestCase):
    """A repo with no display surface passes before the per-path classifier runs.

    Every case here uses an overlay whose classifier answers impacting for any
    path, so a ``False`` verdict can only come from the repo declaration — and
    the non-exempt cases prove the declaration is not simply disabling the gate.
    """

    def _verdict(self, issue_url: str) -> bool:
        ticket = Ticket.objects.create(issue_url=issue_url, overlay="t3-teatree")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_RepoExemptOverlay()):
            return resolve_gate_inputs(ticket, read_diff=lambda: ["evals/x.json"], head_sha=_SHA).display_impacting

    def test_a_ticket_on_the_declared_repo_is_not_impacting(self) -> None:
        assert self._verdict("https://gitlab.example.com/acme-eng/skills/-/work_items/44") is False

    def test_a_merge_request_url_resolves_to_the_same_repo(self) -> None:
        assert self._verdict("https://gitlab.example.com/acme-eng/skills/-/merge_requests/139") is False

    def test_a_sibling_repo_in_the_same_namespace_is_not_exempt(self) -> None:
        assert self._verdict("https://gitlab.example.com/acme-eng/product/-/issues/44") is True

    def test_an_unparsable_issue_url_yields_no_slug_and_stays_impacting(self) -> None:
        assert self._verdict("https://gitlab.example.com/acme-eng/skills") is True

    def test_an_overlay_declaring_nothing_stays_impacting(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.example.com/acme-eng/skills/-/work_items/45")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            inputs = resolve_gate_inputs(ticket, read_diff=lambda: ["evals/x.json"], head_sha=_SHA)

        assert inputs.display_impacting is True


class TestMandatoryE2EScope(TestCase):
    def _resolve(self, issue_url: str, *, unreadable: bool = False) -> bool:
        ticket = Ticket.objects.create(issue_url=issue_url, overlay="t3-teatree")
        read_diff = _unreadable_diff if unreadable else lambda: ["app/views.py"]
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_RepoScopedOverlay()):
            inputs = resolve_gate_inputs(ticket, read_diff=read_diff, head_sha=_SHA)
        return inputs.display_impacting

    def test_repo_outside_declared_scope_skips_unreadable_diff(self) -> None:
        assert self._resolve("https://github.com/acme/api/issues/1", unreadable=True) is False

    def test_repo_inside_declared_scope_uses_path_classifier(self) -> None:
        assert self._resolve("https://github.com/acme/web/issues/1") is True

    def test_gitlab_merge_request_outside_declared_scope_skips_unreadable_diff(self) -> None:
        assert self._resolve("https://gitlab.acme.example/acme/api/-/merge_requests/9", unreadable=True) is False

    def test_unparsable_issue_url_uses_path_classifier(self) -> None:
        assert self._resolve("https://github.com/acme/api") is True

    def test_absent_issue_url_uses_path_classifier(self) -> None:
        assert self._resolve("") is True

    def test_explicit_exemption_still_wins_inside_declared_scope(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/acme/web/issues/2", overlay="t3-teatree")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_OverlappingOverlay()):
            inputs = resolve_gate_inputs(ticket, read_diff=_unreadable_diff, head_sha=_SHA)
        assert inputs.display_impacting is False

    def test_missing_slug_checks_the_scope_and_uses_the_path_classifier(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.acme.example/acme/api", overlay="t3-teatree")
        overlay = _RepoScopedOverlay()
        with (
            patch.object(overlay, "mandatory_e2e_repo_slugs", return_value=("acme/web",)) as scope_hook,
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=overlay),
        ):
            inputs = resolve_gate_inputs(ticket, read_diff=lambda: ["app/views.py"], head_sha=_SHA)
        assert inputs.display_impacting is True
        scope_hook.assert_called_once()

    def test_scope_hook_defaults_empty(self) -> None:
        assert ReviewHooks().mandatory_e2e_repo_slugs() == ()


class TestCoreRepoWithoutE2EProducer(TestCase):
    def test_real_t3_teatree_overlay_does_not_require_customer_display_e2e(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://github.com/souliane/teatree/issues/1967",
            overlay="t3-teatree",
        )

        inputs = resolve_gate_inputs(ticket, read_diff=lambda: ["src/teatree/core/views/home.py"], head_sha=_SHA)

        assert inputs.display_impacting is False

    def test_a_teatree_ticket_without_a_readable_diff_is_not_impacting(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://github.com/souliane/teatree/issues/4929",
            overlay="t3-teatree",
        )

        inputs = resolve_gate_inputs(ticket, read_diff=_unreadable_diff, head_sha=_SHA)

        assert inputs.display_impacting is False
        assert inputs.unread_diff == ""


class TestMergeScope(TestCase):
    def test_both_merge_routes_honor_the_declared_exemption(self) -> None:
        overlay = _OverlappingOverlay()
        ref = PrRef("acme/web", 34)
        ticket = Ticket.objects.create(overlay="test")
        with (
            patch("teatree.core.merge.ticket_gates.registered_overlays", return_value=[overlay]),
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=overlay),
        ):
            for owner in (ticket, None):
                assert merge_e2e_refusal(owner, ref, _SHA, None) == ""

    def test_project_membership_keeps_the_full_declared_identity(self) -> None:
        overlay = _RepoScopedOverlay()
        with patch.object(overlay, "mandatory_e2e_repo_slugs", return_value=("docs/site",)):
            assert covers_repo(overlay, "docs/site")
            assert not covers_repo(overlay, "docs/handbook")
            assert not covers_repo(overlay, "")

    def test_an_unresolvable_overlay_holds_even_a_published_green_run(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        ticket.overlay = "absent"
        E2eMandatoryRun.record(
            ticket=ticket, head_sha=_SHA, spec="other.spec.ts", result="green", posted_url="https://example.test/1"
        )
        assert "DID NOT RUN" in merge_e2e_refusal(ticket, PrRef("acme/web", 34), _SHA, lambda: ["e2e/app.spec.ts"])

    def test_clear_and_scheduling_distinguish_empty_scope_from_a_missing_overlay(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": _SafeOverlay()}):
            assert not _has_repo_scope(ticket.overlay)
            assert _mandatory_e2e_review(ticket) is None
            ticket.overlay = "absent"
            for read in (lambda: _has_repo_scope(ticket.overlay), lambda: _mandatory_e2e_review(ticket)):
                with pytest.raises(ImproperlyConfigured, match=r"[Oo]verlay"):
                    read()
