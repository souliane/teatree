"""Which threads already carry a point, read the same way from GitLab discussions and GitHub review threads."""

import pytest

from teatree.core.backend_protocols import PrOpenState
from teatree.core.review.nit_prefix import said_words
from teatree.core.review.posted_threads import (
    PostedThread,
    closed_refusal,
    colleague_thread_saying,
    machine_written,
    point_carried,
    point_on_the_merge_request,
    posted_threads,
    review_marked,
    said_text,
    thread_carrying,
)
from teatree.core.review.summary_bullet import summary_bullet

_PR = "https://gitlab.com/acme/backend/-/merge_requests/7"


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ("Nit: Nit: rename the helper", "rename the helper"),
        ("Nit (question): is the  draft kept?\n<!-- t3-nit-point:ab -->", "(question) is the draft kept?"),
        ("*Nit:* rename", "rename"),
        ("**Blocking** (one home per concept): the query repeats", "(one home per concept) the query repeats"),
        ("Blocker: the query repeats", "the query repeats"),
        ("Nitpicking aside, the name", "nitpicking aside, the name"),
    ],
)
def test_the_said_text_drops_markers_and_one_leading_label(body: str, said: str) -> None:
    assert said_text(body) == said


def test_a_gitlab_discussion_and_a_github_thread_read_alike() -> None:
    gitlab = {
        "id": "d1",
        "notes": [{"id": 5, "body": "Nit: x", "position": {"new_path": "a.py", "new_line": 3}, "resolved": True}],
    }
    github = {"id": "t1", "isResolved": False, "notes": [{"body": "Nit: y", "path": "b.py", "line": 4, "url": "u"}]}

    first, second = posted_threads([gitlab, github], own_authors=frozenset(), pr_url=_PR)

    assert (first.file, first.line, first.is_open, first.permalink) == ("a.py", 3, False, f"{_PR}#note_5")
    assert (second.file, second.line, second.is_open, second.permalink) == ("b.py", 4, True, "u")


def _thread(*, author: str, resolved: bool, body: str = "Nit: x", line: int = 3) -> dict[str, object]:
    note = {"body": body, "author": {"username": author}, "path": "a.py", "line": line}
    return {"id": f"{author}-{resolved}", "resolved": resolved, "notes": [note]}


def _carrying(raw: dict[str, object], *, text: str, blocking: bool) -> bool:
    threads = posted_threads([raw], own_authors=frozenset({"factory-bot"}), pr_url=_PR)
    return thread_carrying(threads, file="a.py", text=text, blocking=blocking) is not None


def test_our_open_thread_carries_its_words_on_the_file() -> None:
    ours = _thread(author="factory-bot", resolved=False)

    assert _carrying(ours, text="**Nit**: X", blocking=False)
    assert _carrying(_thread(author="factory-bot", resolved=False, body="Blocker: y"), text="y", blocking=True)


def test_a_new_blocker_on_the_line_of_our_nit_is_posted() -> None:
    ours = _thread(author="factory-bot", resolved=False, body="Nit: rename the helper", line=4)

    assert not _carrying(ours, text="Blocker: the retry never stops", blocking=True)
    assert not _carrying(ours, text="Nit: another point", blocking=False)


def test_only_our_own_threads_suppress_a_post() -> None:
    colleague = _thread(author="carol", resolved=False, body="Blocker: the lock leaks")

    assert not _carrying(colleague, text="Blocker: the lock leaks", blocking=True)
    assert not _carrying(colleague, text="Blocker: the lock leaks", blocking=False)


def test_an_answered_thread_of_ours_suppresses_a_nit_but_never_a_blocker() -> None:
    answered = _thread(author="factory-bot", resolved=True, body="Nit: the lock leaks")

    assert _carrying(answered, text="Nit: the lock leaks", blocking=False)
    assert not _carrying(answered, text="Blocker: the lock leaks", blocking=True)


def test_our_open_nit_with_the_same_words_does_not_carry_a_blocker() -> None:
    nit = _thread(author="factory-bot", resolved=False, body="Nit: the lock leaks")

    assert not _carrying(nit, text="Blocker: the lock leaks", blocking=True)


@pytest.mark.parametrize("body", ["Blocker: the lock leaks", "**Blocking**: the lock leaks"])
def test_our_open_labelled_blocker_carries_a_repeat_blocker_but_not_a_nit(body: str) -> None:
    blocker = _thread(author="factory-bot", resolved=False, body=body)

    assert _carrying(blocker, text="Blocker: the lock leaks", blocking=True)
    assert not _carrying(blocker, text="Nit: the lock leaks", blocking=False)


def test_our_open_unlabelled_thread_carries_a_blocker_and_a_nit_in_its_words() -> None:
    plain = _thread(author="factory-bot", resolved=False, body="the lock leaks")

    assert _carrying(plain, text="the lock leaks", blocking=True)
    assert _carrying(plain, text="Nit: the lock leaks", blocking=False)


