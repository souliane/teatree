"""A product merge request that changes an e2e spec is signed for merge only once the spec ran on its leg."""

import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from teatree.approvals.owner_receipts import signed
from teatree.backends.github.client import GitHubCodeHost
from teatree.backends.github.merge_reads import GitHubMergeReads
from teatree.core.backend_protocols import CHANGED_PATHS_UNAVAILABLE, CodeHostBackend
from teatree.core.gates.e2e_waiver import record_e2e_waiver
from teatree.core.management.commands._clear_preflight import clear_preflight_refusal
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.merge.ticket_gates import merge_e2e_refusal
from teatree.core.models import E2EBypassApproval, E2eMandatoryRun, PullRequest, Worktree
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.forge_writer.owner_request import MergeOptions, OwnerRequest, Verb
from teatree.forge_writer.receipt_seal import ReceiptSealError
from teatree.merge_gates.merge_e2e import release_armed_merge
from teatree.merge_gates.merge_guard_data import MergeContext
from teatree.merge_gates.merge_rule_reads import ForgeMergeRuleReads
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.pr_ref import PrRef
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._overlay_hooks import StubOverlay
from tests._owner_verb_kit import OWNER, PRODUCT, receipt_keys
from tests.teatree_core.test_changed_spec_needs_its_lane_leg import (
    CLIENT,
    PAGE_OBJECT,
    SMOKE_LEG,
    SMOKE_SPEC,
    TEST_PLAN,
    Scene,
    feature_checkout,
)

pytestmark = pytest.mark.usefixtures("e2e_scene")

IID = 64
MR_URL = f"https://gitlab.com/{CLIENT}/-/merge_requests/{IID}"
SECONDARY_SPEC = "browser/scenarios/application.spec.ts"


class _SecondaryOverlay(StubOverlay):
    @staticmethod
    def mandatory_e2e_repo_slugs() -> tuple[str, ...]:
        return (PRODUCT,)

    @staticmethod
    def e2e_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
        return tuple(path for path in changed_files if path == SECONDARY_SPEC)


def _added(path: str) -> dict[str, object]:
    return {"new_path": path, "old_path": path, "new_file": True, "deleted_file": False}


def _deleted(path: str) -> dict[str, object]:
    return {"new_path": path, "old_path": path, "new_file": False, "deleted_file": True}


class _UnreadableChanges(FakeMergeRequest):
    def changes(self) -> list[dict[str, object]]:
        raise httpx.ConnectError(self.url)


@contextmanager
def _merge_request_showing(merge_request: FakeMergeRequest) -> Generator[None]:
    with receipt_keys(), patch.object(GitLabMergeRequest, "for_url", return_value=merge_request):
        yield


def _merge_receipt(head: str, project: str = CLIENT) -> OwnerRequest:
    return signed(OwnerRequest(Verb.MERGE, project, IID, head, OWNER, merge=MergeOptions("feat: x", "feat: x")))


def _unowned_unless(scene: Scene, *, owned: bool) -> None:
    if not owned:
        PullRequest.objects.filter(ticket=scene.ticket).delete()


@pytest.mark.django_db
class TestGitHubChangedPathsAtMerge:
    @pytest.mark.parametrize(
        ("entry", "refusal", "paths"),
        [
            (
                {
                    "filename": "docs/old.md",
                    "previous_filename": "libs/feature/src/lib/page.component.html",
                    "status": "renamed",
                },
                "e2e spec",
                ["docs/old.md", "libs/feature/src/lib/page.component.html"],
            ),
            ({"status": "modified"}, "DID NOT RUN", [CHANGED_PATHS_UNAVAILABLE]),
        ],
    )
    def test_github_merge_and_receipt_read_the_same_changed_paths(
        self, tmp_path: Path, entry: dict[str, str], refusal: str, paths: list[str]
    ) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        ref = PrRef(CLIENT, IID, "github")
        pull = GitHubPullRequest(f"https://github.com/{CLIENT}/pull/{IID}", CLIENT, IID, TOKEN)
        fake = FakeGitHub()
        fake.answer("GET", f"/repos/{CLIENT}/pulls/{IID}", {"state": "open", "head": {"sha": head}})
        fake.answer("GET", f"/repos/{CLIENT}/pulls/{IID}/files?per_page=100", [{"filename": "README.md"}, entry])
        expected = paths if paths == [CHANGED_PATHS_UNAVAILABLE] else ["README.md", *paths]
        query = CodeHostQuery(ref, GitHubCodeHost(token=TOKEN))
        with (
            fake.serving(),
            receipt_keys(),
            patch.object(GitHubPullRequest, "for_url", return_value=pull),
            patch("teatree.core.merge.execution.assert_merge_provenance_trusted"),
            patch("teatree.core.merge.execution.assert_review_verdict_gate"),
            patch("teatree.core.merge.execution.assert_no_active_review_lock"),
            patch("teatree.core.gates.merge_quality_gate.assert_merge_quality_verdict"),
        ):
            with pytest.raises(MergePreconditionError, match=refusal):
                execute_bound_merge(ref=ref, expected_head_oid=head, query=query)
            with pytest.raises(ReceiptSealError, match=refusal):
                signed(
                    OwnerRequest(
                        Verb.MERGE, CLIENT, IID, head, OWNER, forge="github", merge=MergeOptions("feat: x", "feat: x")
                    )
                )
            assert GitHubMergeReads(TOKEN).fetch_pr_changed_paths(slug=CLIENT, pr_id=IID) == expected


