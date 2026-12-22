import pytest

from teatree.hooks.gate_bypass_invocation import embedded_commands, runs_python, teatree_arguments

REST = ["teatree", "gate", "plan", "disable"]


@pytest.mark.parametrize(
    "words",
    [
        ["t3", *REST],
        ["/usr/local/bin/t3", *REST],
        ["teatree", *REST],
        ["django-admin", *REST],
        ["python", "-m", "teatree", *REST],
        ["python3.13", "-m", "t3", *REST],
        ["python", "manage.py", *REST],
        ["python", "/srv/app/manage.py", *REST],
        ["uv", "run", "t3", *REST],
        ["uv", "run", "--with", "extra", "python", "-m", "teatree", *REST],
        ["docker", "compose", "exec", "worker", "t3", *REST],
        ["kubectl", "exec", "pod", "--", "t3", *REST],
    ],
)
def test_every_wrapper_of_the_cli_yields_the_arguments_after_the_entry_point(words: list[str]) -> None:
    assert REST in teatree_arguments(words)


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["echo", "t3", *REST],
        ["grep", "-rn", "t3", "docs"],
        ["python", "-c", "print(1)"],
        ["python", "script.py", *REST],
        ["git", "push", "origin", "main"],
        ["docker", "logs", "worker"],
    ],
)
def test_a_command_that_only_mentions_the_cli_is_not_a_cli_call(words: list[str]) -> None:
    assert teatree_arguments(words) == []


def test_eval_and_a_runners_quoted_command_are_passed_on_as_text() -> None:
    assert embedded_commands(["eval", "t3 teatree gate skill-loading disable"]) == [
        "t3 teatree gate skill-loading disable"
    ]
    assert embedded_commands(["ssh", "box", "t3 teatree gate status"]) == ["t3 teatree gate status"]
    assert embedded_commands(["ssh", "box", "uptime"]) == []
    assert embedded_commands(["ls", "-la"]) == []
    assert embedded_commands([]) == []


def test_python_programs_are_recognised_by_name() -> None:
    assert runs_python(["python3"]) is True
    assert runs_python(["/usr/bin/python3.13", "-c", "x"]) is True
    assert runs_python(["pytest"]) is False
    assert runs_python([]) is False