def test_our_answered_unlabelled_thread_still_carries_a_nit_in_its_words() -> None:
    answered = _thread(author="factory-bot", resolved=True, body="Rename the helper")

    assert _carrying(answered, text="Nit: Rename the helper", blocking=False)
    assert not _carrying(answered, text="Rename the helper", blocking=True)


@pytest.mark.parametrize("answered", [False, True])
def test_a_plain_general_note_of_ours_does_not_carry_a_fileless_blocker(*, answered: bool) -> None:
    point = {"file": "", "text": "The rollback is skipped.", "blocking": True, "answered": answered}

    assert not point_carried(_summary("The rollback is skipped."), **point)
    assert point_carried(_summary("Blocker: The rollback is skipped."), **point)


def test_a_fileless_finding_opening_with_a_code_span_reads_back_whole() -> None:
    finding = "`retry()`: the deadline never expires"
    threads = _summary(f"{summary_bullet('', finding)}\n\n{_MARKER}")

    assert point_carried(threads, file="", text=finding, blocking=True)
    assert point_carried(
        _summary(f"{summary_bullet('a.py', 'the query repeats')}\n\n{_MARKER}"),
        file="a.py",
        text="the query repeats",
        blocking=True,
    )


def test_a_fileless_finding_opening_with_a_files_name_carries_no_point_on_that_file() -> None:
    threads = _summary(f"{summary_bullet('', '`poll.py`: the deadline never expires')}\n\n{_MARKER}")

    assert not point_carried(threads, file="poll.py", text="the deadline never expires", blocking=True)


def test_ownership_ignores_the_case_of_the_login() -> None:
    assert _carrying(_thread(author="Factory-Bot", resolved=False), text="Nit: x", blocking=False)


@pytest.mark.parametrize(
    ("state", "refused"),
    [(PrOpenState.MERGED, True), (PrOpenState.CLOSED, True), (PrOpenState.OPEN, False), (PrOpenState.UNKNOWN, True)],
)
def test_only_an_open_mr_takes_a_post(state: PrOpenState, *, refused: bool) -> None:
    assert bool(closed_refusal(state, "acme/backend!7")) is refused


@pytest.mark.parametrize(
    ("state", "refused"),
    [(PrOpenState.MERGED, False), (PrOpenState.CLOSED, True), (PrOpenState.OPEN, False), (PrOpenState.UNKNOWN, True)],
)
def test_a_plain_note_also_goes_on_a_merged_mr_and_nowhere_else(state: PrOpenState, *, refused: bool) -> None:
    assert bool(closed_refusal(state, "acme/backend!7", plain_note=True)) is refused


def test_ownership_is_decided_by_the_author() -> None:
    body = "Nit: x\n<!-- t3-nit-point:ab -->"
    by_us, by_colleague = posted_threads(
        [
            {"id": "d1", "notes": [{"body": body, "author": {"username": "bot"}, "path": "a.py", "line": 3}]},
            {"id": "d2", "notes": [{"body": body, "author": {"username": "carol"}, "path": "a.py", "line": 3}]},
        ],
        own_authors=frozenset({"bot"}),
        pr_url=_PR,
    )

    assert (by_us.ours, by_colleague.ours) == (True, False)


_MARKER = "<!-- teatree-review-verdict: pk=7 sha=abc -->"


def _summary(body: str, *, author: str = "bot") -> tuple[PostedThread, ...]:
    raw = {"id": "s1", "notes": [{"body": body, "author": {"username": author}}]}
    return posted_threads([raw], own_authors=frozenset({"bot"}), pr_url=_PR)


@pytest.mark.parametrize(
    ("body", "carried"),
    [
        (f"- `a.py`: Blocker: the query repeats\n- Nit: a name\n\n{_MARKER}", True),
        (f"- `a.py:99`: Blocker: the query repeats\n\n{_MARKER}", True),
        (f"- `a.py`: the query repeats\n\n{_MARKER}", True),
        ("- `a.py`: the query repeats", False),
        ("- `a.py`: Nit: the query repeats", False),
        ("the query repeats, as discussed", False),
        ("Blocker: the query repeats", False),
        ("<!-- factory-merge-gates -->\n- Blocker: the query repeats", False),
    ],
    ids=[
        "a blocker bullet",
        "a blocker moved from its line",
        "an unlabelled review bullet",
        "an unlabelled bullet in an unrelated note",
        "a nit with the same words",
        "prose",
        "a labelled line that is no bullet",
        "a machine note",
    ],
)
def test_a_summary_note_carries_a_blocker_only_as_a_blocker_bullet_of_a_review_note(
    body: str, *, carried: bool
) -> None:
    assert point_carried(_summary(body), file="a.py", text="Blocker: the query repeats", blocking=True) is carried


