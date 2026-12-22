"""A factory merge request that changes an e2e spec is refused until the spec ran on its leg: any tenant, dev or qa."""

import os
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from teatree.core.gates.merge_quality_gate import build_merge_quality_contract
from teatree.core.management.commands import _clear_preflight, _e2e_resolvers
from teatree.core.management.commands._clear_preflight import clear_preflight_refusal
from teatree.core.management.commands._test_plan.evidence_post import post_evidence
from teatree.core.management.commands._test_plan.evidence_request import EvidencePost
from teatree.core.modelkit.e2e_lane import SPEC_TARGETS, E2eLane, SpecLeg
from teatree.core.models import E2eMandatoryRun, MergeClear, PullRequest, ReviewVerdict, Ticket, Worktree
from teatree.core.models.e2e_blocked_outside import blocked_outside_at, record_block
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.overlay_loader import get_overlay
from teatree.utils.url_slug import pr_ref_from_url
from tests._evidence_note_forge import BOT, NoteForge, note_forge
from tests._git_forge_fixtures import GitForge
from tests._gitlab_merge_stub import RepoKeyedGitLabClient, patch_gitlab
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, serving_e2e_requests
from tests._uv_stub import executable
from tests.teatree_core.test_evidence_note_render import FakeHost, posting_as_the_authoring_bot

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

pytestmark = pytest.mark.usefixtures("e2e_scene")

CLIENT = "example-group/example-client"
NOTE = f"https://gitlab.com/{CLIENT}/-/merge_requests/64#note_6001"
SMOKE_SPEC = "e2e/playwright/shop/tests/smoke/tooltip.spec.ts"
SMOKE_LEG = SpecLeg(SMOKE_SPEC, "", SPEC_TARGETS)
PAGE_OBJECT = "e2e/pages/shop/CartSummarySection.ts"
TEST_PLAN = "test-plans/tooltip.md"
TRANSLATIONS = "example-group/example-translations"
TRANSLATIONS_MR = 55


def feature_checkout(root: Path, files: dict[str, str | None]) -> GitForge:
    forge = GitForge(root)
    forge.commit({"README.txt": "base"})
    forge.checkout("feature", new=True)
    forge.commit(files)
    forge._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
    forge._git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return forge


class Scene:
    """A ticket whose merge request adds one spec, its page object and its test plan, and no application code."""

    def __init__(self, tmp_path: Path, *, spec: str = SMOKE_SPEC) -> None:
        self.spec = spec
        self.forge = feature_checkout(tmp_path / "checkout", {spec: "spec", PAGE_OBJECT: "page", TEST_PLAN: "plan"})
        self.ticket = planned_ticket(Ticket.State.TESTED)
        self.ticket.issue_url = f"https://gitlab.com/{CLIENT}/-/work_items/20"
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        PullRequest.objects.create(
            ticket=self.ticket, overlay="t3-teatree", url=NOTE.split("#", maxsplit=1)[0], repo=CLIENT, iid="64"
        )
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )

    def record_green(self, *, tenant: str, target: str, spec: str | None = None) -> None:
        evidence = E2eRunEvidence(result="green", posted_url=NOTE, target=target, tenant=tenant)
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket, head_sha=self.forge.head, spec=spec or self.spec, evidence=evidence
        )

    def record_lane(
        self,
        lane: str,
        target: str,
        *,
        spec: str | None = None,
        result: str = "green",
        note: str = NOTE,
    ) -> None:
        ref = pr_ref_from_url(note.split("#", maxsplit=1)[0])
        assert ref is not None
        receipt = E2eLaneReceipt.objects.create(
            host=ref.host,
            repo=ref.slug,
            head_sha=self.forge.head,
            spec=spec or self.spec,
            lane=lane,
            tenant="widget",
            target=target,
            result=result,
            posted_url=note,
        )
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=receipt.head_sha,
            spec=receipt.spec,
            evidence=E2eRunEvidence(
                result=result, posted_url=note, target=target, tenant=receipt.tenant, lane=lane, receipt=receipt
            ),
        )

    def clear_refusal(self) -> str | None:
        return clear_preflight_refusal(self.forge.head, self.ticket)

    def merge_loop_clear_refusal(self) -> str | None:
        return clear_preflight_refusal(self.forge.head, None, slug=CLIENT, pr_id=64)

    def add_translations_merge_request(self, tmp_path: Path, files: dict[str, str | None] | None = None) -> GitForge:
        translations = feature_checkout(tmp_path / "translations", files or {"locales/de.json": "de"})
        PullRequest.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{TRANSLATIONS}/-/merge_requests/{TRANSLATIONS_MR}",
            repo=TRANSLATIONS,
            iid=str(TRANSLATIONS_MR),
        )
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-translations",
            branch="feature",
            extra={"worktree_path": str(translations.root)},
        )
        return translations

    def last_shipped_from(self, checkout: GitForge) -> None:
        self.ticket.merge_extra(set_keys={"ship_invoking_path": str(checkout.root)})

    @staticmethod
    def translations_clear_refusal(translations: GitForge, slug: str = TRANSLATIONS) -> str | None:
        return clear_preflight_refusal(translations.head, None, slug=slug, pr_id=TRANSLATIONS_MR)


