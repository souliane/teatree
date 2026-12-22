"""A summary bullet reads back as the (file, text) it was written from."""

from itertools import starmap

import pytest

from teatree.core.review.summary_bullet import listed_bullets, read_bullet, summary_bullet


@pytest.mark.parametrize(
    ("file", "said"),
    [
        ("a.py", "the query repeats"),
        ("", "the query repeats"),
        ("", "`poll.py`: the deadline never expires"),
        ("", "`retry()` ignores the deadline"),
        ("", "\\`a\\` literal"),
        ("", "\\ the backslash opens it"),
        ("poll.py", "`retry()`: the deadline never expires"),
        ("worker.py:12", "the rollback is skipped"),
    ],
)
def test_a_bullet_reads_back_as_written(file: str, said: str) -> None:
    assert read_bullet(summary_bullet(file, said).removeprefix("- ")) == (file, said)


def test_a_file_and_line_span_is_that_files_point() -> None:
    bullet = summary_bullet("a.py", "Blocker: the query repeats", line=99)

    assert bullet == "- `a.py:99`: Blocker: the query repeats"
    assert read_bullet(bullet.removeprefix("- ")) == ("a.py", "Blocker: the query repeats")


def test_a_file_named_like_a_line_does_not_read_as_that_line_of_another_file() -> None:
    named, line = summary_bullet("worker.py:12", "x"), summary_bullet("worker.py", "x", line=12)

    assert named != line
    assert [read_bullet(bullet.removeprefix("- ")) for bullet in (named, line)] == [
        ("worker.py:12", "x"),
        ("worker.py", "x"),
    ]


_POINTS = (
    ("a.py", "the query repeats"),
    ("", "Nit: Could you add tests for this case?\n- The rollback is skipped."),
    ("", "The lock leaks.\n\nThe retry never stops."),
    ("b.py", "The lock leaks.\n  - `c.py`: the retry never stops"),
    ("", "`poll.py`: the deadline\nnever expires"),
)


def test_a_list_of_bullets_reads_back_point_by_point() -> None:
    body = "\n".join(["Findings:", *starmap(summary_bullet, _POINTS), "", "<!-- m -->"])

    assert listed_bullets(body) == _POINTS


@pytest.mark.parametrize(
    ("body", "listed"),
    [
        ("  - a\n  - b", (("", "a"), ("", "b"))),
        ("- a\n  - b\n- c", (("", "a\n- b"), ("", "c"))),
        ("- a\nprose\n  - b", (("", "a"), ("", "b"))),
    ],
    ids=["a list indented as a whole", "a nested line continues its bullet", "prose ends a list"],
)
def test_the_first_bullet_sets_the_lists_indent(body: str, listed: tuple[tuple[str, str], ...]) -> None:
    assert listed_bullets(body) == listed


def test_a_point_opening_with_a_space_keeps_its_backslash() -> None:
    assert listed_bullets(summary_bullet("", " \\`a` stays escaped")) == (("", "\\`a` stays escaped"),)
