import pytest

from teatree.core.modelkit.testing_findings import carriable_failure, is_unit_test_command


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/test_order.py",
        "uv run --no-sync --directory services/api pytest tests -q",
        "python3 -m pytest tests",
        "npx nx test web",
        "ng test --watch=false",
        "jest libs/cart",
        "npx vitest run",
        "npm test",
        "cd app && CI=1 npx jest order 2>&1 | tail -5",
        "xargs -a /tmp/changed.txt uv run pytest --ds=teatree.settings -n0 -q -p no:tach",
        "xargs -r -n 50 -P 2 pytest -q",
        "xargs --arg-file=/tmp/changed.txt python3 -m pytest",
        "xargs -a /tmp/changed.txt npx jest",
    ],
)
def test_unit_test_runners_are_recognised(command: str) -> None:
    assert is_unit_test_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "",
        "cd app",
        "npx nx build web",
        "ng build",
        "uv run ruff check",
        "make test",
        "pytest tests & rm -rf build",
        "pytest tests; git push",
        "uv run pytest tests | sh",
        "pytest 'unterminated",
        "xargs",
        "xargs -a /tmp/changed.txt",
        "xargs -a /tmp/changed.txt rm",
        "xargs -a /tmp/changed.txt sh -c 'pytest; git push'",
        "xargs -a /tmp/changed.txt uv run ruff check",
        "xargs -a /tmp/changed.txt pytest ; git push",
    ],
)
def test_anything_else_is_not_a_unit_test_command(command: str) -> None:
    assert is_unit_test_command(command) is False


@pytest.mark.parametrize(
    "run",
    [
        {"name": "order", "passed": False},
        {"name": "order.e2e.ts", "command": "npx jest", "passed": False},
        {"name": "order", "command": "npx jest", "passed": False, "error": "cypress crashed"},
        {"name": "lint rules", "command": "npx jest", "passed": False},
        "not a dict",
    ],
    ids=["no-command", "e2e-name", "e2e-error", "lint-name", "not-a-dict"],
)
def test_a_failure_is_carried_only_as_a_named_unit_run(run: object) -> None:
    assert carriable_failure(run) is False


def test_a_named_unit_failure_is_carried() -> None:
    assert carriable_failure({"name": "order", "command": "uv run pytest tests", "passed": False}) is True


def test_a_comment_ends_before_the_next_program_in_a_recorded_run() -> None:
    assert not is_unit_test_command("pytest tests/example.py # local\nprintf done")