@pytest.mark.django_db
class TestTheClearNeedsTheSpecsLaneLeg:
    def test_a_registered_spec_in_a_test_only_diff_needs_its_lane(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = "tests/checkout.spec.ts"
        scene = Scene(tmp_path, spec=spec)
        scene.forge.commit({PAGE_OBJECT: None, TEST_PLAN: None})
        overlay = type(get_overlay(scene.ticket.overlay))
        monkeypatch.setattr(overlay, "spec_paths", staticmethod(lambda: (spec,)))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda _spec: "checkout"))
        monkeypatch.setattr(overlay, "e2e_lanes", staticmethod(lambda: {"checkout": E2eLane(targets=SPEC_TARGETS)}))

        refusal = scene.merge_loop_clear_refusal()
        assert refusal is not None
        assert f"{spec} [checkout]" in refusal
        assert "pr post-test-plan <mr-iid> --files <lane.evidence.json>" in refusal
        assert "lifecycle record-e2e-run" in refusal
        assert "write-test-plan" not in refusal

    def test_opening_the_mr_queues_the_registered_test_only_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = "tests/checkout.spec.ts"
        scene = Scene(tmp_path, spec=spec)
        scene.forge.commit({PAGE_OBJECT: None, TEST_PLAN: None})
        overlay = type(get_overlay(scene.ticket.overlay))
        monkeypatch.setattr(overlay, "classify_customer_display_impact", staticmethod(lambda _changed: False))
        monkeypatch.setattr(overlay, "spec_paths", staticmethod(lambda: (spec,)))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda _spec: "checkout"))
        monkeypatch.setattr(overlay, "e2e_lanes", staticmethod(lambda: {"checkout": E2eLane(targets=SPEC_TARGETS)}))
        scene.ticket.state = Ticket.State.SELF_REVIEWED
        scene.ticket.save()

        with serving_e2e_requests() as requests, patch.object(Ticket, "refuse_unless_shippable"):
            requests.publish_checkout(NOTE.split("#", maxsplit=1)[0], str(scene.forge.root))
            scene.ticket.ship()
            scene.ticket.save()

        assert scene.ticket.state == Ticket.State.PR_OPENED
        task = scene.ticket.e2e_task_at(scene.forge.head)
        assert task is not None
        assert f"{spec} [checkout]" in task.execution_reason

    def test_one_registered_path_cannot_clear_a_longer_path_in_its_lane(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        short = "e2e/pay.spec.ts"
        nested = "apps/shop/e2e/pay.spec.ts"
        scene = Scene(tmp_path, spec=nested)
        overlay = type(get_overlay(scene.ticket.overlay))
        monkeypatch.setattr(overlay, "spec_paths", staticmethod(lambda: (short, nested)))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda _spec: "payments"))
        monkeypatch.setattr(overlay, "e2e_lanes", staticmethod(lambda: {"payments": E2eLane(targets=SPEC_TARGETS)}))
        scene.record_lane("payments", "qa", spec=short)

        refusal = scene.clear_refusal()
        assert refusal is not None
        assert nested in refusal

    def test_a_changed_spec_with_no_run_is_refused_naming_its_leg_and_how_to_record_it(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        refusal = scene.clear_refusal()

        assert refusal is not None
        assert SMOKE_LEG.label in refusal
        assert SMOKE_LEG.record_flags in refusal

    def test_a_named_lane_without_target_settings_holds_a_green_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = Scene(tmp_path)
        overlay = type(get_overlay(scene.ticket.overlay))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda _spec: "nightly"))
        scene.record_green(tenant="widget", target="dev")

        refusal = scene.clear_refusal()

        assert refusal is not None
        assert SMOKE_SPEC in refusal

    def test_unreadable_lane_settings_leave_clear_blocked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = Scene(tmp_path)

        def unavailable() -> dict[str, E2eLane]:
            msg = "lane manifest unavailable"
            raise OSError(msg)

        monkeypatch.setattr(type(get_overlay(scene.ticket.overlay)), "e2e_lanes", staticmethod(unavailable))
        scene.record_green(tenant="widget", target="qa")
        refusal = scene.clear_refusal()
        assert refusal is not None
        assert "lane manifest unavailable" in refusal

    @pytest.mark.parametrize(
        ("targets", "qa_clears"), [(frozenset({"local"}), False), (frozenset({"local", "qa"}), True)]
    )
    def test_only_the_deployed_run_in_the_required_lane_clears(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: frozenset[str], *, qa_clears: bool
    ) -> None:
        scene = Scene(tmp_path)
        overlay = type(get_overlay(scene.ticket.overlay))
        settings = E2eLane(tenant="widget", targets=targets)
        monkeypatch.setattr(overlay, "spec_paths", staticmethod(lambda: (SMOKE_SPEC,)))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda _spec: "required"))
        monkeypatch.setattr(overlay, "e2e_lanes", staticmethod(lambda: {"required": settings, "other": settings}))

        scene.record_green(tenant="widget", target="qa")
        assert scene.clear_refusal() is not None
        scene.record_lane("other", "qa")
        assert scene.clear_refusal() is not None
        scene.record_lane("other", "qa", result="red")
        scene.record_lane("required", "local")
        assert scene.clear_refusal() is not None
        scene.record_lane("required", "qa")
        assert (scene.clear_refusal() is None) == qa_clears
        assert E2eMandatoryRun.objects.filter(ticket=scene.ticket, target="qa").count() == 3

    def test_receipts_at_the_same_commit_and_lane_stay_with_each_repository(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        client_leg = SpecLeg(SMOKE_SPEC, "widget", frozenset({"qa"}), lane="required", repo=CLIENT, head_sha=head)
        translations_leg = SpecLeg(
            SMOKE_SPEC, "widget", frozenset({"qa"}), lane="required", repo=TRANSLATIONS, head_sha=head
        )
        scene.record_lane("required", "qa")
        assert E2eMandatoryRun.has_green_evidence(scene.ticket, head, legs=(client_leg,))

        translation_note = f"https://gitlab.com/{TRANSLATIONS}/-/merge_requests/{TRANSLATIONS_MR}#note_6002"
        scene.record_lane("required", "qa", note=translation_note)

        assert E2eMandatoryRun.has_green_evidence(scene.ticket, head, legs=(client_leg, translations_leg))

    def test_a_green_run_on_the_tenants_dev_passes(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")

        assert scene.clear_refusal() is None

    def test_an_e2e_blocked_outside_the_factory_does_not_stand_in_for_the_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        request = scene.ticket.pull_requests.get()
        record_block(
            scene.ticket,
            scene.forge.head,
            {"cause": "egress", "detail": "the tenant relay is unreachable", "spec": SMOKE_SPEC, "noted": "1"},
            request_id=request.pk,
        )

        with serving_e2e_requests():
            publish_e2e_checkout(request.url, str(scene.forge.root))
            assert blocked_outside_at(scene.ticket, scene.forge.head, request_id=request.pk) is not None
            refusal = scene.clear_refusal()

        assert refusal is not None
        assert SMOKE_LEG.label in refusal

    def test_two_runner_receipts_are_read_back_and_clear_both_registered_specs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        specs = ("tests/checkout.spec.ts", "tests/payments.spec.ts")
        scene = Scene(tmp_path, spec=specs[0])
        scene.forge.commit({specs[1]: "payment", PAGE_OBJECT: None, TEST_PLAN: None})
        scene.forge._git("remote", "add", "origin", f"https://gitlab.com/{CLIENT}.git")
        overlay = type(get_overlay(scene.ticket.overlay))
        lane_ids = dict(zip(specs, ("checkout", "payments"), strict=True))
        monkeypatch.setattr(overlay, "spec_paths", staticmethod(lambda: specs))
        monkeypatch.setattr(overlay, "run_provenance", staticmethod(lambda path: lane_ids.get(path, "")))
        lane = E2eLane(targets=frozenset({"qa"}), deployment_urls={"qa": "https://qa.example.com"})
        monkeypatch.setattr(overlay, "e2e_lanes", staticmethod(lambda: dict.fromkeys(lane_ids.values(), lane)))
        bin_dir = tmp_path / "bin"
        executable(
            bin_dir / "npx",
            """#!/usr/bin/env node
const Reporter = require(process.env.PW_TEST_REPORTER);
const reporter = new Reporter();
const file = process.env.T3_PLAYWRIGHT_EXPECTED_SPEC;
const tests = [
    {parent: {type: "file", location: {file: "/setup.ts"}}, outcome: () => "expected"},
    {parent: {type: "file", location: {file}}, outcome: () => "expected"},
];
reporter.onBegin({}, {allTests: () => tests});
reporter.onEnd({status: "passed"});
""",
        )
        monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
        monkeypatch.setenv("BASE_URL", "https://qa.example.com")
        monkeypatch.setattr(_e2e_resolvers, "resolve_specs_path", lambda *_, **_options: nullcontext(scene.forge.root))
        host = FakeHost(head=scene.forge.head)
        urls: list[str] = []
        for index, spec in enumerate(specs):
            artifacts = tmp_path / f"artifacts-{index}"
            call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=str(artifacts))
            (receipt_file,) = artifacts.glob("*/lane.evidence.json")
            with posting_as_the_authoring_bot():
                published = post_evidence(
                    cast("CodeHostBackend", host),
                    EvidencePost(mr_iid=64, repo=CLIENT, files=[str(receipt_file)]),
                    write_out=lambda _text: None,
                )
            urls.append(str(published["posted_url"]))
        assert len(set(urls)) == 2
        forge = NoteForge(pr_notes=[{**note, "author": {"username": BOT}} for note in host.notes])

        with note_forge(forge):
            for spec, url in zip(specs, urls, strict=True):
                assert scene.merge_loop_clear_refusal() is not None
                call_command(
                    "lifecycle",
                    "record-e2e-run",
                    str(scene.ticket.pk),
                    "--spec",
                    spec,
                    "--head-sha",
                    scene.forge.head,
                    "--posted-url",
                    url,
                )
        assert scene.merge_loop_clear_refusal() is None


@pytest.mark.django_db
class TestTheMergeLoopsClearReadsTheTicketThatOwnsTheMergeRequest:
    def test_a_checkout_that_cannot_be_read_is_refused_as_not_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        Worktree.objects.filter(ticket=scene.ticket).delete()

        refusal = scene.merge_loop_clear_refusal()

        assert refusal is not None
        assert "DID NOT RUN" in refusal

    @pytest.mark.parametrize("slug", [TRANSLATIONS, TRANSLATIONS.upper()])
    def test_the_other_repos_merge_request_is_not_judged_on_the_spec_diff_of_the_last_shipped_checkout(
        self, tmp_path: Path, slug: str
    ) -> None:
        scene = Scene(tmp_path)
        translations = scene.add_translations_merge_request(tmp_path)
        scene.last_shipped_from(scene.forge)

        assert scene.translations_clear_refusal(translations, slug) is None

    def test_the_spec_changing_merge_request_is_still_held_when_another_repo_shipped_last(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        translations = scene.add_translations_merge_request(tmp_path)
        scene.last_shipped_from(translations)

        refusal = scene.merge_loop_clear_refusal()
        scene.record_green(tenant="tenanta", target="dev")

        assert refusal is not None
        assert SMOKE_LEG.label in refusal
        assert scene.merge_loop_clear_refusal() is None

    def test_an_in_scope_merge_request_without_its_checkout_is_refused_as_not_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.add_translations_merge_request(tmp_path)
        Worktree.objects.filter(ticket=scene.ticket, repo_path="example-client").update(repo_path="mailer")

        refusal = scene.merge_loop_clear_refusal()

        assert refusal is not None
        assert "DID NOT RUN" in refusal
        assert CLIENT in refusal

    def test_a_repo_the_ticket_holds_two_checkouts_of_is_refused_as_not_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.add_translations_merge_request(tmp_path)
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=scene.ticket,
            repo_path="example-client",
            branch="older",
            extra={"worktree_path": str(scene.forge.root)},
        )

        refusal = scene.merge_loop_clear_refusal()

        assert refusal is not None
        assert "DID NOT RUN" in refusal
        assert f"2 checkouts of {CLIENT}" in refusal


@pytest.mark.django_db
class TestClearDoesNotReadEvidenceOutsideItsE2eObligation:
    @pytest.mark.parametrize("explicit", [False, True], ids=["owning-ticket", "explicit-ticket"])
    @pytest.mark.parametrize("keep_other_checkout", [False, True], ids=["no-checkout", "other-checkout"])
    def test_an_exempt_repo_needs_no_checkout_diff_or_recorded_run(
        self, tmp_path: Path, *, explicit: bool, keep_other_checkout: bool
    ) -> None:
        scene = Scene(tmp_path)
        PullRequest.objects.create(
            ticket=scene.ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{TRANSLATIONS}/-/merge_requests/{TRANSLATIONS_MR}",
            repo=TRANSLATIONS,
            iid=str(TRANSLATIONS_MR),
        )
        if not keep_other_checkout:
            Worktree.objects.filter(ticket=scene.ticket).delete()
        with (
            patch.object(
                _clear_preflight, "resolve_clear_changed_files", wraps=_clear_preflight.resolve_clear_changed_files
            ) as changed,
            patch.object(
                _clear_preflight, "resolve_clear_deleted_files", wraps=_clear_preflight.resolve_clear_deleted_files
            ) as deleted,
            CaptureQueriesContext(connection) as queries,
        ):
            refusal = clear_preflight_refusal(
                scene.forge.head, scene.ticket if explicit else None, slug=TRANSLATIONS, pr_id=TRANSLATIONS_MR
            )

        assert refusal is None
        changed.assert_not_called()
        deleted.assert_not_called()
        assert all(E2eMandatoryRun._meta.db_table not in query["sql"] for query in queries)

    def test_a_diff_without_changed_specs_reads_no_recorded_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({SMOKE_SPEC: None, PAGE_OBJECT: None})

        with CaptureQueriesContext(connection) as queries:
            refusal = scene.merge_loop_clear_refusal()

        assert refusal is None
        assert all(E2eMandatoryRun._meta.db_table not in query["sql"] for query in queries)


@pytest.mark.django_db
class TestTheMergeCriticIsToldWhichLegsAreMissing:
    def test_each_leg_reads_missing_until_its_run_is_recorded(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        before = build_merge_quality_contract(scene.ticket, scene.forge.head)
        scene.record_green(tenant="tenanta", target="dev")
        after = build_merge_quality_contract(scene.ticket, scene.forge.head)

        assert f"{SMOKE_LEG.label}: MISSING" in before
        assert f"{SMOKE_LEG.label}: covered" in after

    def test_a_diff_that_changes_no_spec_adds_no_block(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({SMOKE_SPEC: None})

        assert "MISSING" not in build_merge_quality_contract(scene.ticket, scene.forge.head)


@pytest.mark.django_db
class TestTheEvidenceNoteStatesWhatTheSpecNeeds:
    def test_the_note_names_the_tenant_it_ran_as_and_the_legs_the_changed_spec_needs(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        host = FakeHost(head=scene.forge.head)

        with posting_as_the_authoring_bot():
            post_evidence(
                host,  # type: ignore[arg-type]
                EvidencePost(
                    mr_iid=64, repo=CLIENT, specs=[SMOKE_SPEC], result="green", target="dev", tenant="tenanta"
                ),
                write_out=lambda _text: None,
            )

        body = str(host.notes[0]["body"])
        assert "Tenant: tenanta" in body
        assert f"Needs: {SMOKE_LEG.label}" in body

    def test_the_note_names_only_what_the_request_receiving_it_needs(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        other = str(Path(SMOKE_SPEC).with_name("other-request.spec.ts"))
        scene.add_translations_merge_request(tmp_path, {other: "spec of the other request"})
        host = FakeHost(head=scene.forge.head)
        overlay = type(get_overlay(scene.ticket.overlay))

        with (
            patch.object(overlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)),
            posting_as_the_authoring_bot(),
        ):
            assert other in scene.ticket.e2e_specs_to_run()
            post_evidence(
                host,  # type: ignore[arg-type]
                EvidencePost(mr_iid=64, repo=CLIENT, specs=[SMOKE_SPEC], result="green", target="dev"),
                write_out=lambda _text: None,
            )

        body = str(host.notes[0]["body"])
        assert f"Needs: {SMOKE_LEG.label}" in body
        assert other not in body


@pytest.mark.django_db
class TestEveryScheduledLaneAndCurrentFailureIsRequired:
    @pytest.mark.parametrize("mapped", [(), (SMOKE_LEG,)], ids=["empty-map", "partial-map"])
    def test_a_green_run_for_one_spec_cannot_cover_an_unmapped_spec(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapped: tuple[SpecLeg, ...]
    ) -> None:
        scene = Scene(tmp_path)
        second = str(Path(SMOKE_SPEC).with_name("second.spec.ts"))
        scene.forge.commit({second: "second spec"})
        scene.record_green(tenant="example", target="dev")
        overlay = type(get_overlay(scene.ticket.overlay))
        monkeypatch.setattr(overlay, "e2e_spec_legs", staticmethod(lambda _ticket, _specs: mapped))

        refusal = scene.clear_refusal()
        assert refusal is not None
        assert second in refusal

        monkeypatch.setattr(
            overlay,
            "e2e_spec_legs",
            staticmethod(lambda _ticket, _specs: (SMOKE_LEG, SpecLeg(second, "", SPEC_TARGETS))),
        )
        scene.record_green(tenant="example", target="dev", spec=second)
        assert scene.clear_refusal() is None

    def test_plan_only_head_keeps_the_earlier_green_until_an_actual_run_fails(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")
        scene.forge.commit({TEST_PLAN: "a revised explanation"})
        assert scene.clear_refusal() is None
        E2eMandatoryRun.record_evidence(
            ticket=scene.ticket,
            head_sha=scene.forge.head,
            spec=SMOKE_SPEC,
            evidence=E2eRunEvidence(result="red", target="dev", tenant="tenanta", posted_url=NOTE),
        )

        refusal = scene.clear_refusal()

        assert refusal is not None
        assert SMOKE_LEG.label in refusal

    def test_a_real_spec_fix_with_its_own_green_releases_the_earlier_failure(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant="tenanta", target="dev")
        scene.forge.commit({TEST_PLAN: "a revised explanation"})
        E2eMandatoryRun.record_evidence(
            ticket=scene.ticket,
            head_sha=scene.forge.head,
            spec=SMOKE_SPEC,
            evidence=E2eRunEvidence(result="red", target="dev", tenant="tenanta", posted_url=NOTE),
        )
        scene.forge.commit({SMOKE_SPEC: "the fixed customer flow"})
        scene.record_green(tenant="tenanta", target="dev")

        assert scene.clear_refusal() is None


@pytest.mark.django_db
class TestClearKeepsUnknownCheckoutAndRepoSeparateFromEvidence:
    @pytest.mark.parametrize("explicit", [False, True], ids=["owning-ticket", "explicit-ticket"])
    @pytest.mark.parametrize(("tenant", "target"), [("tenantb", "dev"), ("tenanta", "local")])
    def test_an_unreadable_in_scope_diff_is_not_covered_by_an_unrelated_same_head_run(
        self, tmp_path: Path, tenant: str, target: str, *, explicit: bool
    ) -> None:
        scene = Scene(tmp_path)
        scene.record_green(tenant=tenant, target=target)
        Worktree.objects.filter(ticket=scene.ticket).delete()

        refusal = clear_preflight_refusal(scene.forge.head, scene.ticket if explicit else None, slug=CLIENT, pr_id=64)

        assert refusal is not None
        assert "DID NOT RUN" in refusal

    @pytest.mark.parametrize("alias", ["spec-workstream", "review-fixes/docs"])
    def test_the_command_binds_an_alias_to_its_in_scope_repo_before_deciding_scope(
        self, tmp_path: Path, alias: str
    ) -> None:
        scene = Scene(tmp_path)
        Worktree.objects.filter(ticket=scene.ticket).delete()
        client = RepoKeyedGitLabClient({CLIENT: scene.forge.head}, other_sha="e" * 40)
        err = StringIO()
        with (
            patch_gitlab(client),
            patch(
                "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs", return_value=[CLIENT, TRANSLATIONS]
            ),
            pytest.raises(SystemExit) as refused,
        ):
            call_command(
                "ticket",
                "clear",
                "64",
                alias,
                reviewed_sha=scene.forge.head,
                reviewer_identity="cold-reviewer",
                ticket_id=scene.ticket.pk,
                forge="gitlab",
                stderr=err,
            )

        assert refused.value.code == 1
        assert "DID NOT RUN" in err.getvalue()
        assert not MergeClear.objects.exists()
        assert not ReviewVerdict.objects.filter(ticket=scene.ticket).exists()

    def test_an_unreadable_alias_cannot_inherit_its_tickets_exempt_repository(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.ticket.issue_url = "https://gitlab.com/example-group/tooling/example-factory/-/issues/36"
        scene.ticket.repos = ["example-factory"]
        scene.ticket.save(update_fields=["issue_url", "repos"])
        Worktree.objects.filter(ticket=scene.ticket).delete()
        client = RepoKeyedGitLabClient({CLIENT: scene.forge.head}, other_sha="e" * 40)
        with (
            patch_gitlab(client),
            patch(
                "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs", return_value=[CLIENT, TRANSLATIONS]
            ),
            patch.object(client, "get_json", side_effect=httpx.ConnectError("forge down")),
            pytest.raises(SystemExit) as refused,
        ):
            call_command(
                "ticket",
                "clear",
                "64",
                "spec-workstream",
                reviewed_sha=scene.forge.head,
                reviewer_identity="cold-reviewer",
                ticket_id=scene.ticket.pk,
                forge="gitlab",
            )

        assert refused.value.code == 1
        assert not MergeClear.objects.exists()
        assert not ReviewVerdict.objects.filter(ticket=scene.ticket).exists()

    @pytest.mark.parametrize(
        ("forge_matches_head", "initial"),
        [
            pytest.param(True, TRANSLATIONS, id="recovered-repo"),
            pytest.param(False, CLIENT, id="unverified-hint"),
            pytest.param(False, TRANSLATIONS, id="unverified-other-repo-hint"),
        ],
    )
    def test_a_ticketless_alias_requires_the_scoped_owner_recorded_in_legacy_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str, *, forge_matches_head: bool
    ) -> None:
        scene = Scene(tmp_path)
        scene.ticket.merge_extra(set_keys={"pr_urls": [NOTE.split("#", maxsplit=1)[0]]})
        PullRequest.objects.filter(ticket=scene.ticket).delete()
        Worktree.objects.filter(ticket=scene.ticket).delete()
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        heads = {CLIENT: scene.forge.head} if forge_matches_head else {}
        why = "DID NOT RUN" if forge_matches_head else "PR head moved"
        err = StringIO()
        with (
            patch_gitlab(RepoKeyedGitLabClient(heads, other_sha="e" * 40)),
            patch("teatree.core.management.commands.ticket.resolve_pr_repo_slug", return_value=initial),
            patch(
                "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs", return_value=[CLIENT, TRANSLATIONS]
            ),
            pytest.raises(SystemExit) as refused,
        ):
            call_command(
                "ticket",
                "clear",
                "64",
                "spec-workstream",
                reviewed_sha=scene.forge.head,
                reviewer_identity="cold-reviewer",
                forge="gitlab",
                stderr=err,
            )

        assert refused.value.code == 1
        assert why in err.getvalue()
        assert not MergeClear.objects.exists()
        assert not ReviewVerdict.objects.exists()
