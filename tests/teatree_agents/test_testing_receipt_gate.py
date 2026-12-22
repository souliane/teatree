import subprocess
from pathlib import Path

import pytest

from teatree.agents.coding_prompt import _testing_phase_lines
from teatree.agents.prompt import build_task_prompt
from teatree.agents.result_schema import RESULT_JSON_SCHEMA
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.types import validated_ticket_extra
from teatree.quality.gate_receipt import write_gate_receipt

PASSED = {"name": "tests/test_a.py::test_a", "passed": True}
ENVIRONMENTAL = {
    "name": "git commit hook",
    "command": "git commit --no-advice -m probe",
    "passed": False,
    "merge_base_passed": False,
    "error": "error: unknown option `no-advice' (slot git 2.43)",
}
UNIT_FAILURE = {
    "name": "tests/test_order.py::test_rate",
    "command": "uv run pytest tests/test_order.py",
    "passed": False,
    "merge_base_passed": False,
    "error": "AssertionError: 1.5 != 1.4",
}
CHANGED_FILES_FAILURE = {
    "name": "changed tests files (412 files)",
    "command": "xargs -a /tmp/changed-core.txt uv run pytest -n0 -q -p no:tach -rfE",
    "passed": False,
    "merge_base_passed": False,
    "error": "3 failed, 5120 passed: the same 3 fail on an origin/main export in this slot",
}
UNNAMED_COMMAND = {
    "name": "git commit hook",
    "passed": False,
    "merge_base_passed": False,
    "error": "error: unknown option `no-advice'",
}
PLAYWRIGHT = {
    "name": "web login flow",
    "command": "npx playwright test specs/web/login.spec.ts",
    "passed": False,
    "merge_base_passed": False,
    "error": "Timeout 30000ms exceeded waiting for getByRole('button', { name: 'Login' })",
}


def _repo(root: Path) -> Path:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = root / "example-product"
    repo.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "maker@example.test"],
        ["git", "config", "user.name", "maker"],
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
        ["git", "remote", "add", "origin", str(origin)],
        ["git", "push", "-q", "origin", "main"],
        ["git", "checkout", "-q", "-b", "work"],
        ["git", "commit", "-q", "--allow-empty", "-m", "work"],
    ):
        subprocess.run(argv, cwd=repo, check=True)
    return repo


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _merge_base(repo: Path) -> str:
    return subprocess.run(
        ["git", "merge-base", "origin/main", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _tested(repo: Path, **changed: str) -> list[dict[str, str]]:
    return [{"path": str(repo), "head": _head(repo), "merge_base": _merge_base(repo), **changed}]


def _testing_task(repo: Path, result: dict[str, object], *, record_tested_head: bool = True) -> Task:
    ticket = Ticket.objects.create(
        overlay="t3-teatree", issue_url="https://example.test/work_items/744", state=Ticket.State.CODED
    )
    Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="example-product",
        branch="work",
        extra={"worktree_path": str(repo)},
    )
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="tester"), phase="testing"
    )
    if record_tested_head and "tested_heads" not in result:
        result = {**result, "tested_heads": _tested(repo)}
    TaskAttempt.objects.create(task=task, exit_code=0, result=result)
    return task


def _reviewing_task(ticket: Ticket) -> Task:
    return Task.objects.get(ticket=ticket, phase="reviewing", status=Task.Status.PENDING)


_NPM_RUN = "npm " + "run"


