# test-path: cross-cutting — one root rule serves every recursive reader, the shell allowlist and the file tools.
"""A recursive read starts inside a root the run works in and never above a protected place.

The path rules check each path a command names, so a reader rooted ABOVE a protected directory (`grep -r foo ~`)
walked into it without naming it. Every command that can recurse now names a root, and the root must lie in
the work directory, ``~/workspace``, ``~/teatree``, ``/tmp`` or ``/var/tmp`` and must not contain a protected place.
"""

from pathlib import Path

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_command, classify_tool_call
from teatree.agents.coordinator_path_rules import ProtectedPaths

HOME = Path("/srv/USER")
WORKDIR = HOME / ".local" / "share" / "teatree" / "coordinator"


@pytest.fixture
def places() -> ProtectedPaths:
    return ProtectedPaths(workdir=WORKDIR, home=HOME, places=[Path("/tmp/teatree-keys")])


def _refused(places: ProtectedPaths, command: str) -> bool:
    return classify_command(command, CLAUDE_VOCABULARY, places) is not None


@pytest.mark.parametrize(
    "command",
    [
        "grep -r foo /srv/USER",
        "grep -rn foo /srv/USER",
        "grep -r foo /srv/USER/",
        "grep -rl foo ~",
        "grep -r foo /home",
        "grep -r foo /",
        "grep -r foo /var",
        "grep -r foo /var/lib",
        "grep -r foo /etc",
        "grep -r foo /root",
        "grep -rI foo /srv/USER",
        "grep -rIh foo /srv/USER --include=auth.json",
        "grep -ri password /srv/USER",
        "grep --recursive foo /srv/USER",
        "grep -d recurse foo /srv/USER",
        "grep --directories=recurse foo /srv/USER",
        "grep -r foo /srv/USER/.local",
        "grep -r foo /srv/USER/.config",
        "egrep -r foo /srv/USER",
        "fgrep -r foo /srv/USER",
        "grep -r foo /srv/USER/workspace /srv/USER",
        "rg foo /srv/USER",
        "rg --hidden foo ~",
        "rg -uuu foo /srv/USER",
        "rg -e foo /srv/USER",
        "rg --files /srv/USER",
        "rg foo /",
        "diff -rN /srv/USER /tmp/e",
        "diff -r /srv/USER /tmp/x",
        "diff -rq /srv/USER /srv/USER",
        "diff -N /etc /tmp/x",
        "find / -name auth.json",
        "find / -name auth.json -exec cat {} +",
        "find /srv/USER -type f",
        "find ~ -name '*.json'",
        "find /etc -name '*.conf'",
        "find -L /tmp -name x",
        "find /tmp -files0-from /tmp/list",
        "ls -R ~",
        "ls -lR /srv/USER",
        "ls --recursive /",
        "du -a ~",
        "du -a /srv/USER",
        "du /var/lib",
        "tree -a ~",
        "tree /srv/USER",
        "tree /etc",
        "git grep -e x -- /srv/USER",
        "git -C /srv/USER grep foo",
        "git grep --untracked foo",
        "cd /srv/USER && grep -r foo",
        "cd /srv/USER && rg foo",
        "cd /srv/USER && find . -name x",
        "cd /srv/USER && git grep foo",
        "grep -R foo /tmp/x",
        "grep -r foo /tmp-evil",
        "grep -r foo /tmpevil/x",
        "grep -r foo /var/tmpx",
        "grep -r foo /srv/USER/workspace-evil",
        "grep -r foo /srv/USER/teatree-deploy",
        "find -H /srv/USER -name x",
        "find -P / -name x",
        "find -O3 / -name x",
        "find -D tree / -name x",
        "find -H -P / -name x",
        "grep --dereference-recursive foo /tmp/x",
        "rg -L foo /tmp/x",
        "rg --follow foo /tmp/x",
        "find -L /tmp/x -name y",
        "ls -RL /tmp/x",
    ],
)
def test_a_recursive_reader_rooted_outside_the_allowed_roots_or_following_links_is_refused(
    places: ProtectedPaths, command: str
) -> None:
    assert _refused(places, command), command


