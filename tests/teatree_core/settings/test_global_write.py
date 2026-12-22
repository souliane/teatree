"""The note a global write prints for the overlay rows it folded."""

from teatree.core.settings.global_write import FoldedRow, folded_note


def test_the_note_names_each_folded_scope_and_value() -> None:
    folded = (FoldedRow("alpha", 40), FoldedRow("beta", "x"))
    assert folded_note("provision_max_concurrency", folded) == "  folded overlay rows: alpha=40, beta='x'"


def test_the_note_is_empty_when_nothing_was_folded() -> None:
    assert folded_note("provision_max_concurrency", ()) == ""


def test_the_note_never_prints_a_secret_value() -> None:
    note = folded_note("slack_token_ref", (FoldedRow("alpha", "hushword"),))
    assert note == "  folded overlay rows: alpha='***'"