class TestTestingReceiptGate:
    @pytest.mark.django_db
    def test_a_green_receipt_at_the_head_moves_the_ticket_and_hands_the_failure_to_the_reviewer(
        self, tmp_path: Path
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})

        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.TESTED
        brief = build_task_prompt(_reviewing_task(task.ticket))
        assert brief.count("TESTING FINDINGS") == 1
        assert brief.index("TESTING FINDINGS") < brief.index("Instructions:")
        assert "tests/test_order.py::test_rate" in brief
        assert "`uv run pytest tests/test_order.py`" in brief
        assert "1.5 != 1.4" in brief
        assert any("test_rate" in line for line in task.ticket.extra["testing_findings"])
        assert task.ticket.extra["tests_passed"] is False

    @pytest.mark.django_db
    def test_a_changed_files_run_through_xargs_is_carried_like_any_other_unit_run(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, CHANGED_FILES_FAILURE]})

        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.TESTED
        assert any("xargs -a /tmp/changed-core.txt" in line for line in task.ticket.extra["testing_findings"])

    @pytest.mark.django_db
    def test_a_reviewing_task_created_after_the_testing_round_still_shows_the_carried_failures(
        self, tmp_path: Path
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})
        assert task._apply_phase_transition() is True
        task.ticket.refresh_from_db()
        _reviewing_task(task.ticket).delete()

        rearmed = Task.objects.create(
            ticket=task.ticket,
            session=Session.objects.create(ticket=task.ticket, agent_id="reviewer"),
            phase="reviewing",
            execution_reason="Review the branch at its current head.",
        )

        brief = build_task_prompt(rearmed)
        assert "TESTING FINDINGS" in brief
        assert "`uv run pytest tests/test_order.py`" in brief

    @pytest.mark.django_db
    def test_the_carried_failures_survive_a_validated_rewrite_of_the_ticket_extra(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})
        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert (
            validated_ticket_extra(task.ticket.extra).get("testing_findings") == task.ticket.extra["testing_findings"]
        )

    @pytest.mark.django_db
    def test_a_later_clean_testing_round_clears_the_carried_failures(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        first = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})
        assert first._apply_phase_transition() is True
        ticket = first.ticket
        ticket.refresh_from_db()
        assert ticket.extra["testing_findings"]
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)
        Task.objects.filter(ticket=ticket, phase="reviewing").delete()
        clean = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="tester"), phase="testing"
        )
        TaskAttempt.objects.create(task=clean, exit_code=0, result={"tests_run": [PASSED]})

        assert clean._apply_phase_transition() is True

        ticket.refresh_from_db()
        assert "testing_findings" not in ticket.extra

    @pytest.mark.parametrize(
        "command",
        [
            "pytest tests/test_order.py",
            "uv run pytest tests/test_order.py -q",
            "uv run --no-sync --directory services/api pytest tests/test_order.py",
            "python -m pytest tests/test_order.py",
            "npx nx test web",
            "nx test web --watch=false",
            "ng test --watch=false",
            "npx jest libs/cart",
            "npx vitest run libs/cart",
            "npm test",
            "npm " + "run test -- libs/cart",
            "cd apps/web && CI=1 npx jest order.spec.ts | tail -20",
        ],
    )
    @pytest.mark.django_db
    def test_a_named_failing_unit_test_command_reaches_the_reviewer(self, tmp_path: Path, command: str) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, {**UNIT_FAILURE, "command": command}]})

        assert task._apply_phase_transition() is True

    @pytest.mark.parametrize(
        "failure",
        [
            ENVIRONMENTAL,
            {
                "name": "frontend production build",
                "command": f"{_NPM_RUN} build-frontend",
                "passed": False,
                "error": "OOM",
            },
            {"name": "web", "command": "npx nx build web --prod", "passed": False, "error": "exit 1"},
            {"name": "web", "command": "ng build --configuration production", "passed": False, "error": "exit 1"},
            {"name": "web", "command": f"{_NPM_RUN} build", "passed": False, "error": "exit 1"},
            {"name": "ruff", "command": "uv run ruff check", "passed": False, "error": "E501"},
            {"name": "types", "command": "npx tsc --noEmit", "passed": False, "error": "TS2322"},
            {"name": "types", "command": "uv run mypy src", "passed": False, "error": "error"},
            {"name": "order", "command": "npx cypress run", "passed": False, "error": "1 failed"},
            {"name": "order", "command": f"{_NPM_RUN} test:ui", "passed": False, "error": "1 failed"},
            {"name": "order", "command": "t3 browser check order", "passed": False, "error": "1 failed"},
            {"name": "order", "command": f"{_NPM_RUN} e2etest", "passed": False, "error": "1 failed"},
            {"name": "order", "command": "./gradlew runE2E", "passed": False, "error": "1 failed"},
            {"name": "order", "command": "make check", "passed": False, "error": "exit 2"},
            {
                "name": "order",
                "command": "uv run pytest tests && npx nx build web",
                "passed": False,
                "error": "exit 1",
            },
            {"name": "lint", "command": "npx nx test web", "passed": False, "error": "exit 1"},
        ],
        ids=[
            "git-commit",
            "build-frontend",
            "nx-build",
            "ng-build",
            "npm-build",
            "ruff",
            "tsc",
            "mypy",
            "cypress",
            "test-ui",
            "t3-browser",
            "e2etest",
            "run-e2e",
            "unknown-command",
            "unit-then-build",
            "lint-name",
        ],
    )
    @pytest.mark.django_db
    def test_a_failure_that_is_not_a_unit_test_command_blocks_even_with_a_green_receipt(
        self, tmp_path: Path, failure: dict[str, object]
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, {**failure, "merge_base_passed": False}]})

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED

    @pytest.mark.parametrize(
        "e2e_failure",
        [
            PLAYWRIGHT,
            {
                "name": "e2e/specs/web/order.spec.ts",
                "command": "npx jest",
                "passed": False,
                "error": "1 failed",
            },
            {
                "name": "order page",
                "command": "t3 teatree e2e external --repo web",
                "passed": False,
                "error": "1 failed",
            },
            {"name": "order page", "command": "t3 run e2e 714", "passed": False, "error": "exit 1"},
            {"name": "order page", "command": "npx nx e2e web-e2e", "passed": False, "error": "exit 1"},
            {"name": "order.e2e.ts", "command": "npm test", "passed": False, "error": "1 failed"},
        ],
        ids=["playwright", "e2e-path", "t3-teatree-e2e", "t3-run-e2e", "nx-e2e", "e2e-spec-name"],
    )
    @pytest.mark.django_db
    def test_a_failing_e2e_run_keeps_blocking_even_with_a_green_receipt_at_the_head(
        self, tmp_path: Path, e2e_failure: dict[str, object]
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, e2e_failure]})

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
        assert "testing_findings" not in task.ticket.extra

    @pytest.mark.django_db
    def test_an_e2e_failure_beside_a_unit_failure_still_blocks(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE, PLAYWRIGHT]})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "compared",
        [{}, {"merge_base_passed": True}, {"merge_base_passed": "false"}],
        ids=["never-run-at-the-merge-base", "passes-at-the-merge-base", "not-a-boolean"],
    )
    def test_a_failure_not_shown_to_fail_at_the_merge_base_refuses(
        self, tmp_path: Path, compared: dict[str, object]
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        failure = {key: value for key, value in UNIT_FAILURE.items() if key != "merge_base_passed"}
        task = _testing_task(repo, {"tests_run": [PASSED, {**failure, **compared}]})

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED

    @pytest.mark.django_db
    @pytest.mark.parametrize("recorded", ["head", "absent", "unknown"])
    def test_a_comparison_on_another_commit_than_the_merge_base_refuses(self, tmp_path: Path, recorded: str) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        entry = {"path": str(repo), "head": _head(repo)}
        if recorded != "absent":
            entry["merge_base"] = _head(repo) if recorded == "head" else "0" * 40
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE], "tested_heads": [entry]})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_checkout_whose_target_cannot_be_read_refuses(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        tested = _tested(repo)
        subprocess.run(["git", "remote", "remove", "origin"], cwd=repo, check=True)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE], "tested_heads": tested})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_the_testing_brief_asks_for_the_same_command_at_the_merge_base(self, tmp_path: Path) -> None:
        brief = "\n".join(_testing_phase_lines(_testing_task(_repo(tmp_path), {})))

        assert "`git merge-base" in brief
        assert "`merge_base_passed`" in brief
        assert "`merge_base`" in brief

    def test_the_result_schema_carries_the_merge_base_comparison(self) -> None:
        properties = RESULT_JSON_SCHEMA["properties"]

        assert properties["tests_run"]["items"]["properties"]["merge_base_passed"] == {"type": "boolean"}
        assert properties["tested_heads"]["items"]["properties"]["merge_base"] == {"type": "string"}

    @pytest.mark.django_db
    def test_a_failure_that_names_no_command_never_rides_the_receipt(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNNAMED_COMMAND]})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_failure_count_without_named_failing_runs_never_rides_the_receipt(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED], "tests_failed": 2})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_without_a_receipt_a_failing_run_still_refuses(self, tmp_path: Path) -> None:
        task = _testing_task(_repo(tmp_path), {"tests_run": [PASSED, UNIT_FAILURE]})

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED

    @pytest.mark.django_db
    def test_a_receipt_for_an_older_head_still_refuses(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "later"], cwd=repo, check=True)
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_red_receipt_still_refuses(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="incomplete", reason="failed=ruff")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_result_that_records_no_tested_head_never_rides_the_receipt(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]}, record_tested_head=False)

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_receipt_at_a_later_head_than_the_tested_one_refuses(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        tested = _head(repo)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "after the tests"], cwd=repo, check=True)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        result = {"tests_run": [PASSED, UNIT_FAILURE], "tested_heads": _tested(repo, head=tested)}
        task = _testing_task(repo, result)

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_checkout_missing_on_disk_refuses_instead_of_being_skipped(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [PASSED, UNIT_FAILURE]})
        Worktree.objects.create(
            ticket=task.ticket,
            overlay="t3-teatree",
            repo_path="example-client",
            branch="main",
            extra={"worktree_path": str(tmp_path / "gone")},
        )

        assert task._apply_phase_transition() is False

    @pytest.mark.django_db
    def test_a_green_receipt_never_stands_in_for_a_run_that_never_happened(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": []})

        assert task._apply_phase_transition() is False

    @pytest.mark.parametrize(
        "result",
        [
            {"tests_run": [UNIT_FAILURE]},
            {"tests_run": [UNIT_FAILURE], "tests_passed": 0},
            {"tests_run": [UNIT_FAILURE, {**UNIT_FAILURE, "name": "tests/test_order.py::test_fee"}]},
        ],
        ids=["one-failure", "zero-passed-count", "two-failures"],
    )
    @pytest.mark.django_db
    def test_a_result_with_no_passing_test_never_rides_the_receipt(
        self, tmp_path: Path, result: dict[str, object]
    ) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, result)

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED

    @pytest.mark.django_db
    def test_a_passing_count_lets_a_named_unit_failure_reach_the_reviewer(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": [UNIT_FAILURE], "tests_passed": 41})

        assert task._apply_phase_transition() is True

    @pytest.mark.django_db
    def test_the_testing_brief_never_tells_the_agent_to_skip_the_frontend_production_build(
        self, tmp_path: Path
    ) -> None:
        task = _testing_task(_repo(tmp_path), {})

        brief = "\n".join(_testing_phase_lines(task))

        for skip_wording in ("Do not run a frontend production build", "4 GB heap", "memory cap", "build job proves"):
            assert skip_wording not in brief
        assert "environmental" in brief
        assert "An E2E failure always blocks" in brief
        assert "`command`" in brief
        assert "`git rev-parse --show-toplevel`" in brief

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "tests_run",
        [
            {"name": "pytest", "passed": False},
            {"name": "pytest", "passed": True},
            "pytest: 2 failed",
            "pytest: 12 passed",
            [{"name": "tests/test_a.py::test_a", "passed": "true"}],
            [PASSED, "pytest: 2 failed"],
            [PASSED, {"name": "tests/test_b.py::test_b"}],
            42,
        ],
        ids=[
            "mapping_failed",
            "mapping_passed",
            "string_failed",
            "string_passed",
            "passed_as_string",
            "string_entry",
            "entry_without_outcome",
            "number",
        ],
    )
    def test_a_malformed_tests_run_never_moves_the_ticket(self, tmp_path: Path, tests_run: object) -> None:
        repo = _repo(tmp_path)
        write_gate_receipt(repo, state="green", reason="all gate stages passed")
        task = _testing_task(repo, {"tests_run": tests_run, "tests_passed": 3})

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
