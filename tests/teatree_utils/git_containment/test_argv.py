import pytest

from teatree.utils.git_containment.argv import (
    ArgvRefusalError,
    Hooks,
    carried,
    exempt,
    gate_verb,
    names_no_verify,
    run_time_hook_word,
    said,
    with_hooks_word,
)


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (
            Hooks.RAN_ELSEWHERE.on(["git", "-C", "r", "commit", "-m", "x"]),
            ["git", "-C", "r", "commit", "--no-verify", "-m", "x"],
        ),
        (Hooks.RAN_ELSEWHERE.on(["git", "push", "--no-verify", "origin"]), ["git", "push", "--no-verify", "origin"]),
        (Hooks.FAST_FORWARD_ONLY.on(["git", "merge", "main"]), ["git", "merge", "--ff-only", "main"]),
        (Hooks.FAST_FORWARD_ONLY.on(["git", "pull", "--ff-only"]), ["git", "pull", "--ff-only"]),
        (["git", "commit", "-m", "x", "--", "--no-verify"], ["git", "commit", "-m", "x", "--", "--no-verify"]),
        (["git", "merge", "--ff-only", "main"], ["git", "merge", "--ff-only", "main"]),
        (["git", "push", "-n", "origin"], ["git", "push", "-n", "origin"]),
        (["git", "status"], ["git", "status"]),
        (
            ["git", "commit", "--message", "- run the new linter"],
            ["git", "commit", "--message", "- run the new linter"],
        ),
        (["git", "commit", "-m", "--no-verify"], ["git", "commit", "-m", "--no-verify"]),
        (["git", "commit", "-qm", "-n"], ["git", "commit", "-qm", "-n"]),
        (["git", "merge", "-m", "--no-verify", "side"], ["git", "merge", "-m", "--no-verify", "side"]),
        (Hooks.NO_COMMIT.on(["git", "merge", "--no-ff", "side"]), ["git", "merge", "--no-commit", "--no-ff", "side"]),
        (Hooks.RECORD_ONLY.on(["git", "push", "origin", "a:b"]), ["git", "push", "--no-verify", "origin", "a:b"]),
    ],
    ids=[
        "word-adds-no-verify-after-the-verb",
        "word-keeps-one-flag",
        "word-adds-ff-only",
        "word-keeps-ff-only",
        "path-after-double-dash",
        "ff-only-spelled-without-a-word-is-git's-own",
        "push-dry-run-is-not-a-hook-flag",
        "not-a-gate-verb",
        "subject-starting-with-a-dash",
        "message-equal-to-the-flag-is-a-value",
        "short-message-equal-to-n-is-a-value",
        "merge-message-equal-to-the-flag-is-a-value",
        "word-stops-the-merge-before-its-commit",
        "record-word-adds-no-verify",
    ],
)
def test_the_argv_git_runs(cmd: list[str], expected: list[str]) -> None:
    assert with_hooks_word(cmd) == expected


@pytest.mark.parametrize(
    "cmd",
    [
        ["git", "commit", "--no-verify", "-m", "x"],
        ["git", "commit", "-nm", "x"],
        ["git", "commit", "-qn", "-m", "x"],
        ["git", "push", "--no-verify", "origin"],
        ["git", "merge", "--no-verify", "main"],
        Hooks.FAST_FORWARD_ONLY.on(["git", "commit", "-m", "x"]),
        Hooks.RAN_ELSEWHERE.on(["git", "status"]),
        Hooks.RAN_ELSEWHERE.on(["git"]),
        Hooks.NO_COMMIT.on(["git", "pull"]),
        Hooks.NO_COMMIT.on(["git", "commit", "-m", "x"]),
        Hooks.RECORD_ONLY.on(["git", "commit", "-m", "x"]),
        Hooks.RECORD_ONLY.on(["git", "merge", "side"]),
    ],
    ids=[
        "flag-without-the-word",
        "short-flag-in-a-cluster",
        "short-flag-ending-a-cluster",
        "push-flag-without-the-word",
        "merge-flag-without-the-word",
        "fast-forward-commit",
        "word-on-a-verb-without-gate-hooks",
        "word-without-a-verb",
        "no-commit-pull",
        "no-commit-commit",
        "record-commit",
        "record-merge",
    ],
)
def test_a_hooks_flag_without_the_word_or_a_word_that_does_not_fit_is_refused(cmd: list[str]) -> None:
    with pytest.raises(ArgvRefusalError):
        with_hooks_word(cmd)