@pytest.mark.django_db
class TestTheMergeIsSignedOnlyWhenTheChangedSpecRan:
    def test_owned_clear_and_merge_hold_a_frontend_change_under_an_empty_repo_scope(self, tmp_path: Path) -> None:
        screen = "libs/feature/src/lib/page.component.html"
        scene = Scene(tmp_path, spec=screen)
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=()):
            refusal = merge_e2e_refusal(
                scene.ticket, PrRef(CLIENT, IID), scene.forge.head, lambda: sorted([screen, PAGE_OBJECT, TEST_PLAN])
            )

            assert refusal
            assert scene.merge_loop_clear_refusal() == refusal

    def test_an_unowned_merge_cannot_skip_a_registered_spec_outside_the_globs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = "tests/checkout.spec.ts"
        scene = Scene(tmp_path, spec=spec)
        _unowned_unless(scene, owned=False)
        monkeypatch.setattr(type(get_overlay(scene.ticket.overlay)), "spec_paths", staticmethod(lambda: (spec,)))

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(spec)])),
            pytest.raises(ReceiptSealError, match=re.escape(spec)),
        ):
            _merge_receipt(scene.forge.head)

    def test_a_changed_spec_with_no_run_is_not_signed_naming_its_leg(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])),
            pytest.raises(ReceiptSealError, match=re.escape(SMOKE_LEG.label)),
        ):
            _merge_receipt(scene.forge.head)

    def test_a_green_run_on_the_tenants_dev_is_signed(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")

        with _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])):
            assert _merge_receipt(scene.forge.head).receipt is not None

    def test_a_merge_request_no_ticket_owns_is_not_signed_when_it_changes_a_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        _unowned_unless(scene, owned=False)

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])),
            pytest.raises(ReceiptSealError, match=f"no ticket owns.*{SMOKE_SPEC}"),
        ):
            _merge_receipt(scene.forge.head)

    def test_an_unowned_request_uses_the_spec_classifier_of_the_overlay_covering_its_repo(self) -> None:
        head = "b" * 40
        request = FakeMergeRequest(
            f"https://gitlab.com/{PRODUCT}/-/merge_requests/{IID}", head=head, diffs=[_added(SECONDARY_SPEC)]
        )

        with (
            patch(
                "teatree.core.overlay_loader._discover_overlays",
                return_value={FACTORY_OVERLAY: DefaultOverlay(), "secondary": _SecondaryOverlay()},
            ),
            _merge_request_showing(request),
            pytest.raises(ReceiptSealError, match=f"no ticket owns.*{SECONDARY_SPEC}"),
        ):
            _merge_receipt(head, PRODUCT)

    def test_a_merge_request_no_ticket_owns_is_signed_when_it_changes_no_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        _unowned_unless(scene, owned=False)

        with _merge_request_showing(
            FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added("src/app/order.component.ts")])
        ):
            assert _merge_receipt(scene.forge.head).receipt is not None

    def test_a_merge_request_outside_the_e2e_scope_is_signed_whatever_spec_path_it_changes(self) -> None:
        elsewhere = FakeMergeRequest(f"https://gitlab.com/{PRODUCT}/-/merge_requests/{IID}", diffs=[_added(SMOKE_SPEC)])

        with _merge_request_showing(elsewhere):
            assert _merge_receipt("a" * 40, PRODUCT).receipt is not None

    @pytest.mark.parametrize("owned", [True, False])
    def test_a_diff_the_forge_cannot_give_is_not_signed(self, tmp_path: Path, *, owned: bool) -> None:
        scene = Scene(tmp_path)
        _unowned_unless(scene, owned=owned)

        with (
            _merge_request_showing(_UnreadableChanges(MR_URL, head=scene.forge.head)),
            pytest.raises(ReceiptSealError, match="DID NOT RUN"),
        ):
            _merge_receipt(scene.forge.head)

    @pytest.mark.parametrize("owned", [True, False])
    def test_a_diff_the_forge_gives_empty_is_not_signed(self, tmp_path: Path, *, owned: bool) -> None:
        scene = Scene(tmp_path)
        _unowned_unless(scene, owned=owned)

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[])),
            pytest.raises(ReceiptSealError, match="DID NOT RUN"),
        ):
            _merge_receipt(scene.forge.head)

    def test_a_diff_the_forge_cannot_give_is_not_signed_by_a_run_of_another_tenant(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenantd", target="dev")

        with (
            _merge_request_showing(_UnreadableChanges(MR_URL, head=scene.forge.head)),
            pytest.raises(ReceiptSealError, match="DID NOT RUN"),
        ):
            _merge_receipt(scene.forge.head)

    def test_a_diff_the_forge_cannot_give_is_signed_under_a_waiver_standing_at_the_head(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        assert record_e2e_waiver(scene.ticket, head, approver="an-admin", reason="the tenant is down")

        with _merge_request_showing(_UnreadableChanges(MR_URL, head=scene.forge.head)):
            assert _merge_receipt(head).receipt is not None

    @pytest.mark.parametrize("owned", [True, False])
    def test_a_spec_the_merge_request_deletes_needs_no_run(self, tmp_path: Path, *, owned: bool) -> None:
        scene = Scene(tmp_path)
        _unowned_unless(scene, owned=owned)

        with _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_deleted(SMOKE_SPEC)])):
            assert _merge_receipt(scene.forge.head).receipt is not None

    def test_a_waiver_the_clear_already_spent_at_the_head_is_signed(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        assert record_e2e_waiver(scene.ticket, head, approver="an-admin", reason="the tenant is down")
        assert E2EBypassApproval.consume(scene.ticket, head) is not None

        with _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])):
            assert _merge_receipt(head).receipt is not None

    def test_the_merge_rule_judgement_leaves_a_standing_waiver_unspent(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        assert record_e2e_waiver(scene.ticket, head, approver="an-admin", reason="the tenant is down")
        ctx = MergeContext(
            mr_title="feat: x",
            mr_description="",
            target_branch="main",
            repo_name="client",
            ticket_review_state="approved",
            channel_name="",
            mr_url=MR_URL,
            mr_iid=str(IID),
            has_blockers=False,
            head_sha=head,
        )

        with _merge_request_showing(FakeMergeRequest(MR_URL, head=head, diffs=[_added(SMOKE_SPEC)])):
            judged = [ForgeMergeRuleReads.e2e_refusal(ctx) for _ in range(2)]

        assert judged == ["", ""]
        assert E2EBypassApproval.consume(scene.ticket, head) is not None


@pytest.mark.django_db
class TestAuthoritativeMergeRequestScopeAndCurrentFailures:
    @staticmethod
    def _bugs_scene(tmp_path: Path, *, unrelated_checkout: bool) -> Scene:
        scene = Scene(tmp_path)
        scene.ticket.issue_url = "https://gitlab.com/example-group/tracker/-/work_items/20"
        scene.ticket.save(update_fields=["issue_url"])
        Worktree.objects.filter(ticket=scene.ticket).delete()
        if unrelated_checkout:
            backend = feature_checkout(tmp_path / "backend", {"app/service.py": "pass"})
            Worktree.objects.create(
                overlay="t3-teatree",
                ticket=scene.ticket,
                repo_path="example-product",
                branch="feature",
                extra={"worktree_path": str(backend.root)},
            )
        return scene

    @pytest.mark.parametrize("unrelated_checkout", [False, True])
    def test_an_owned_product_spec_is_not_signed_when_only_its_bugs_home_and_unrelated_checkout_remain(
        self, tmp_path: Path, *, unrelated_checkout: bool
    ) -> None:
        scene = self._bugs_scene(tmp_path, unrelated_checkout=unrelated_checkout)

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])),
            pytest.raises(ReceiptSealError, match=SMOKE_SPEC),
        ):
            _merge_receipt(scene.forge.head)

    @pytest.mark.parametrize("unrelated_checkout", [False, True])
    def test_implicit_clear_cannot_judge_an_client_spec_from_a_tracker_home_without_its_client_checkout(
        self, tmp_path: Path, *, unrelated_checkout: bool
    ) -> None:
        scene = self._bugs_scene(tmp_path, unrelated_checkout=unrelated_checkout)

        refusal = scene.merge_loop_clear_refusal()

        assert refusal is not None
        assert "DID NOT RUN" in refusal

    @pytest.mark.parametrize("head_moves", [False, True])
    def test_clear_of_a_ticket_adopted_from_the_mr_reads_its_reviewed_diff_without_a_checkout(
        self, tmp_path: Path, *, head_moves: bool
    ) -> None:
        scene = self._bugs_scene(tmp_path, unrelated_checkout=False)
        scene.ticket.issue_url = f"{MR_URL}#renovate-fix"
        scene.ticket.save(update_fields=["issue_url"])
        head = scene.forge.head
        host = Mock(spec=CodeHostBackend)
        host.fetch_live_head_sha.side_effect = [head, "e" * 40 if head_moves else head]
        host.get_pr_diff.return_value = [_added("README.md")]
        with patch("teatree.core.forge_host_factory.code_host_for_url", return_value=host):
            refusal = scene.merge_loop_clear_refusal()
        if head_moves:
            assert refusal
            assert "DID NOT RUN" in refusal
        else:
            assert refusal is None
        host.get_pr_diff.assert_called_once_with(repo=CLIENT, pr_iid=IID)

    def test_plan_only_carry_cannot_sign_a_merge_after_that_heads_actual_run_failed(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")
        scene.forge.commit({TEST_PLAN: "a revised explanation"})
        with _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])):
            assert _merge_receipt(scene.forge.head).receipt is not None
        E2eMandatoryRun.record_evidence(
            ticket=scene.ticket,
            head_sha=scene.forge.head,
            spec=SMOKE_SPEC,
            evidence=E2eRunEvidence(result="red", target="dev", tenant="tenanta", posted_url=f"{MR_URL}#note_6001"),
        )

        with (
            _merge_request_showing(FakeMergeRequest(MR_URL, head=scene.forge.head, diffs=[_added(SMOKE_SPEC)])),
            pytest.raises(ReceiptSealError, match=SMOKE_SPEC),
        ):
            _merge_receipt(scene.forge.head)

    @pytest.mark.parametrize("unrelated_checkout", [False, True])
    def test_explicit_ticket_clear_keeps_the_actual_client_repository_without_its_checkout(
        self, tmp_path: Path, *, unrelated_checkout: bool
    ) -> None:
        scene = self._bugs_scene(tmp_path, unrelated_checkout=unrelated_checkout)

        refusal = clear_preflight_refusal(scene.forge.head, scene.ticket, slug=CLIENT, pr_id=IID)

        assert refusal is not None
        assert "DID NOT RUN" in refusal
        assert CLIENT in refusal

    @pytest.mark.parametrize("explicit_ticket", [False, True])
    def test_an_absolute_unrelated_checkout_cannot_supply_a_configured_client_merge_requests_diff(
        self, tmp_path: Path, *, explicit_ticket: bool
    ) -> None:
        scene = self._bugs_scene(tmp_path, unrelated_checkout=True)
        worktree = Worktree.objects.get(ticket=scene.ticket)
        worktree.repo_path = worktree.checkout_path
        worktree.save(update_fields=["repo_path"])

        refusal = clear_preflight_refusal(
            scene.forge.head, scene.ticket if explicit_ticket else None, slug=CLIENT, pr_id=IID
        )

        assert refusal is not None
        assert "DID NOT RUN" in refusal
        assert CLIENT in refusal


