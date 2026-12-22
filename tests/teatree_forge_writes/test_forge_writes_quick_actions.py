import pytest

from teatree.forge_writes.quick_actions import neutralize_quick_actions

FENCE = "```"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/confidential", "\\/confidential"),
        ("/close", "\\/close"),
        ("first\n/label ~x\nlast", "first\n\\/label ~x\nlast"),
        ("  /assign @someone", "  \\/assign @someone"),
        ("   /assign @someone", "   \\/assign @someone"),
        ("/close\r\nnext", "\\/close\r\nnext"),
        ("see /close for details", "see /close for details"),
        ("https://gitlab.com/group/project", "https://gitlab.com/group/project"),
        ("", ""),
        ("plain text", "plain text"),
        ("    /close", "    /close"),
        ("\t/close", "\t/close"),
    ],
)
def test_neutralize_quick_actions_escapes_only_a_line_start_slash(text: str, expected: str) -> None:
    assert neutralize_quick_actions(text) == expected


def test_a_slash_command_inside_a_closed_fence_is_left_raw() -> None:
    text = f"before\n{FENCE}\n/close\n{FENCE}\n/close"

    assert neutralize_quick_actions(text) == f"before\n{FENCE}\n/close\n{FENCE}\n\\/close"


def test_a_suggestion_block_is_a_fence() -> None:
    text = f"{FENCE}suggestion:-0+0\n/close\n{FENCE}"

    assert neutralize_quick_actions(text) == text


def test_a_tilde_fence_is_a_fence() -> None:
    text = "~~~\n/close\n~~~"

    assert neutralize_quick_actions(text) == text


def test_an_unclosed_fence_is_not_a_fence_so_its_lines_are_escaped() -> None:
    text = f"{FENCE}\n/close\nstill inside"

    assert neutralize_quick_actions(text) == f"{FENCE}\n\\/close\nstill inside"


def test_a_longer_closing_fence_closes_and_a_shorter_one_does_not() -> None:
    closed = f"````\n/close\n{FENCE}\n/close\n````\n/close"

    assert neutralize_quick_actions(closed) == f"````\n/close\n{FENCE}\n/close\n````\n\\/close"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{FENCE} a`b\n/close\n{FENCE}", f"{FENCE} a`b\n\\/close\n{FENCE}"),
        ("x\n\r/close", "x\n\r\\/close"),
        ("x\n\r\r/close", "x\n\r\r\\/close"),
        (f"- item\n  {FENCE}\n/close\n  {FENCE}", f"- item\n  {FENCE}\n\\/close\n  {FENCE}"),
    ],
    ids=["backtick-in-info", "cr-before-slash", "two-crs", "fence-in-list-item"],
)
def test_a_command_gitlab_would_still_run_is_escaped(text: str, expected: str) -> None:
    assert neutralize_quick_actions(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x\n \r/close", "x\n \r\\/close"),
        (f"  {FENCE}\n/close\n  {FENCE}", f"  {FENCE}\n\\/close\n  {FENCE}"),
    ],
    ids=["cr-between-spaces", "column-zero-line-in-an-indented-fence"],
)
def test_a_form_gitlab_ignores_is_escaped_all_the_same_to_stay_conservative(text: str, expected: str) -> None:
    assert neutralize_quick_actions(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "~~~ a`b\n/close\n~~~",
        "````\n/close\n````",
        f"{FENCE}\r\n/close\r\n{FENCE}",
        "x\r/close",
        f"- run\n  {FENCE}\n  /usr/bin/tool\n  {FENCE}",
    ],
    ids=["tilde-info-may-hold-a-backtick", "four-backticks", "crlf-fence", "lone-cr-joins-the-line", "indented-code"],
)
def test_a_form_gitlab_leaves_inert_is_left_raw(text: str) -> None:
    assert neutralize_quick_actions(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "/close",
        f"a\n{FENCE}\n/x\n{FENCE}\n/y",
        f"{FENCE}\n/close",
        "  /a\n/b\r\n/c",
        "no command",
        f"{FENCE} a`b\n/close\n{FENCE}",
        "x\n\r/close",
        f"- item\n  {FENCE}\n/close\n  {FENCE}",
    ],
)
def test_neutralize_quick_actions_is_idempotent(text: str) -> None:
    once = neutralize_quick_actions(text)

    assert neutralize_quick_actions(once) == once
