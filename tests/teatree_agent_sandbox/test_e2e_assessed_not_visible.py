"""A confident 'not visible' assessment never lifts the e2e of runtime frontend code: its run, or a person's waiver, does."""

import ast
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from teatree.agent_sandbox import bridge, dispatch
from teatree.agent_sandbox.e2e_exemption import NOT_APPLICABLE
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.harness import ClaudeSdkHarness
from teatree.core.evidence.e2e_need import ASSESSMENT_KEY, E2eAssessment, record_of
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.models import PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._e2e_suite_kit import suite_forge
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests.teatree_agent_sandbox.test_agent_sandbox_dispatch import _sandbox_environment

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/9300"
MR = f"https://gitlab.com/{CLIENT}/-/merge_requests/9301"
LOGIC = "libs/shared/models/error.model.ts"
REASON = "the change only rewords a JSDoc comment"
ENVELOPE = {
    "summary": "assess-e2e recorded a confident not-visible verdict, so no spec was run",
    "tests_run": ["t3 teatree ticket assess-e2e"],
    "tests_passed": [],
    "needs_user_input": False,
}


@pytest.fixture(autouse=True)
def _comparison_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DIFF_COVERAGE_BASE", "refs/heads/main")


class Scene:
    def __init__(self, tmp_path: Path) -> None:
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base"})
        self.forge.checkout("feature", new=True)
        self.forge.commit({LOGIC: "/** documented */"})
        self.ticket = planned_ticket(Ticket.State.TESTED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=MR, repo=CLIENT, iid="9301")
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket, agent_id="e2e"), phase="e2e"
        )
        self.task.claim(claimed_by="loop-slot")

    def assess(self, *, visible: bool) -> None:
        answer = E2eAssessment(visible=visible, confident=True, reason=REASON, model="model-x")
        stored = Ticket.objects.get(pk=self.ticket.pk)
        stored.merge_extra(set_keys={ASSESSMENT_KEY: record_of(answer, heads=[self.forge.head], files=[LOGIC])})


@pytest.mark.django_db
class TestAnE2eAttemptOfARuntimeFrontendChange:
    def test_a_not_visible_verdict_does_not_end_the_attempt_without_a_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.assess(visible=False)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        scene.task.refresh_from_db()
        assert "executed no spec" in attempt.error
        assert not scene.ticket.tasks.filter(phase="reviewing").exists()

    def test_a_visible_verdict_still_needs_a_run(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.assess(visible=True)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        assert "executed no spec" in attempt.error


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="dsp") as scratch:
        for name, value in _sandbox_environment(Path(scratch), Path(scratch) / "slots").items():
            monkeypatch.setenv(name, value)
        yield Path(scratch)
    bridge.stop_serving()


@pytest.mark.django_db
class TestAnE2eDispatchOfARuntimeFrontendChangeAssessedNotVisible:
    @pytest.mark.usefixtures("sandbox")
    def test_it_still_runs_the_e2e(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.assess(visible=False)

        with suite_forge(), dispatch.sandbox_run(scene.task):
            attempt = dispatch.capacity_park(scene.task, ClaudeSdkHarness())

        scene.task.refresh_from_db()
        scene.ticket.refresh_from_db()
        assert attempt is None or attempt.outcome != TaskAttempt.Outcome.SUCCESS
        assert scene.task.status != Task.Status.COMPLETED
        assert NOT_APPLICABLE not in scene.ticket.context

    @pytest.mark.usefixtures("sandbox")
    def test_an_unsure_assessment_still_runs_the_e2e(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        stored = Ticket.objects.get(pk=scene.ticket.pk)
        unsure = E2eAssessment(visible=False, confident=False, reason=REASON, model="model-x")
        stored.merge_extra(set_keys={ASSESSMENT_KEY: record_of(unsure, heads=[scene.forge.head], files=[LOGIC])})

        with suite_forge(), dispatch.sandbox_run(scene.task):
            attempt = dispatch.capacity_park(scene.task, ClaudeSdkHarness())

        scene.task.refresh_from_db()
        scene.ticket.refresh_from_db()
        assert attempt is None or attempt.outcome != TaskAttempt.Outcome.SUCCESS
        assert scene.task.status != Task.Status.COMPLETED
        assert NOT_APPLICABLE not in scene.ticket.context


SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"


def _places(found: Callable[[ast.AST], bool]) -> list[tuple[str, ast.AST]]:
    return [
        (str(path.relative_to(SRC)), node)
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if found(node)
    ]


def _where(found: Callable[[ast.AST], bool]) -> set[str]:
    return {path for path, _node in _places(found)}


def _calls(name: str) -> list[tuple[str, ast.Call]]:
    def called(node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name

    return [(path, node) for path, node in _places(called) if isinstance(node, ast.Call)]


def test_whether_a_change_needs_no_e2e_run_is_decided_in_one_place() -> None:
    readers = _places(
        lambda node: isinstance(node, ast.Attribute) and node.attr in {"assessed_reason", "assessed_not_visible"}
    )
    bypass_reads = [path for path, _node in _calls("e2e_bypass_recorded")]
    assert sorted(path for path, _node in readers) == [
        "core/models/e2e_checkout_inputs.py",
        "core/models/ticket_e2e_route.py",
    ]
    assert bypass_reads == ["core/models/ticket_e2e_route.py"]


def test_only_the_steps_that_lead_to_the_ship_gate_ignore_a_bypass_it_used_up() -> None:
    def ignores_used_bypasses(node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and any(
            keyword.arg == "used_counts" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
            for keyword in node.keywords
        )

    ignoring = sorted(path for path, _call in _places(ignores_used_bypasses))
    assert ignoring == [
        "core/models/task_phase_disposition.py",
        "core/models/ticket_e2e_route.py",
        "core/models/ticket_e2e_route.py",
    ]


def test_the_assessment_is_stored_under_one_key_named_in_one_place() -> None:
    holders = _where(lambda node: isinstance(node, ast.Constant) and node.value == ASSESSMENT_KEY)
    assert holders == {"core/evidence/e2e_need.py"}


@pytest.fixture
def runtime_frontend_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The built-in overlay judges no frontend code; this suite's overlay reads its one changed file as runtime code."""
    monkeypatch.setattr(get_overlay(FACTORY_OVERLAY), "changes_runtime_frontend", lambda changed: LOGIC in changed)


@pytest.mark.django_db
@pytest.mark.usefixtures("factory_scene", "runtime_frontend_judge")
class TestTheReviewRequestOfARuntimeFrontendChange:
    @pytest.mark.parametrize("visible", [False, True])
    @pytest.mark.parametrize("flagged", [False, True], ids=["opened-by-the-push-hook", "opened-by-pr-create"])
    def test_it_waits_for_the_e2e_whatever_the_assessment_and_however_the_mr_opened(
        self, tmp_path: Path, *, visible: bool, flagged: bool
    ) -> None:
        scene = Scene(tmp_path)
        scene.assess(visible=visible)
        ticket = Ticket.objects.get(pk=scene.ticket.pk)
        if flagged:
            ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
        ticket = Ticket.objects.get(pk=scene.ticket.pk)

        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(ticket)