@pytest.mark.parametrize(
    ("body", "machine"),
    [
        ("Automated review: no blockers.\n<!-- ai-review-head: 8e5441ec62c6 -->", True),
        ("Nit: x\n<!-- t3-nit-point:ab -->", True),
        ("<!-- factory-merge-gates -->\n- Blocker: the query repeats", True),
        ("Head: `abc123`\n<!-- t3-e2e-head abc123 -->", True),
        ("Please split this.\n<!-- remember to check the migration -->", False),
        ("<!-- TODO: ask carol --> The lock is never released.", False),
        (f"- `a.py`: Blocker: the query repeats\n\n{_MARKER}", False),
        ("The lock is never released.", False),
    ],
    ids=[
        "an agent's stamp",
        "our nit stamp",
        "a gate's stamp",
        "a stamp with a spaced value",
        "a person's own hidden remark",
        "a person's to-do remark",
        "our review note",
        "plain words",
    ],
)
def test_only_a_tools_or_an_agents_stamp_makes_a_note_machine_written(body: str, *, machine: bool) -> None:
    assert machine_written(body) is machine
    assert _summary(body, author="carol")[0].by_automation is machine


def test_a_colleagues_summary_note_carries_nothing() -> None:
    threads = _summary("- Blocker: the query repeats", author="carol")

    assert not point_carried(threads, file="a.py", text="Blocker: the query repeats", blocking=True)


@pytest.mark.parametrize("body", ["Blocker: the query repeats", "the query repeats"])
def test_a_resolved_blocker_thread_is_carried_only_for_the_same_review(body: str) -> None:
    threads = posted_threads(
        [_thread(author="bot", resolved=True, body=body)],
        own_authors=frozenset({"bot"}),
        pr_url=_PR,
    )
    point = {"file": "a.py", "text": "Blocker: the query repeats", "blocking": True}

    assert not point_carried(threads, **point)
    assert point_carried(threads, **point, answered=True)


def test_the_review_marker_is_read_from_our_own_note_only() -> None:
    assert review_marked(_summary(f"- Blocker: [redacted]\n\n{_MARKER}"), _MARKER)
    assert not review_marked(_summary(f"- Blocker: x\n\n{_MARKER}", author="carol"), _MARKER)
    assert not review_marked(_summary("- Blocker: x"), _MARKER)


def _said_by_a_colleague(raw: dict[str, object], *, file: str, text: str) -> bool:
    threads = posted_threads([raw], own_authors=frozenset({"factory-bot"}), pr_url=_PR)
    return colleague_thread_saying(threads, file=file, text=text) is not None


def _general_note(author: str, body: str) -> dict[str, object]:
    return {"id": f"{author}-note", "notes": [{"body": body, "author": {"username": author}}]}


@pytest.mark.parametrize(
    ("raw", "file", "raised"),
    [
        (_thread(author="carol", resolved=False, body="Blocker: the lock leaks"), "a.py", True),
        (_thread(author="carol", resolved=True, body="the lock leaks"), "a.py", False),
        (_general_note("carol", "The lock leaks"), "b.py", True),
        (_thread(author="carol", resolved=False, body="the lock leaks"), "b.py", False),
        (_thread(author="carol", resolved=False, body="Why keep this?"), "a.py", False),
        (_thread(author="sast_bot", resolved=False, body="the lock leaks"), "a.py", False),
        (_thread(author="factory-bot", resolved=False, body="the lock leaks"), "a.py", False),
    ],
    ids=[
        "a colleague's open thread in the same words",
        "a colleague's answered thread is a point the author dealt with",
        "a colleague's general note in the same words",
        "the same words on another file",
        "another point on the same line is not the same point",
        "an automation account's thread",
        "our own thread is ours, not a colleague's",
    ],
)
def test_a_point_a_colleague_already_raised(raw: dict[str, object], file: str, *, raised: bool) -> None:
    assert _said_by_a_colleague(raw, file=file, text="Blocker: the lock leaks") is raised


def test_a_point_on_the_merge_request_is_ours_or_a_colleagues() -> None:
    threads = posted_threads(
        [
            _thread(author="factory-bot", resolved=False, body="Nit: x"),
            _thread(author="carol", resolved=False, body="the lock leaks", line=7),
        ],
        own_authors=frozenset({"factory-bot"}),
        pr_url=_PR,
    )

    assert point_on_the_merge_request(threads, file="a.py", text="Nit: x", blocking=False)
    assert point_on_the_merge_request(threads, file="a.py", text="Blocker: the lock leaks", blocking=True)
    assert not point_on_the_merge_request(threads, file="a.py", text="Blocker: the retry never stops", blocking=True)


