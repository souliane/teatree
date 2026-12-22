import pytest

from teatree.session_guard.cli_launcher import t3_tokens


@pytest.mark.parametrize(
    "tokens",
    [
        ["manage.py", "ticket", "merge", "9"],
        ["./manage.py", "ticket", "merge", "9"],
        ["/work/tree/manage.py", "ticket", "merge", "9"],
        ["python", "manage.py", "ticket", "merge", "9"],
        ["python3", "./manage.py", "ticket", "merge", "9"],
        ["/venv/bin/python3.14", "-u", "-B", "-Wignore", "manage.py", "ticket", "merge", "9"],
        ["python", "-X", "dev", "-W", "error", "manage.py", "ticket", "merge", "9"],
        ["python", "-m", "teatree", "ticket", "merge", "9"],
        ["python", "-mteatree", "ticket", "merge", "9"],
        ["python3.14", "-I", "-mdjango", "ticket", "merge", "9"],
        ["python3.14", "-I", "-m", "django", "ticket", "merge", "9"],
        ["django-admin", "ticket", "merge", "9"],
    ],
)
def test_every_way_to_launch_the_management_commands_reads_as_the_t3_cli(tokens: list[str]) -> None:
    assert t3_tokens(tokens) == ["t3", "ticket", "merge", "9"]


@pytest.mark.parametrize(
    "tokens",
    [
        [],
        ["t3", "ticket", "merge", "9"],
        ["python"],
        ["python", "-m"],
        ["python", "-m", "pytest", "manage.py"],
        ["python", "-mpytest", "manage.py"],
        ["python", "-c", "manage.py"],
        ["python", "-ccode", "manage.py"],
        ["python", "other.py", "manage.py"],
        ["python", "-X", "manage.py"],
        ["pythonic", "manage.py", "ticket", "merge", "9"],
        ["manage.pyc", "ticket", "merge", "9"],
        ["git", "log", "manage.py"],
    ],
)
def test_a_command_that_does_not_launch_the_management_commands_is_left_alone(tokens: list[str]) -> None:
    assert t3_tokens(tokens) == tokens
