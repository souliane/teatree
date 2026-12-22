"""The one reading of whether the factory's published code review notes pass a head for its own merge."""

import pytest

from teatree.core.review.self_review_note import MARKER_PREFIX, SelfReviewNote, is_hold_note

HEAD = "c0ffee1234567890c0ffee1234567890c0ffee12"
WRITERS = ("factory-bot", "The-Owner")


def note(marker: str, *, note_id: object = 7, author: str = "factory-bot", said: str = "") -> dict[str, object]:
    return {"id": note_id, "user": {"login": author}, "body": f"{marker}\n{said}"}


def at_head(verdict: str, **fields: object) -> dict[str, object]:
    return note(f"{MARKER_PREFIX} sha={HEAD} verdict={verdict} -->", **fields)


@pytest.mark.parametrize(
    "notes",
    [
        [at_head("merge_safe")],
        [at_head("merge_safe", author="the-owner")],
        [note(f"{MARKER_PREFIX} sha={HEAD} -->", said=f"**Self-review: merge_safe** at `{HEAD[:12]}`")],
        [at_head("superseded"), at_head("merge_safe", note_id=8)],
    ],
    ids=["ours", "the owner's", "from before the marker named the verdict", "beside a replaced one"],
)
def test_a_published_passing_note_of_the_head_passes_it(notes: list[dict[str, object]]) -> None:
    assert SelfReviewNote.merge_refusal(notes, HEAD.upper(), writers=WRITERS) == ""


@pytest.mark.parametrize(
    ("notes", "refusal"),
    [
        ([], "no published code review note names the head c0ffee123456"),
        ([note(f"{MARKER_PREFIX} sha={HEAD} -->", said="no verdict in words either")], "no published"),
        ([note(f"{MARKER_PREFIX} sha={'ab' * 20} verdict=merge_safe -->")], "no published"),
        ([note(f"> {MARKER_PREFIX} sha={HEAD} verdict=merge_safe -->")], "no published"),
        ([at_head("merge_safe", note_id=None)], "no published"),
        ([at_head("merge_safe", author="a-colleague")], "no published"),
        ([at_head("merge_safe", author="")], "no published"),
        ([at_head("hold")], "says hold, not merge_safe"),
        ([at_head("superseded")], "says superseded, not merge_safe"),
        ([at_head("merge_safe"), at_head("hold", note_id=8)], "says merge_safe, hold, not merge_safe"),
    ],
)
def test_anything_short_of_a_published_passing_note_of_the_head_refuses(
    notes: list[dict[str, object]], refusal: str
) -> None:
    assert refusal in SelfReviewNote.merge_refusal(notes, HEAD, writers=WRITERS)


@pytest.mark.parametrize(
    ("marker", "holds"),
    [
        (f"{MARKER_PREFIX} sha={HEAD} verdict=hold findings=000000000000 -->", True),
        (f"{MARKER_PREFIX} sha={HEAD} verdict=merge_safe -->", False),
        (f"{MARKER_PREFIX} sha={HEAD} -->", False),
    ],
)
def test_a_hold_note_is_read_from_the_marker_the_merge_gate_reads(marker: str, *, holds: bool) -> None:
    assert is_hold_note(f"{marker}\n**Code review**") is holds
