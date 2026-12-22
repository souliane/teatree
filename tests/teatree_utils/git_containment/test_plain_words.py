"""Which words of a git call git takes plainly: read deny-by-default for the options that can change what it runs."""

import pytest

from teatree.utils.git_containment.plain_words import config_reads, unplain_word

PLAIN = [
    ["git", "status"],
    ["git", "--no-pager", "-c", "user.name=x", "-C", "/r", "log"],
    ["git", "--exec-path"],
    ["git", "--list-cmds=main"],
    ["git", "-c", "user.email=x@example.net", "-c", "color.ui=always", "log"],
    ["git", "switch", "-c", "wt/x"],
    ["git", "commit", "-c", "HEAD"],
    ["git", "clone", "https://example.net/r.git"],
    ["git", "clone", "--depth", "1", "-b", "main", "https://example.net/r.git", "dir"],
    ["git", "clone", "-c", "user.name=x", "https://example.net/r.git"],
    ["git", "clone", "--conf", "user.name=x", "https://example.net/r.git"],
    ["git", "init"],
    ["git", "init", "--shared=group", "-b", "main"],
    ["git", "submodule", "update", "--init"],
    ["git", "submodule", "update", "--init", "--recursive", "--depth", "1"],
    ["git", "config", "user.email", "x"],
    ["git", "config", "--get", "core.pager"],
    ["git", "config", "--file", ".git/config", "user.name", "x"],
]


@pytest.mark.parametrize("argv", PLAIN)
def test_ordinary_git_words_are_taken_plainly(argv: list[str]) -> None:
    assert unplain_word(argv) is None


@pytest.mark.parametrize(
    ("argv", "unplain"),
    [
        (["git", "--frob", "status"], "--frob"),
        (["git", "--git-d=/r/.git", "status"], "--git-d=/r/.git"),
        (["git", "--exec-path=/tmp/x", "status"], "--exec-path=/tmp/x"),
        (["git", "--git-dir", "/r/.git", "status"], "--git-dir"),
        (["git", "--work-tree=/r", "status"], "--work-tree=/r"),
        (["git", "--namespace=x", "push"], "--namespace=x"),
        (["git", "--super-prefix=x", "status"], "--super-prefix=x"),
        (["git", "--attr-source", "HEAD", "status"], "--attr-source"),
        (["git", "--attr-source=HEAD", "diff"], "--attr-source=HEAD"),
        (["git", "-c", "core.pager=less", "log"], "-c core.pager=less"),
        (["git", "--config-env=core.editor=EDITOR", "commit"], "--config-env=core.editor=EDITOR"),
        (["git", "--config-env", "credential.helper=H", "push"], "--config-env credential.helper=H"),
        (["git", "clone", "-c", "core.pager=less", "u"], "clone -c core.pager=less"),
        (["git", "clone", "--con", "core.pager=less", "u"], "clone --con core.pager=less"),
        (["git", "clone", "--conf=core.pager=less", "u"], "clone --conf=core.pager=less"),
        (["git", "clone", "--config", "core.sshCommand=x", "u"], "clone --config core.sshCommand=x"),
        (["git", "clone", "-qc", "user.name=x", "u"], "clone -qc"),
        (["git", "clone", "-ccore.pager=less", "u"], "clone -ccore.pager=less"),
        (["git", "clone", "--te", "/tmp/t", "u"], "clone --te"),
        (["git", "clone", "--template=/tmp/t", "u"], "clone --template=/tmp/t"),
        (["git", "clone", "--upload-pack=cmd", "u"], "clone --upload-pack=cmd"),
        (["git", "init", "--template=/tmp/t"], "init --template=/tmp/t"),
        (["git", "submodule", "foreach", "git status"], "submodule foreach"),
        (["git", "submodule"], "submodule with no subcommand"),
        (["git", "config", "core.pager", "less"], "config core.pager"),
        (["git", "config", "set", "core.pager", "less"], "config core.pager"),
        (["git", "config", "--value", "x", "core.pager", "less"], "config core.pager"),
        (["git", "config", "--url", "https://example.net", "core.pager", "less"], "config core.pager"),
        (["git", "config", "--unset", "credential.helper"], "config credential.helper"),
        (["git", "config", "--edit"], "config --edit"),
        (["git", "config", "edit"], "config edit"),
        (["git", "config", "--rename-section", "a", "alias"], "config --rename-section"),
    ],
)
def test_a_git_word_that_may_change_what_git_runs_or_where_is_named(argv: list[str], unplain: str) -> None:
    assert unplain_word(argv) == unplain


@pytest.mark.parametrize(
    ("words", "reads"),
    [
        (["get", "core.pager"], True),
        (["--global", "--get", "core.pager"], True),
        (["--value", "x", "--get", "core.pager"], True),
        (["core.pager", "get"], False),
        (["core.pager", "less", "--get"], False),
        (["--get", "--unset", "core.pager"], False),
    ],
)
def test_a_config_call_reads_only_with_the_read_form_where_git_reads_it(words: list[str], *, reads: bool) -> None:
    assert config_reads(words) is reads
