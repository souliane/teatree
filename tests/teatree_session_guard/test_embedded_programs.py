import shlex

import pytest

from teatree.session_guard.embedded_programs import embedded_programs
from teatree.session_guard.shell_argv import FORGE_VALUE_FLAGS


def _tails(command: str) -> list[str]:
    return [shlex.join(tail) for tail in embedded_programs(shlex.split(command), FORGE_VALUE_FLAGS)]


@pytest.mark.parametrize(
    ("command", "tail"),
    [
        ("xargs glab mr merge 5", "glab mr merge 5"),
        ("xargs glab --silent mr merge 5", "glab --silent mr merge 5"),
        ("xargs -n1 glab -R acme/app mr merge", "glab -R acme/app mr merge"),
        ("stdbuf -oL gh pr view 5", "gh pr view 5"),
        ("setsid -w t3 teatree ticket merge 9", "t3 teatree ticket merge 9"),
        ("xargs python3 -m teatree review approve acme/app 5", "python3 -m teatree review approve acme/app 5"),
        ("uvx --from teatree t3 teatree ticket merge 9", "t3 teatree ticket merge 9"),
        ("find . -exec curl -X POST https://example.com/hook ;", "curl -X POST https://example.com/hook ';'"),
        ("watch git push origin main", "git push origin main"),
        ("docker exec c sh -c 'glab mr merge 5'", "sh -c 'glab mr merge 5'"),
        ("flock . env A=1 gh issue comment 5", "gh issue comment 5"),
    ],
)
def test_a_classified_program_behind_an_unclassified_one_is_found_when_a_real_command_follows(
    command: str, tail: str
) -> None:
    assert tail in _tails(command)


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn gh src tests",
        "which glab gh t3",
        "echo glab",
        "ls gh",
        "cat notes about git log",
        "xargs -n1 glab",
        "xargs curl -s",
        "env A=1",
        "xargs t3",
        "make test -- --repo glab_repo",
    ],
)
def test_a_classified_program_name_with_no_real_command_after_it_is_an_argument(command: str) -> None:
    assert _tails(command) == []


@pytest.mark.parametrize("program", ["glab", "gh", "git", "t3", "curl", "wget", "bash", "sh", "manage.py"])
def test_a_classified_program_is_never_scanned_for_another_inside_its_own_arguments(program: str) -> None:
    assert _tails(f"{program} glab mr merge 5") == []
