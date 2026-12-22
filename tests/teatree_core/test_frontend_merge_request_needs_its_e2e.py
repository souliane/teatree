"""A merge request changing runtime frontend code merges only with its e2e spec and a posted DEV or QA run, or a waiver.

The merge request here changes a template and its logic with unit tests only, and is opened by the push hook, so
``pr create`` never flags the evidence as owed. Real git checkouts and the real review-request command; only the
review channel is stubbed.
"""

import json
from contextlib import suppress
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.core.gates.dod_gate import DodLocalE2EError, check_e2e_before_review
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory, resolve_gate_inputs
from teatree.core.gates.e2e_waiver import record_e2e_waiver
from teatree.core.management.commands.review_request_post import Command
from teatree.core.models import (
    DeferredQuestion,
    E2EBypassApproval,
    E2EBypassAudit,
    E2eMandatoryRun,
    PullRequest,
    ReviewEvidence,
    ReviewVerdict,
    Ticket,
    Worktree,
)
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.e2e_task_reason import e2e_task_reason
from teatree.core.review.mr_state_question import POST_REVIEW_REQUEST, ask_owner_to_post
from tests._control_store import ControlStore
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests.factories import our_merge_request_at

pytestmark = pytest.mark.usefixtures("e2e_scene")

CLIENT = "example-group/example-client"
MR = f"https://gitlab.com/{CLIENT}/-/merge_requests/102"
NOTE = f"{MR}#note_7001"
ISSUE = "https://gitlab.com/example-group/example-product/-/work_items/101"
TEMPLATE = "libs/shop/feature-cart/src/lib/cart.component.html"
LOGIC = "libs/shop/feature-cart/src/lib/utils/price.utils.ts"
UNIT_TEST = "libs/shop/feature-cart/src/lib/utils/price.utils.spec.ts"
SPEC = "e2e/specs/specs/price.spec.ts"
UNCHANGED_SPEC = "e2e/specs/specs/documents.spec.ts"
ADMIN = "slack:U0ADMIN"
REFUSED = "[gate:e2e_mandatory] REFUSED"
AS_102 = {TEMPLATE: "status", LOGIC: "not_confirmed", UNIT_TEST: "unit"}


class Scene:
    def __init__(self, tmp_path: Path, changed: dict[str, str], *, role: str = Ticket.Role.AUTHOR) -> None:
        self.changed = list(changed)
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base", UNCHANGED_SPEC: "spec"})
        self.forge.checkout("feature", new=True)
        self.forge.commit(changed)
        self.forge._git("config", "teatree.targetBranch", "refs/heads/main")
        self.ticket = planned_ticket(Ticket.State.PR_OPENED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.role = role
        self.ticket.save()
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=MR, repo=CLIENT, iid="102")
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )

    def stored(self) -> Ticket:
        return Ticket.objects.get(pk=self.ticket.pk)

    def merge_gate(self) -> str:
        return evaluate_e2e_mandatory(self.stored(), read_head=lambda: self.forge.head, read_diff=lambda: self.changed)

    def review_request_waits(self) -> bool:
        try:
            check_e2e_before_review(self.stored())
        except DodLocalE2EError:
            return True
        return False

    def record_dev_run(self, spec: str) -> None:
        self.record_run(spec, target="dev")

    def record_run(self, spec: str, *, target: str) -> None:
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=self.forge.head,
            spec=spec,
            evidence=E2eRunEvidence(result="green", posted_url=NOTE, target=target),
        )

    def admin_answers_post(self) -> DeferredQuestion:
        card = ask_owner_to_post(
            mr_url=MR, title="Round the cart price", head_sha=self.forge.head, reason="foreign_author"
        )
        assert card is not None
        DeferredQuestion.objects.filter(pk=card.pk).update(
            answered_at=timezone.now(), answer_text=POST_REVIEW_REQUEST, resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )
        DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id=ADMIN)
        return card

    def reviewed_and_attested(self) -> None:
        """The ticket passed its own review and attested its tests at this head, so only the e2e gate is left."""
        self.stored().record_anti_vacuity_attestation(
            self.forge.head, "the task widget shows the state", [], no_new_tests=True
        )
        ReviewVerdict.record(
            pr_id=102,
            slug=CLIENT,
            reviewed_sha=self.forge.head,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer",
            ticket=self.ticket,
        )
        ReviewEvidence.objects.create(
            ticket=self.ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="merge_safe",
            head_sha=self.forge.head,
            repos=[CLIENT],
        )

    def post_review_request(self) -> dict[str, str]:
        output = StringIO()
        with (
            our_merge_request_at(self.forge.head, MR),
            patch("teatree.core.management.commands.review_request_post.resolve_guard_target", return_value=None),
            patch.object(Command, "_draft_dm_fallback", return_value=False),
            suppress(SystemExit),
        ):
            call_command(
                "review_request_post",
                *("--mr-url", MR, "--approver", "the-owner", "--head-sha", self.forge.head),
                stdout=output,
            )
        return json.loads(output.getvalue().strip().splitlines()[-1])