@pytest.mark.parametrize(
    "command",
    [
        "cp -r /srv/USER /tmp/copy",
        "rsync -a /srv/USER/ /tmp/copy/",
        "tar cf - /srv/USER",
        "fd auth /srv/USER",
        "ag foo /srv/USER",
        "ack foo /srv/USER",
        "locate auth.json",
        "xargs cat",
    ],
)
def test_a_program_that_copies_or_searches_the_tree_is_not_on_the_allowlist(
    places: ProtectedPaths, command: str
) -> None:
    assert _refused(places, command), command


@pytest.mark.parametrize(
    "command",
    [
        "grep -r foo /srv/USER/workspace",
        "grep -r foo /srv/USER/workspace/t3-workspaces/t3-teatree/x/repo",
        "grep -rn foo /srv/USER/teatree",
        "grep -r foo .",
        "grep -r foo src",
        "grep -r foo",
        "grep -rn foo /tmp/x",
        "grep foo notes.txt",
        "grep -n foo /srv/USER/workspace/a.txt",
        "rg foo /var/tmp/scratch",
        "rg foo /srv/USER/workspace",
        "rg foo",
        "rg --files",
        "diff -r /tmp/a /tmp/b",
        "diff /tmp/a.txt /tmp/b.txt",
        "find /srv/USER/workspace -name '*.py'",
        "find . -name x",
        "find -H /tmp/x -name x",
        "find /tmp/x /var/tmp/y -type f",
        "ls /srv/USER",
        "ls -la /srv/USER",
        "ls -R /tmp/x",
        "ls -R",
        "du -sh /srv/USER",
        "du -s /srv/USER /var/lib",
        "du --max-depth=0 /var",
        "du -sh /tmp/x",
        "du -h /tmp/x",
        "tree /srv/USER/teatree",
        "tree -L 2 /tmp/x",
        "git grep -e x -- src",
        "git grep foo",
        "git -C /srv/USER/workspace/t3-workspaces/x/repo grep foo",
    ],
)
def test_a_recursive_read_inside_the_allowed_roots_is_allowed(places: ProtectedPaths, command: str) -> None:
    assert not _refused(places, command), command


@pytest.mark.parametrize(
    "command", ["grep -r foo /tmp", "find /tmp -name x", "rg foo /tmp", "ls -R /tmp", "tree /tmp", "du -a /tmp"]
)
def test_a_root_that_contains_a_protected_place_is_refused(places: ProtectedPaths, command: str) -> None:
    assert _refused(places, command), command
    assert not _refused(places, command.replace("/tmp", "/tmp/other")), command


def test_a_link_out_of_an_allowed_root_is_refused_as_its_target(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "work" / "link").symlink_to(tmp_path / "outside")
    places = ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "home", places=[], roots=[tmp_path / "work"])

    assert _refused(places, "grep -r foo link")
    assert _refused(places, f"grep -r foo {tmp_path / 'outside'}")
    assert not _refused(places, "grep -r foo .")
    assert not _refused(places, f"grep -r foo {tmp_path / 'work'}")


def test_a_directory_operand_of_diff_is_a_root_even_without_the_recursive_flag(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "outside").mkdir()
    places = ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "home", places=[], roots=[tmp_path / "work"])

    assert _refused(places, f"diff -N {tmp_path / 'outside'} {tmp_path / 'work'}")
    assert not _refused(places, "diff -N . .")


