"""``redact_for_local_display`` masks leak-gate matches for LOCAL display.

The one redactor a local viewer (the dashboard transcript panel) routes through:
it reuses the publication scan's vocabulary + matcher and blanks each matched
span with ``LEAK_MASK`` — no second redactor. It never raises on an unresolvable
vocabulary; it degrades to fewer masks.
"""

import pytest

from teatree.core.gates import privacy_gate
from teatree.core.gates.privacy_gate import LEAK_MASK, redact_for_local_display
from tests._planted_leaks import PLANTED_LEAKS, REDACT_TERM, PlantedLeak


@pytest.fixture
def set_rules(monkeypatch: pytest.MonkeyPatch):
    def _set(*, redact: list[str] | None = None, block: list[str] | None = None) -> None:
        monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": (redact or [], block or []))

    return _set


def test_masks_a_redact_term(set_rules) -> None:
    set_rules(redact=["SECRETCORP"])
    out = redact_for_local_display("the SECRETCORP account leaked")
    assert "SECRETCORP" not in out
    assert LEAK_MASK in out


def test_masks_a_block_pattern(set_rules) -> None:
    set_rules(block=[r"sk-[a-z0-9]{6}"])
    out = redact_for_local_display("token sk-abc123 here")
    assert "sk-abc123" not in out
    assert LEAK_MASK in out


def test_clean_text_is_unchanged(set_rules) -> None:
    set_rules(redact=["SECRETCORP"])
    assert redact_for_local_display("nothing to hide") == "nothing to hide"


def test_overlapping_spans_do_not_corrupt(set_rules) -> None:
    # two redact terms whose matches overlap must merge, not double-replace.
    set_rules(redact=["alpha", "alphabet"])
    out = redact_for_local_display("the alphabet soup")
    assert "alpha" not in out
    assert LEAK_MASK in out
    assert "soup" in out


def test_overlapping_matches_merge_into_one_mask(set_rules) -> None:
    # Two block patterns whose matches overlap must MERGE into a single span
    # (the right-to-left merge in `_mask_spans`), never emit two masks or corrupt
    # the surrounding text.
    set_rules(block=[r"abcd", r"cdef"])
    out = redact_for_local_display("x abcdef y")
    assert "abcd" not in out
    assert "cdef" not in out
    assert out.count(LEAK_MASK) == 1
    assert out == f"x {LEAK_MASK} y"


def test_unresolvable_vocab_does_not_raise(set_rules) -> None:
    set_rules(redact=None, block=None)
    # built-in quote anchors still apply; no overlay terms → clean text passes.
    assert redact_for_local_display("plain text") == "plain text"


@pytest.mark.parametrize("leak", PLANTED_LEAKS, ids=lambda leak: leak.label)
def test_no_planted_secret_or_personal_datum_survives(set_rules, leak: PlantedLeak) -> None:
    set_rules(redact=[REDACT_TERM])
    out = redact_for_local_display(leak.line)
    assert leak.secret not in out
    assert out != leak.line


@pytest.mark.parametrize(
    "kept",
    [
        "reach git@gitlab.com:org/repo.git over ssh",
        "run as factory-log-reader@example-project.iam.gserviceaccount.com",
        "mail someone@example.com about it",
        "an IBAN with a bad checksum GB82 WEST 1234 5698 7654 33 stays",
        "2026-11-27 06:04:58,757 INFO teatree.core epoch 1795755012 admit false",
    ],
)
def test_text_that_is_not_a_secret_or_personal_datum_is_unchanged(set_rules, kept: str) -> None:
    set_rules()
    assert redact_for_local_display(kept) == kept