@pytest.mark.django_db
class TestAFrontendChangeWithoutItsE2e:
    def test_an_mr_the_push_hook_opened_waits_for_review_and_merge(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102)

        assert scene.review_request_waits()
        refusal = scene.merge_gate()
        assert refusal.startswith(REFUSED)
        assert "adds or edits no e2e spec" in refusal

    def test_a_green_dev_run_of_a_spec_it_did_not_touch_is_no_evidence(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102)
        scene.record_dev_run(UNCHANGED_SPEC)

        assert scene.review_request_waits()
        assert scene.merge_gate().startswith(REFUSED)

    def test_a_merge_the_factory_clears_for_a_persons_mr_is_held_the_same_way(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102, role=Ticket.Role.REVIEWER)

        assert scene.merge_gate().startswith(REFUSED)


@pytest.mark.django_db
class TestAFrontendChangeWithItsE2e:
    def test_its_changed_spec_green_on_dev_and_posted_passes_review_and_merge(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, {**AS_102, SPEC: "spec"})
        scene.record_dev_run(SPEC)

        assert not scene.review_request_waits()
        assert scene.merge_gate() == ""


@pytest.mark.django_db
class TestASuiteNamesWhereItsRunsCount:
    @staticmethod
    def _suites(store: ControlStore, **targets: list[str]) -> None:
        store.set_setting("e2e_repos", {name: {"url": "u", "targets": named} for name, named in targets.items()})

    def test_a_project_without_a_deployed_site_proves_the_change_on_its_local_stack(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        scene = Scene(tmp_path, {**AS_102, SPEC: "spec"})
        scene.record_run(SPEC, target="local")
        assert f"--spec {SPEC} --target <dev|qa>" in scene.merge_gate()

        self._suites(control_store, shop=["local"])

        assert scene.merge_gate() == ""

    def test_the_refusal_and_the_task_name_the_environments_that_count(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        self._suites(control_store, shop=["local"])
        scene = Scene(tmp_path, AS_102)

        refusal = scene.merge_gate()
        assert "on the merge request's build (local)" in refusal
        assert "--spec <path> --target local" in refusal
        inputs = resolve_gate_inputs(
            scene.stored(), read_diff=lambda: scene.changed, head_sha=scene.forge.head, repo_slug=CLIENT
        )
        assert "on the local stack that runs it" in e2e_task_reason(scene.stored(), inputs)

    @pytest.mark.parametrize("targets", [{"shop": ["prod"]}, {"shop": ["local"], "prices": []}])
    def test_targets_that_give_no_one_answer_let_no_run_count(
        self, tmp_path: Path, control_store: ControlStore, targets: dict[str, list[str]]
    ) -> None:
        self._suites(control_store, **targets)
        scene = Scene(tmp_path, {**AS_102, SPEC: "spec"})
        scene.record_run(SPEC, target="local")

        assert "targets" in scene.merge_gate()


@pytest.mark.django_db
class TestTheReviewRequestDoesNotWaitForTheE2e:
    def test_the_request_goes_out_and_no_answer_to_its_card_waives_the_e2e_for_the_merge(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102)
        scene.reviewed_and_attested()
        scene.admin_answers_post()

        outcome = scene.post_review_request()

        assert outcome["reason"] == "no_review_channel_or_token"
        assert not E2EBypassApproval.objects.filter(ticket=scene.ticket).exists()
        assert scene.merge_gate().startswith(REFUSED)


@pytest.mark.django_db
class TestAnAdminsWaiverForThatMergeRequest:
    def test_a_waiver_naming_a_commit_the_ticket_does_not_hold_records_nothing(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102)

        assert not record_e2e_waiver(scene.stored(), "f" * 40, approver=ADMIN, reason="a stale card")

        assert not E2EBypassApproval.objects.filter(ticket=scene.ticket).exists()
        assert "dod_e2e_override" not in (scene.stored().extra or {})

    def test_the_waiver_passes_one_merge_at_its_head_and_does_not_reach_the_next_commit(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, AS_102)
        assert record_e2e_waiver(scene.stored(), scene.forge.head, approver=ADMIN, reason=f"{ADMIN} waived it")

        assert scene.merge_gate() == ""
        assert E2EBypassAudit.objects.get(ticket=scene.ticket).approver_id == ADMIN
        scene.forge.commit({LOGIC: "changed again"})

        assert scene.review_request_waits()
        assert scene.merge_gate().startswith(REFUSED)


class TestFrontendMergeRequestNeedsItsE2e:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "changed",
        [{"docs/price.md": "notes"}, {".gitlab-ci.yml": "stages: []"}, {UNIT_TEST: "unit"}],
        ids=["docs-only", "ci-only", "unit-tests-only"],
    )
    def test_a_change_nobody_sees_raises_nothing(self, tmp_path: Path, changed: dict[str, str]) -> None:
        scene = Scene(tmp_path, changed)

        assert not scene.review_request_waits()
        assert scene.merge_gate() == ""