@pytest.mark.django_db
class TestMergeOfASurvivingAndADeletedSpec:
    def test_the_armed_merge_excludes_only_the_deleted_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")
        head = scene.forge.head
        entries = [_added(SMOKE_SPEC), _deleted(SMOKE_SPEC.replace("milestone", "old"))]
        mr = FakeMergeRequest(MR_URL, head=head, joining_train=True, diffs=entries)
        with _merge_request_showing(mr):
            assert release_armed_merge(MR_URL) == ""
            assert mr.writes == []

    def test_the_direct_merge_excludes_only_the_deleted_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")
        head = scene.forge.head
        entries = [_added(SMOKE_SPEC), _deleted(SMOKE_SPEC.replace("milestone", "old"))]

        class PassedTicketGatesError(Exception):
            pass

        forge = GitLabApiStub(sha=head)
        with (
            patch_gitlab(forge),
            patch.object(forge, "get_json_paginated", return_value=entries),
            patch("teatree.core.merge.execution.assert_merge_provenance_trusted"),
            patch("teatree.core.merge.execution.assert_review_verdict_gate"),
            patch("teatree.core.merge.execution.assert_no_active_review_lock"),
            patch("teatree.core.gates.merge_quality_gate.assert_merge_quality_verdict"),
            patch("teatree.core.gates.anti_vacuity_gate.check_anti_vacuity_attestation"),
            patch("teatree.core.gates.rubric_gate.check_rubric_satisfied"),
            patch("teatree.core.merge.execution.assert_not_draft", side_effect=PassedTicketGatesError),
            pytest.raises(PassedTicketGatesError),
        ):
            execute_bound_merge(ref=PrRef(CLIENT, IID), expected_head_oid=head)