@pytest.mark.parametrize(
    ("verb", "hooks", "expected"),
    [
        ("commit", None, False),
        ("commit", Hooks.RAN_ELSEWHERE, True),
        ("merge", Hooks.FAST_FORWARD_ONLY, True),
        ("pull", Hooks.FAST_FORWARD_ONLY, True),
        ("push", Hooks.FAST_FORWARD_ONLY, False),
        ("merge", Hooks.NO_COMMIT, True),
        ("commit", Hooks.NO_COMMIT, False),
        ("push", Hooks.RECORD_ONLY, True),
        ("commit", Hooks.RECORD_ONLY, False),
    ],
)
def test_only_the_callers_word_exempts_a_gate_verb(verb: str, hooks: Hooks | None, *, expected: bool) -> None:
    assert exempt(verb, hooks) is expected


def test_a_runner_that_rebuilds_the_argv_keeps_the_callers_word() -> None:
    source = Hooks.FAST_FORWARD_ONLY.on(["merge", "main"])

    rebuilt = carried(source, ["git", "-C", "r", *source])

    assert said(rebuilt) is Hooks.FAST_FORWARD_ONLY
    assert said(carried(["merge", "main"], ["git", "merge", "main"])) is None


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["merge", "side"], "merge"),
        (["merge", "--abort"], None),
        (["merge", "--quit"], None),
        (["merge", "--abort", "side"], "merge"),
        (["merge", "-m", "--abort", "side"], "merge"),
        (["commit", "--abort"], "commit"),
        (["status"], None),
        ([], None),
    ],
    ids=["merge", "abort", "quit", "abort-with-more", "message-spelling-abort", "commit", "not-a-gate", "nothing"],
)
def test_only_the_whole_of_a_merge_abort_or_quit_fires_no_gate_hook(words: list[str], expected: str | None) -> None:
    assert gate_verb(words) == expected


@pytest.mark.parametrize("flag", ["--no-verify", "--no-verif", "--no-veri", "--no-v"])
def test_any_unique_prefix_git_reads_as_the_flag_is_the_flag(flag: str) -> None:
    argv = ["git", "commit", flag, "-m", "x"]

    assert names_no_verify(argv)
    with pytest.raises(ArgvRefusalError):
        with_hooks_word(argv)


@pytest.mark.parametrize("words", [["--no-edit"], ["--no-"], ["-m", "--no-veri"], ["--verbose"], ["--", "--no-v"]])
def test_another_option_or_a_value_that_spells_the_flag_is_not_the_flag(words: list[str]) -> None:
    assert not names_no_verify(["git", "commit", *words])


def _literal(word: str) -> bool:
    return "$" not in word and "`" not in word


@pytest.mark.parametrize(
    ("argv", "word"),
    [
        (("git", "commit", "$a", "-m", "x"), "$a"),
        (("git", "commit", "$(echo", "-n)", "-m", "x"), "$(echo"),
        (("$g", "commit", "-n", "-m", "x"), "$g"),
        (("git", "merge", "$OPTS", "feature"), "$OPTS"),
        (("git", "commit", "-$X", "-m", "x"), "-$X"),
        (("git", "commit", "--$X", "-m", "x"), "--$X"),
        (("git", "-c", "$SETTING", "commit", "-m", "x"), "$SETTING"),
        (("git", "--git-dir=$D", "commit", "-m", "x"), "--git-dir=$D"),
    ],
)
def test_a_commit_word_known_only_at_run_time_that_may_be_an_option_is_named(argv: tuple[str, ...], word: str) -> None:
    assert run_time_hook_word(argv, _literal) == word


@pytest.mark.parametrize(
    "argv",
    [
        ("git", "commit", "-m", "$(cat <<'EOF'\nfix\nEOF\n)"),
        ("git", "commit", "-m", "$MSG"),
        ("git", "commit", "-m$MSG"),
        ("git", "commit", "-F", "$f"),
        ("git", "commit", "--author=$A", "-m", "x"),
        ("git", "commit", "-m", "x", "--", "$F"),
        ("git", "push", "origin", "$BRANCH"),
        ("git", "pull", "origin", "$BRANCH"),
        ("git", "add", "$F"),
        ("git", "-C", "$D", "commit", "-m", "x"),
        ("git", "commit", "-m", "x"),
    ],
)
def test_a_commit_message_a_path_or_another_verb_known_only_at_run_time_is_no_option(argv: tuple[str, ...]) -> None:
    assert run_time_hook_word(argv, _literal) is None
