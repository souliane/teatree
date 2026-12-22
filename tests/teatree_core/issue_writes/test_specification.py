import re

from teatree.core.issue_writes.specification import DescriptionSection, rewrite_specification, section_marker

_DATED_HEADING = re.compile(r"(?m)^## .*\(\d{4}-\d{2}-\d{2}\)")


def _receipt(letter: str) -> str:
    return section_marker(letter * 16)


def test_a_description_edit_updates_the_existing_section_in_place() -> None:
    current = "## Requirements\n\nKeep exports.\n\n## Evidence\n\nReport 42."
    section = DescriptionSection(heading="Requirements", body="Keep imports.")
    receipt = _receipt("a")
    updated = rewrite_specification(current, section.body, section=section, receipt=receipt)

    assert updated.count("## Requirements") == 1
    requirements, evidence = updated.split("## Evidence")
    assert "Keep exports." in requirements
    assert "Keep imports." in requirements
    assert "Report 42." in evidence
    assert updated.count(receipt) == 1


def test_repeated_edits_share_one_undated_section_in_the_order_they_came() -> None:
    section = DescriptionSection(heading="Request added", body="")
    first = rewrite_specification("Existing.", "Also export CSV.", section=section, receipt=_receipt("a"))
    second = rewrite_specification(first, "Also export JSON.", section=section, receipt=_receipt("b"))

    assert second.startswith("Existing.\n\n## Request added\n\n")
    assert second.count("## Request added") == 1
    assert second.index("Also export CSV.") < second.index("Also export JSON.")
    assert not _DATED_HEADING.search(second)


def test_a_contiguous_block_is_written_after_its_receipt_without_a_wrapper_heading() -> None:
    section = DescriptionSection(heading="Dream gaps folded in", body="", contiguous=True)
    text = "## Folded in: dream-gap g1 — Fix g1 (2026-12-10)\n\nRun the lane."
    receipt = _receipt("c")
    updated = rewrite_specification("## Goal\nExport.", text, section=section, receipt=receipt)

    assert updated == f"## Goal\nExport.\n\n{receipt}\n\n{text}"