def test_our_nit_carries_only_a_nit_with_the_same_scope_qualifier() -> None:
    windows = _thread(author="factory-bot", resolved=False, body="Nit: (Windows only) The retry uses the wrong path")

    assert _carrying(windows, text="Nit (Windows only): The retry uses the wrong path", blocking=False)
    assert not _carrying(windows, text="Nit: (Linux only) The retry uses the wrong path", blocking=False)


@pytest.mark.parametrize(
    "bullet",
    [
        "- **Blocker**-The rollback is skipped.",
        "- **Blocker**.The rollback is skipped.",
        "- Blocker-The rollback is skipped.",
        "- **Blocker:**The rollback is skipped.",
    ],
)
def test_a_compact_bold_legacy_blocker_bullet_still_carries_its_finding(bullet: str) -> None:
    point = {"file": "", "text": "The rollback is skipped.", "blocking": True}

    assert point_carried(_summary(bullet), **point)


def test_a_fileless_summary_bullet_opening_with_a_code_span_carries_no_finding_on_a_file() -> None:
    threads = _summary(f"- `retry()`: the deadline never expires\n\n{_MARKER}")

    assert not point_carried(threads, file="poll.py", text="the deadline never expires", blocking=True)


def test_a_nested_line_under_a_summary_bullet_carries_no_finding_of_its_own() -> None:
    threads = _summary(f"- Nit: Group these checks\n  - The rollback is skipped.\n\n{_MARKER}")

    assert not point_carried(threads, file="", text="The rollback is skipped.", blocking=True)
    assert point_carried(threads, file="", text="Nit: Group these checks\n  - The rollback is skipped.", blocking=False)


@pytest.mark.parametrize("stacked", ["", "HIGH: "])
def test_a_fileless_blocker_scoped_to_one_file_does_not_carry_the_same_words_scoped_to_another(stacked: str) -> None:
    read, write = (f"{stacked}Blocker ({file}): The timeout is ignored." for file in ("read.py", "write.py"))
    threads = _summary(f"- {said_words(read)}\n\n{_MARKER}")

    assert point_carried(threads, file="", text=read, blocking=True)
    assert not point_carried(threads, file="", text=write, blocking=True)


def test_a_legacy_labelled_post_carries_the_finding_it_was_written_for() -> None:
    legacy = _thread(author="factory-bot", resolved=False, body="Blocker: High (perf): the query repeats")

    assert _carrying(legacy, text="High (perf): the query repeats", blocking=True)


@pytest.mark.parametrize("label", ["Note", "Low", "Info", "Minor", "Trivial", "Suggestion", "Informational", "**Low**"])
def test_our_open_low_labelled_thread_does_not_carry_a_blocker_in_its_words(label: str) -> None:
    low = _thread(author="factory-bot", resolved=False, body=f"{label}: The rollback is skipped.")

    assert not _carrying(low, text="The rollback is skipped.", blocking=True)
    assert _carrying(low, text="Nit: The rollback is skipped.", blocking=False)


def test_a_finding_with_a_line_that_looks_like_a_bullet_reads_back_as_one_point() -> None:
    finding = "Nit: Could you add tests for this case?\n- The rollback is skipped."
    threads = _summary(f"{summary_bullet('', finding)}\n\n{_MARKER}")

    assert not point_carried(threads, file="", text="The rollback is skipped.", blocking=True)
    assert point_carried(threads, file="", text=finding, blocking=False)


@pytest.mark.parametrize(
    "finding", ["The lock leaks.\n\nThe retry never stops.", "The lock leaks.\n- `b.py`: the retry never stops"]
)
def test_a_multi_line_fileless_blocker_reads_back_whole(finding: str) -> None:
    threads = _summary(f"{summary_bullet('', finding)}\n\n{_MARKER}")

    assert point_carried(threads, file="", text=finding, blocking=True)
    assert not point_carried(threads, file="b.py", text="the retry never stops", blocking=True)


def test_a_file_named_like_a_line_carries_no_point_on_the_shorter_file() -> None:
    threads = _summary(f"{summary_bullet('worker.py:12', 'The rollback is skipped.')}\n\n{_MARKER}")

    assert not point_carried(threads, file="worker.py", text="The rollback is skipped.", blocking=True)
    assert point_carried(threads, file="worker.py:12", text="The rollback is skipped.", blocking=True)


@pytest.mark.parametrize(
    "body",
    [
        "  - Blocker: The rollback is skipped.",
        f"Findings:\n  - The rollback is skipped.\n  - Nit: rename it\n\n{_MARKER}",
    ],
)
def test_a_list_indented_as_a_whole_is_read_as_top_level_bullets(body: str) -> None:
    assert point_carried(_summary(body), file="", text="The rollback is skipped.", blocking=True)
