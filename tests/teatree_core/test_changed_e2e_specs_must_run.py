"""A ticket whose diff changes an e2e spec is covered only by a green posted run of that spec, at every site."""

from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.agent_sandbox.e2e_tenant import customer_of
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import E2eMandatoryRun, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.ticket_e2e_route import E2eOutcome, e2e_finding
from teatree.core.overlay_loader import get_overlay
from tests._e2e_suite_kit import suite_forge
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/9100"
NOTE = f"https://gitlab.com/{CLIENT}/-/merge_requests/9101#note_6001"
CHANGED_SPEC = "e2e/specs/specs/changed.spec.ts"
UNCHANGED_SPEC = "e2e/specs/specs/unchanged.spec.ts"
TEST_DATA = "e2e/fixtures/order.json"


class Scene:
    """A UI ticket with an open MR whose branch changed one e2e spec and the e2e test data."""

    def __init__(self, tmp_path: Path) -> None:
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base", UNCHANGED_SPEC: "spec"})
        self.forge.checkout("feature", new=True)
        self.forge.commit({CHANGED_SPEC: "spec", TEST_DATA: "{}"})
        self.forge._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
        self.forge._git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.ticket = planned_ticket(Ticket.State.TESTED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        with suite_forge():
            get_overlay("t3-teatree").prepare_e2e_evidence(self.ticket)
        self.ticket.refresh_from_db()
        self.customer = customer_of(self.ticket)
        PullRequest.objects.create(
            ticket=self.ticket, overlay="t3-teatree", url=NOTE.split("#", maxsplit=1)[0], repo=CLIENT, iid="9101"
        )
        publish_e2e_checkout(NOTE.split("#", maxsplit=1)[0], str(self.forge.root))
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )

    def record_green(self, spec: str, target: str = "dev") -> None:
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=self.forge.head,
            spec=spec,
            evidence=E2eRunEvidence(result="green", posted_url=NOTE, target=target, tenant=self.customer),
        )

    def ship_refusal(self) -> str:
        return evaluate_e2e_mandatory(
            self.ticket, read_head=lambda: self.forge.head, read_diff=lambda: [CHANGED_SPEC, TEST_DATA]
        )

    def review_request(self) -> bool:
        self.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
        try:
            check_e2e_before_review(self.ticket)
        except DodLocalE2EError:
            return False
        return True

    def ship_gate(self) -> bool:
        return self.ship_refusal() == ""

    def routed_finding(self) -> bool:
        return e2e_finding(self.ticket).outcome is E2eOutcome.PUBLISHED_GREEN


SITES: dict[str, Callable[[Scene], bool]] = {
    "review_request": Scene.review_request,
    "ship_gate": Scene.ship_gate,
    "routed_finding": Scene.routed_finding,
}


@pytest.mark.django_db
@pytest.mark.parametrize("site", SITES)
class TestEverySiteRequiresTheChangedSpec:
    def test_a_run_of_another_spec_is_not_evidence(self, tmp_path: Path, site: str) -> None:
        scene = Scene(tmp_path)
        scene.record_green(UNCHANGED_SPEC)

        assert not SITES[site](scene)

    @pytest.mark.parametrize(
        "recorded", [CHANGED_SPEC, CHANGED_SPEC.removeprefix("e2e/")], ids=["repo-relative", "suite-relative"]
    )
    def test_a_run_of_the_changed_spec_is_evidence(self, tmp_path: Path, site: str, recorded: str) -> None:
        scene = Scene(tmp_path)
        scene.record_green(recorded)

        assert SITES[site](scene)

    @pytest.mark.parametrize("target", ["local", "stack", "unknown"])
    def test_a_run_of_the_changed_spec_off_its_deployed_target_is_not_evidence(
        self, tmp_path: Path, site: str, target: str
    ) -> None:
        # e2e rule 4: a changed spec passed on its target before merge.
        scene = Scene(tmp_path)
        scene.record_green(CHANGED_SPEC, target=target)

        assert not SITES[site](scene)

    def test_a_bare_file_name_does_not_name_the_changed_spec(self, tmp_path: Path, site: str) -> None:
        scene = Scene(tmp_path)
        scene.record_green("changed.spec.ts")

        assert not SITES[site](scene)


@pytest.mark.django_db
class TestTheChangedSpecIsNamed:
    def test_the_refusal_names_the_spec_that_has_no_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_green(UNCHANGED_SPEC)

        assert CHANGED_SPEC in scene.ship_refusal()

    def test_the_e2e_task_is_told_to_run_the_changed_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        task = scene.ticket.schedule_after_testing()

        assert task.phase == "e2e"
        assert CHANGED_SPEC in task.execution_reason

    def test_an_e2e_attempt_that_ran_another_spec_is_sent_back_to_run_the_changed_one(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        task = Task.objects.create(
            ticket=scene.ticket, session=Session.objects.create(ticket=scene.ticket, agent_id="e2e"), phase="e2e"
        )
        task.claim(claimed_by="loop-slot")
        scene.record_green(UNCHANGED_SPEC)

        attempt = record_result_envelope(
            task,
            {"summary": "ran a spec", "tests_run": ["e2e"], "tests_passed": [], "needs_user_input": False},
            phase="e2e",
        )

        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert CHANGED_SPEC in attempt.error


GONE_SPEC = "e2e/specs/specs/gone.spec.ts"


def _deleting_a_spec(tmp_path: Path) -> Scene:
    scene = Scene(tmp_path)
    scene.forge.checkout("main")
    scene.forge.commit({GONE_SPEC: "a spec the branch deletes"})
    scene.forge.checkout("feature")
    scene.forge._git("merge", "-q", "main")
    scene.forge.commit({GONE_SPEC: None})
    return scene


def _unreadable() -> list[str]:
    msg = "git cannot diff"
    raise OSError(msg)


@pytest.mark.django_db
class TestOnlyTheDiffSaysASpecIsDeleted:
    def test_a_spec_the_diff_deletes_needs_no_run_and_the_modified_one_still_does(self, tmp_path: Path) -> None:
        scene = _deleting_a_spec(tmp_path)

        assert scene.ticket.e2e_specs_to_run() == (CHANGED_SPEC,)

    def test_an_unreadable_deletion_list_keeps_every_changed_spec_required(self, tmp_path: Path) -> None:
        scene = _deleting_a_spec(tmp_path)
        scene.record_green(CHANGED_SPEC)

        refusal = evaluate_e2e_mandatory(
            scene.ticket,
            read_head=lambda: scene.forge.head,
            read_diff=lambda: [CHANGED_SPEC, GONE_SPEC],
            read_deleted=_unreadable,
        )

        assert GONE_SPEC in refusal

    def test_a_modified_spec_missing_from_the_checkout_stays_required(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        (scene.forge.root / CHANGED_SPEC).unlink()

        assert scene.ticket.e2e_specs_to_run() == (CHANGED_SPEC,)
