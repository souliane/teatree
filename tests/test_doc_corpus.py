from pathlib import Path

import pytest

from tests._doc_corpus import charter_text
from tests.conformance import test_always_on_rules as rules_reader
from tests.conformance import test_slack_thread_control_docs as thread_reader


def _moved_detail(root: Path, body: str) -> Path:
    (root / "docs/blueprint").mkdir(parents=True)
    detail = root / "docs/blueprint/mechanism.md"
    detail.write_text(f'# Mechanism\n\n### <a id="detail-ab12"></a>Custody\n\n{body}\n')
    (root / "docs/BLUEPRINT.md").write_text(
        "# Charter\n\n## Original placement\n\n"
        "<!-- detail:detail-ab12 --> See [Custody](blueprint/mechanism.md#detail-ab12).\n"
        "\n## Next charter section\n"
    )
    return detail


def test_a_charter_reader_sees_current_detail_at_its_original_section(tmp_path: Path) -> None:
    (tmp_path / "docs/blueprint").mkdir(parents=True)
    detail = tmp_path / "docs/blueprint/mechanism.md"
    detail.write_text('# Mechanism\n\n### <a id="detail-ab12"></a>Custody\n\nCurrent custody rule.\n')
    (tmp_path / "docs/BLUEPRINT.md").write_text(
        "# Charter\n\n## Mechanism\n\n"
        "<!-- detail:detail-ab12 --> See [Custody](blueprint/mechanism.md#detail-ab12).\n"
        "\n## Next topic\n"
    )
    text = charter_text(tmp_path)
    assert "## Mechanism\n\nCurrent custody rule.\n\n## Next topic" in text
    detail.write_text(detail.read_text().replace("Current custody rule.", "Updated custody rule."))
    assert "Updated custody rule." in charter_text(tmp_path)


def test_a_missing_detail_is_a_failed_read(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/BLUEPRINT.md").write_text(
        "<!-- detail:detail-ab12 --> See [Custody](blueprint/missing.md#detail-ab12).\n"
    )
    with pytest.raises(FileNotFoundError):
        charter_text(tmp_path)


@pytest.mark.parametrize("separator", [" ", "\n", "\n\n"], ids=["same-line", "wrapped-line", "new-paragraph"])
def test_rule_count_ratchet_checks_all_moved_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str
) -> None:
    detail = _moved_detail(
        tmp_path,
        f"Current statement: nine always-on rules.{separator}A contradictory statement: seven always-on rules.",
    )
    monkeypatch.setattr(rules_reader, "_REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError):
        rules_reader.test_documented_rule_count_matches_entries("docs/BLUEPRINT.md")

    detail.write_text(detail.read_text().replace("seven always-on rules", "nine always-on rules"))
    rules_reader.test_documented_rule_count_matches_entries("docs/BLUEPRINT.md")


@pytest.mark.parametrize("separator", [" ", "\n", "\n\n"], ids=["same-line", "wrapped-line", "new-paragraph"])
def test_host_data_ratchet_checks_all_moved_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str
) -> None:
    detail = _moved_detail(
        tmp_path, f"ThreadBinding names the contract.{separator}ThreadBinding uses /var/lib/example-control."
    )
    (tmp_path / "README.md").write_text("# Reader fixture\n")
    monkeypatch.setattr(thread_reader, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError):
        thread_reader.test_the_paragraphs_stating_the_contract_carry_no_host_data()

    detail.write_text(detail.read_text().replace("/var/lib/example-control", "the control socket"))
    thread_reader.test_the_paragraphs_stating_the_contract_carry_no_host_data()


@pytest.mark.parametrize(
    "next_heading",
    ['### <a id="detail-other"></a>Next detail\n', "## Another topic\n", "Another topic\n-------------\n"],
    ids=["next-detail", "atx-heading", "setext-heading"],
)
def test_a_detail_keeps_paragraphs_and_fenced_headings_inside_its_original_boundary(
    tmp_path: Path, next_heading: str
) -> None:
    body = (
        "First line.\nWrapped line.\n\nSecond paragraph.\n\n````md\n### Example heading\n```\n````\n\nLast paragraph."
    )
    detail = _moved_detail(tmp_path, body)
    detail.write_text(detail.read_text() + f"\n{next_heading}\nOutside the selected detail.\n")

    text = charter_text(tmp_path)

    assert f"## Original placement\n\n{body}\n\n## Next charter section" in text
    assert "Outside the selected detail." not in text
