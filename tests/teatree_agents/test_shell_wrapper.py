"""What a wrapper runs, where it runs it and the script a shell runs are read without being evaluated."""

import pytest

from teatree.agents.shell_wrapper import program_and_directories, relayed_command, unwrap, wrapper_script


@pytest.mark.parametrize(
    ("argv", "script"),
    [
        (["bash", "-c", "git status"], "git status"),
        (["bash", "-lc", "git status"], "git status"),
        (["sh", "-ec", "git status"], "git status"),
        (["bash", "-xc", "git status"], "git status"),
        (["bash", "-o", "posix", "-c", "git status"], "git status"),
        (["bash", "--rcfile", "/tmp/rc", "-c", "git status"], "git status"),
        (["bash", "--init-file", "/tmp/rc", "-lc", "git status"], "git status"),
        (["env", "LANG=C", "zsh", "-lc", "git status"], "git status"),
        (["bash", "script.sh"], None),
        (["git", "status"], None),
    ],
)
def test_the_script_a_shell_runs_is_read_however_its_options_are_written(argv: list[str], script: str | None) -> None:
    assert wrapper_script(argv) == script


@pytest.mark.parametrize(
    ("argv", "program", "directories"),
    [
        (["env", "-C", "/srv/x", "git", "status"], ["git", "status"], ["/srv/x"]),
        (["env", "--chdir=/srv/x", "git", "status"], ["git", "status"], ["/srv/x"]),
        (["env", "-C/srv/x", "git", "status"], ["git", "status"], ["/srv/x"]),
        (["sudo", "-D", "/srv/x", "-u", "u", "git", "status"], ["git", "status"], ["/srv/x"]),
        (["uv", "run", "--project=/srv/x", "pytest"], ["pytest"], ["/srv/x"]),
        (["env", "-S", "git commit -n", "-m", "x"], ["git", "commit", "-n", "-m", "x"], []),
        (["LANG=C", "timeout", "5", "git", "status"], ["git", "status"], []),
    ],
)
def test_wrappers_are_taken_off_and_the_directories_they_run_in_are_named(
    argv: list[str], program: list[str], directories: list[str]
) -> None:
    assert program_and_directories(argv) == (program, directories)


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "--frobnicate", "git", "status"],
        ["sudo", "-s", "git", "status"],
        ["timeout", "--foo", "5", "git", "status"],
        ["timeout"],
        ["env", "-C"],
        ["xargs", "git", "commit", "-m", "x"],
        ["parallel", "git", ":::", "status"],
        ["env", "-S", "git 'commit", "ls"],
    ],
)
def test_a_wrapper_word_the_model_does_not_know_is_named_only_by_a_strict_reading(argv: list[str]) -> None:
    assert unwrap(argv, strict=True).why
    assert unwrap(argv).why == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "-i", "LANG=C", "git", "status"],
        ["nice", "-5", "pytest"],
        ["uv", "run", "--frozen", "-m", "pytest", "-q"],
        ["flock", "/tmp/lock", "git", "status"],
        ["git", "status"],
    ],
)
def test_a_wrapper_with_only_known_words_is_understood(argv: list[str]) -> None:
    unwrapped = unwrap(argv, strict=True)

    assert unwrapped.why == ""
    assert unwrapped.program[-1] in {"status", "pytest", "-q"}


def test_a_lenient_reading_skips_an_option_it_does_not_know_and_reaches_the_program() -> None:
    assert unwrap(["sudo", "-A", "-u", "root", "git", "status"]).program == ["git", "status"]
    assert (
        unwrap(["sudo", "-A", "-u", "root", "git", "status"], strict=True).why
        == "sudo -A is not an option this reader knows"
    )


@pytest.mark.parametrize(
    ("argv", "relayed"),
    [
        (["xargs", "git", "commit", "-n"], ["git", "commit", "-n"]),
        (["xargs", "-0", "-n", "1", "-I", "{}", "rm", "{}"], ["rm", "{}"]),
        (["/usr/bin/xargs", "--null", "git", "add"], ["git", "add"]),
        (["parallel", "git", ":::", "status"], ["git", ":::", "status"]),
        (["find", ".", "-exec", "git", "commit", "-n", ";"], ["git", "commit", "-n"]),
        (["find", ".", "-okdir", "rm", "{}", "+", "-print"], ["rm", "{}"]),
        (["find", ".", "-name", "x"], []),
        (["git", "status"], []),
        ([], []),
    ],
)
def test_the_command_a_relay_starts_is_read_as_written(argv: list[str], relayed: list[str]) -> None:
    assert relayed_command(argv) == relayed
