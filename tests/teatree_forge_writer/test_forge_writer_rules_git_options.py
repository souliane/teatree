"""The option check refuses a program-naming option on its own, so widening the subcommand allow-list cannot reopen it."""

import pytest

from teatree.forge_writer.rules.git_options import parse, program_option_refusal


@pytest.mark.parametrize("option", ["--extcmd=touch x", "--ext=touch x"], ids=["full", "abbreviated"])
def test_the_external_diff_command_option_is_refused_whichever_subcommand_carries_it(option: str) -> None:
    assert "names a program" in program_option_refusal("difftool", [option])


@pytest.mark.parametrize("flag", ["--no-advice", "--no-lazy-fetch"])
def test_a_valueless_flag_of_a_newer_git_leaves_the_subcommand_found(flag: str) -> None:
    parsed = parse(["--no-pager", flag, "-P", "push", "origin", "HEAD:refs/heads/master"])

    assert (parsed.refusal, parsed.subcommand) == ("", 3)
