"""Review comments carry a literal nit label or plain text."""

import pytest

from teatree.core.models.finding_standard import FindingDict, FindingKind
from teatree.core.review.nit_prefix import is_nit_comment, nit_comment, normalised_label
from teatree.core.review.verdict_findings import said

_NIT_SHAPES = (
    "x",
    "Nit: x",
    "Nit: Nit: x",
    "nit: x",
    "NIT: x",
    "Nit - x",
    "Nit. x",
    "NIT — x",
    "**Nit**: x",
    "**Nit:** x",
    "*Nit:* x",
    "Nit (HIGH): x",
    "Nit [MED]: x",
    "Nit: (low) x",
)


@pytest.mark.parametrize("summary", _NIT_SHAPES)
def test_a_nit_gets_exactly_one_label(summary: str) -> None:
    assert nit_comment(summary) == "Nit: x"


@pytest.mark.parametrize("summary", ["x", "Blocker: x", "Blocker: Blocker: x", "**Blocking**: x", "blocker - x"])
def test_a_blocker_is_plain_text(summary: str) -> None:
    assert normalised_label(summary) == "x"


@pytest.mark.parametrize(
    ("body", "posted"),
    [
        ("**Nit**: rename the helper", "Nit: rename the helper"),
        ("Blocker: Blocker: the lock leaks", "the lock leaks"),
        ("The lock is never released.", "The lock is never released."),
        ("Nitpicking aside, the name reads well.", "Nitpicking aside, the name reads well."),
        ("Blocking the call here keeps the order.", "Blocking the call here keeps the order."),
    ],
)
def test_a_hand_post_keeps_its_text_and_writes_its_label_once(body: str, posted: str) -> None:
    assert normalised_label(body) == posted


def test_only_a_nit_label_reads_as_a_nit() -> None:
    assert [is_nit_comment(body) for body in ("*Nit:* x", "Nit:x", "Blocker: x", "x")] == [True, True, False, False]


@pytest.mark.parametrize(
    ("summary", "posted"),
    [
        ("Nit (question): is x kept?", "Nit: (question) is x kept?"),
        ("Nit: (question) is x kept?", "Nit: (question) is x kept?"),
        ("**Nit** (question): Nit: is x kept?", "Nit: (question) is x kept?"),
        ("is x kept?", "Nit: is x kept?"),
    ],
)
def test_a_question_nit_keeps_its_qualifier(summary: str, posted: str) -> None:
    assert nit_comment(summary) == posted


def test_a_blocker_label_goes_and_its_scope_qualifier_stays() -> None:
    assert normalised_label("**Blocking** (one home per concept): x") == "(one home per concept) x"


def test_two_fileless_blockers_scoped_to_different_files_stay_distinct() -> None:
    read, write = ("Blocker (read.py): The timeout is ignored.", "Blocker (write.py): The timeout is ignored.")
    rows = [FindingDict(severity="major", summary=s, file="", line=0, kind=FindingKind.BLOCKING) for s in (read, write)]

    assert [said(row) for row in rows] == ["(read.py) The timeout is ignored.", "(write.py) The timeout is ignored."]


@pytest.mark.parametrize("summary", ["Note:config.py is loaded twice", "High:low ratio is wrong", "P1:retry fails"])
def test_a_severity_word_glued_to_the_next_word_is_not_a_label(summary: str) -> None:
    row = FindingDict(severity="major", summary=summary, file="", line=0, kind=FindingKind.BLOCKING)
    assert (normalised_label(summary), nit_comment(summary), said(row)) == (summary, f"Nit: {summary}", summary)


_HYPHENATED_OPENINGS = (
    "High-level retry ignores timeouts",
    "Low-level socket leaks",
    "Critical-path lock is held twice",
    "Minor-version bump drops the pin",
    "Note.txt is read twice",
    "Note.JSON is overwritten before validation",
    "**High**-level retry ignores timeouts",
    "_Low_.level socket leaks",
    "Nit.json is read twice",
    "Nit.py is overwritten",
    "Nit-picky wording",
    "Blocking-call stalls the loop",
    "Blocker.json is stale",
)


@pytest.mark.parametrize("summary", _HYPHENATED_OPENINGS)
def test_a_hyphenated_opening_word_is_not_a_label(summary: str) -> None:
    row = FindingDict(severity="major", summary=summary, file="", line=0, kind=FindingKind.BLOCKING)
    assert (normalised_label(summary), nit_comment(summary), said(row)) == (summary, f"Nit: {summary}", summary)


@pytest.mark.parametrize(
    ("body", "posted"),
    [
        ("**Blocker**-The rollback is skipped.", "The rollback is skipped."),
        ("Blocker-The rollback is skipped.", "The rollback is skipped."),
        ("**Nit**—rename it", "Nit: rename it"),
        ("**Blocker:**No rollback", "No rollback"),
        ("**Nit:**rename it", "Nit: rename it"),
        ("**HIGH**:the lock leaks", "the lock leaks"),
        ("**Note**:config.py is loaded twice", "config.py is loaded twice"),
        ("Blocker:the lock leaks", "the lock leaks"),
        ("Blocking:x", "x"),
        ("Nit:rename it", "Nit: rename it"),
    ],
)
def test_a_compact_bold_label_is_read_as_a_label(body: str, posted: str) -> None:
    assert normalised_label(body) == posted


@pytest.mark.parametrize(
    ("body", "posted"),
    [
        ("HIGH: **kwargs is dropped", "**kwargs is dropped"),
        ("**High:** **kwargs is dropped", "**kwargs is dropped"),
        ("**Nit:** **kwargs is dropped", "Nit: **kwargs is dropped"),
        ("**High:** the query repeats", "the query repeats"),
        ("HIGH: * The loop never ends", "* The loop never ends"),
        ("Note: _private is read", "_private is read"),
    ],
)
def test_emphasis_opening_the_finding_is_kept_after_a_label(body: str, posted: str) -> None:
    assert normalised_label(body) == posted


@pytest.mark.parametrize(
    ("summary", "posted"),
    [
        ("HIGH: Blocker (read.py): The timeout is ignored.", "(read.py) The timeout is ignored."),
        ("HIGH: Blocker (write.py): The timeout is ignored.", "(write.py) The timeout is ignored."),
        ("Blocker: High (perf): x", "(perf) x"),
        ("Blocker (read.py): Blocker (read.py): x", "(read.py) x"),
    ],
)
def test_stacked_labels_keep_every_scope_qualifier(summary: str, posted: str) -> None:
    row = FindingDict(severity="major", summary=summary, file="", line=0, kind=FindingKind.BLOCKING)
    assert said(row) == posted