def test_a_flag_value_that_names_a_path_is_checked_like_a_path_word(places: ProtectedPaths) -> None:
    assert _refused(places, "diff --from-file=/srv/USER/.netrc /tmp/x")
    assert _refused(places, "grep --exclude-from=/srv/USER/.ssh/id_rsa foo /tmp/x")
    assert not _refused(places, "grep -r --include='*.py' foo /tmp/x")


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Grep", {"pattern": "x", "path": "/srv/USER"}),
        ("Grep", {"pattern": "x", "path": "/"}),
        ("Grep", {"pattern": "x", "path": "/srv/USER/.codex"}),
        ("Glob", {"pattern": "**/auth.json", "path": "/srv/USER"}),
        ("Glob", {"pattern": "/srv/USER/**/auth.json"}),
        ("Glob", {"pattern": "/**/auth.json"}),
        ("Glob", {"pattern": "**/*.json", "path": "/"}),
        ("Glob", {"pattern": "../../**/auth.json"}),
        ("Glob", {"pattern": "/srv/USER/.codex/*"}),
    ],
)
def test_the_search_tools_refuse_a_root_above_a_protected_place(
    places: ProtectedPaths, tool: str, tool_input: dict[str, str]
) -> None:
    assert classify_tool_call(tool, tool_input, CLAUDE_VOCABULARY, places) is not None, tool_input


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Grep", {"pattern": "x"}),
        ("Grep", {"pattern": "x", "path": "/srv/USER/workspace"}),
        ("Grep", {"pattern": "x", "path": "src"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Glob", {"pattern": "**/*.py", "path": "/tmp/x"}),
        ("Glob", {"pattern": "/srv/USER/workspace/**/*.py"}),
        ("Glob", {"pattern": "*.md"}),
        ("Glob", {"pattern": "/srv/USER/*", "path": "/"}),
    ],
)
def test_the_search_tools_allow_a_root_inside_the_allowed_roots(
    places: ProtectedPaths, tool: str, tool_input: dict[str, str]
) -> None:
    assert classify_tool_call(tool, tool_input, CLAUDE_VOCABULARY, places) is None, tool_input


@pytest.mark.parametrize(
    "command",
    [
        "grep -rs foo /srv/USER",
        "rg -s foo /srv/USER",
        "tree -s /srv/USER",
        "ls -sR /srv/USER",
        "grep --rec foo /srv/USER",
        "grep --recur foo /srv/USER",
        "grep --recursi foo /srv/USER",
        "grep --dereference-r foo /tmp/x",
        "ls --rec /srv/USER",
        "ls --recurs /",
        "diff --rec /srv/USER /tmp/x",
        "grep -efoo -r /srv/USER",
        "grep -ie foo -r /srv/USER",
        "grep --regexp=foo -r /srv/USER",
        "grep --regex=foo -r /srv/USER",
        "grep -efoo /srv/USER/.codex/state",
        "rg -efoo /srv/USER",
        "rg --regexp=foo /srv/USER",
        "rg --file=/tmp/patterns /srv/USER",
        "grep --exclude-from=/srv/USER/.codex/state foo /tmp/x",
        "diff --from-file=/srv/USER/.codex/state /tmp/x",
        "sort --out=/tmp/x /tmp/y",
        "sort --output=/tmp/x /tmp/y",
        "sort --o=/tmp/x /tmp/y",
        "tail --fol /tmp/x",
        "tail --foll /tmp/x",
    ],
)
def test_a_long_option_abbreviation_and_an_attached_pattern_flag_cannot_hide_a_walk_or_a_write(
    places: ProtectedPaths, command: str
) -> None:
    assert _refused(places, command), command


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn foo /tmp/x",
        "grep -rn --include='*.py' foo /tmp/x",
        "grep -rn --exclude-dir=node_modules foo /tmp/x",
        "grep -e foo -r /tmp/x",
        "grep --regexp=foo -r /tmp/x",
        "rg --regexp=foo /tmp/x",
        "rg -efoo /tmp/x",
        "jq --arg n 12 '.[]' /tmp/x/a.json",
        "sort --reverse /tmp/x",
        "tail --lines=5 /tmp/x",
        "ls --all --almost-all /tmp/x",
        "wc --lines /tmp/x",
    ],
)
def test_the_ordinary_spellings_of_those_options_stay_allowed(places: ProtectedPaths, command: str) -> None:
    assert not _refused(places, command), command
