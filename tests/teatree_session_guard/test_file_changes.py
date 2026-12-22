"""The files a part changes by name: what a remover, a mover, a copier, an extractor or an in-place editor names."""

import pytest

from teatree.session_guard.file_changes import Change, changes_files, named_changes, unread_change


@pytest.mark.parametrize(
    ("argv", "changes"),
    [
        (
            ("rm", "-rf", "a", "b"),
            (Change("a", recursive=True, removes=True), Change("b", recursive=True, removes=True)),
        ),
        (("rm", "-f", "x"), (Change("x", removes=True),)),
        (("rm", "--recursive", "--", "-x"), (Change("-x", recursive=True, removes=True),)),
        (("mv", "a", "b"), (Change("a", recursive=True), Change("b", recursive=True, overwrites=True))),
        (("cp", "-r", "a", "b"), (Change("b", recursive=True, overwrites=True),)),
        (("cp", "-t", "d", "a", "b"), (Change("d", overwrites=True),)),
        (("cp", "--target-directory=d", "a"), (Change("d", overwrites=True),)),
        (("ln", "-sf", "/dev/null", "cfg"), (Change("cfg", overwrites=True),)),
        (("install", "-m", "755", "a", "b"), (Change("b", overwrites=True),)),
        (("rsync", "-a", "src/", "dst/"), (Change("dst/", recursive=True, overwrites=True),)),
        (("tee", "f"), (Change("f", overwrites=True),)),
        (("tee", "-a", "f"), (Change("f"),)),
        (("dd", "if=a", "of=b"), (Change("b", overwrites=True),)),
        (("truncate", "-s", "0", "f"), (Change("f"),)),
        (("chmod", "-R", "000", ".git"), (Change(".git", recursive=True),)),
        (("find", ".git", "-name", "x", "-delete"), (Change(".git", recursive=True, removes=True, whole=False),)),
        (
            ("find", ".", "-name", "x", "-exec", "rm", "{}", "+"),
            (Change(".", recursive=True, removes=True, whole=False),),
        ),
        (("tar", "xf", "a.tar", "-C", ".git"), (Change(".git", recursive=True),)),
        (("tar", "-x", "-f", "a.tar", "--directory=hooks"), (Change("hooks", recursive=True),)),
        (("tar", "-xf", "a.tar"), (Change(".", recursive=True),)),
        (("tar", "czf", "out.tgz", "."), (Change("out.tgz", overwrites=True),)),
        (("unzip", "-o", "a.zip", "-d", ".git/hooks"), (Change(".git/hooks", recursive=True),)),
        (("unzip", "a.zip"), (Change(".", recursive=True),)),
        (("sed", "-i", "s/a/b/", "f.txt"), (Change("s/a/b/"), Change("f.txt"))),
        (("perl", "-pi", "-e", "1", "f.txt"), (Change("1"), Change("f.txt"))),
    ],
)
def test_a_file_changer_names_the_files_it_changes(argv: tuple[str, ...], changes: tuple[Change, ...]) -> None:
    assert named_changes(argv) == changes


@pytest.mark.parametrize(
    "argv",
    [
        ("find", ".", "-name", "x"),
        ("sed", "-n", "p", "f"),
        ("perl", "-ne", "print", "f"),
        ("python3", "x.py"),
        ("pytest", "tests"),
        ("cat", "f"),
        ("git", "status"),
    ],
)
def test_a_program_that_names_no_file_it_changes_has_no_named_change(argv: tuple[str, ...]) -> None:
    assert named_changes(argv) == ()


@pytest.mark.parametrize(
    ("argv", "changes"),
    [
        (("git", "config", "user.name", "x"), True),
        (("git", "config", "--get", "user.name"), False),
        (("rm", "x"), True),
        (("python3", "-c", "print(1)"), False),
    ],
)
def test_a_part_changes_files_by_name_or_by_writing_gits_settings(argv: tuple[str, ...], *, changes: bool) -> None:
    assert changes_files(argv) is changes


@pytest.mark.parametrize(
    ("argv", "changes"),
    [
        (("find", "-D", "tree", ".git", "-delete"), (Change(".git", recursive=True, removes=True, whole=False),)),
        (("find", "-O3", "-L", ".git", "-delete"), (Change(".git", recursive=True, removes=True, whole=False),)),
        (("find", "-name", "x", "-delete"), (Change(".", recursive=True, removes=True, whole=False),)),
        (("rm", "--rec", "a"), (Change("a", recursive=True, removes=True),)),
        (("rm", "--r", "a"), (Change("a", recursive=True, removes=True),)),
        (("rm", "--frobnicate", "a"), (Change("a", recursive=True, removes=True),)),
        (("rm", "--force", "a"), (Change("a", removes=True),)),
        (("cp", "--arch", "a", "b"), (Change("b", recursive=True, overwrites=True),)),
        (("cp", "--recursive=always", "a", "b"), (Change("b", recursive=True, overwrites=True),)),
        (
            ("rsync", "-a", "--delete", "src/", "dst/"),
            (Change("dst/", recursive=True, removes=True, overwrites=True),),
        ),
        (("rsync", "-a", "--del", "s/", "d/"), (Change("d/", recursive=True, removes=True, overwrites=True),)),
        (
            ("rsync", "--remove-source-files", "a", "d/"),
            (Change("a", removes=True), Change("d/", overwrites=True)),
        ),
        (("rsync", "--remov", "a", "d/"), (Change("a", removes=True), Change("d/", overwrites=True))),
    ],
)
def test_a_changer_is_read_the_way_its_program_parses_its_options(
    argv: tuple[str, ...], changes: tuple[Change, ...]
) -> None:
    assert named_changes(argv) == changes


@pytest.mark.parametrize(
    ("argv", "unread"),
    [
        (("find", "-X", ".git", "-delete"), "-X"),
        (("find", "--frob", ".git", "-exec", "rm", "{}", "+"), "--frob"),
        (("find", "-L", ".git", "-delete"), ""),
        (("find", "-name", "x", "-delete"), ""),
        (("rm", "-rf", "x"), ""),
    ],
)
def test_a_find_option_this_screen_does_not_know_before_the_paths_is_named(argv: tuple[str, ...], unread: str) -> None:
    assert unread_change(argv) == unread
