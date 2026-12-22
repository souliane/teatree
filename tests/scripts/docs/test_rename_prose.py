# test-path: cross-cutting
"""The prose rename rewrites words in sentences and leaves code, links, anchors, URLs and frontmatter alone."""

from pathlib import Path

import pytest

from scripts.docs import rename_prose


def _rewritten(text: str) -> str:
    return rename_prose.rewrite(text)[0]


def test_prose_reads_the_factory_and_the_first_mention_names_the_factory_factory() -> None:
    text = "teatree runs the loops.\nWe changed teatree's gates and TeaTree itself.\n"

    assert _rewritten(text) == "The factory runs the loops.\nWe changed the factory's gates and the factory itself.\n"


@pytest.mark.parametrize(
    "text",
    [
        "Run `teatree check` first.\n",
        "See [the docs](docs/teatree.md#teatree) for it.\n",
        "## Heading {#teatree-anchor}\n",
        "Clone https://gitlab.com/example/teatree.git today.\n",
        "<!-- teatree --> kept\n",
        "The package teatree.core and teatree_core and teatree/core and @teatree stay.\n",
        "---\nname: teatree\ndescription: teatree things\n---\nBody without the word.\n",
        "```bash\nteatree run\n```\n",
        "~~~\nteatree\n~~~\n",
        "## 1. What TeaTree Is\n",
        "<!-- BEGIN GENERATED: settings-reference -->\n| `x` | which agent CLI teatree drives |\n<!-- END GENERATED: settings-reference -->\n",
    ],
)
def test_masked_spans_are_never_rewritten(text: str) -> None:
    assert _rewritten(text) == text


def test_link_text_is_prose_and_its_target_is_not() -> None:
    assert _rewritten("See [teatree](docs/teatree.md#teatree).\n") == "See [the factory](docs/teatree.md#teatree).\n"


def test_a_sentence_start_is_capitalised_and_a_list_marker_counts_as_a_start() -> None:
    assert (
        _rewritten("- teatree does it.\nIt works. teatree again.\n")
        == "- The factory does it.\nIt works. The factory again.\n"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("It is the teatree overlay.\n", "It is the factory overlay.\n"),
        ("A teatree gate refused it.\n", "A factory gate refused it.\n"),
        ("How core teatree is kept.\n", "How the factory core is kept.\n"),
        ("Core teatree is edited here.\n", "The factory core is edited here.\n"),
        ("Upstream teatree has a mailing list.\n", "Upstream teatree has a mailing list.\n"),
        (
            "upstream teatree changed, then teatree followed.\n",
            "upstream teatree changed, then the factory followed.\n",
        ),
        ("Two teatree instances and no teatree hook.\n", "Two factory instances and no factory hook.\n"),
        ("14. **teatree resolves its state.**\n", "14. **The factory resolves its state.**\n"),
        ("**Coordinator.** teatree's role.\n", "**Coordinator.** The factory's role.\n"),
    ],
)
def test_a_word_before_the_name_keeps_the_sentence_readable(text: str, expected: str) -> None:
    assert _rewritten(text) == expected


def test_a_bare_t3_is_reported_and_not_rewritten() -> None:
    text = "Run t3 doctor and see `t3 doctor`.\n"

    rewritten, unresolved = rename_prose.rewrite(text)

    assert rewritten == text
    assert [(hit.line, "t3 doctor" in hit.text) for hit in unresolved] == [(1, True)]


def test_a_second_pass_changes_nothing() -> None:
    once = _rewritten("teatree and teatree's gates.\n")

    assert _rewritten(once) == once


def test_the_report_names_the_file_and_the_rewrite_leaves_it_alone_without_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = tmp_path / "page.md"
    page.write_text("teatree is here and t3 too.\n", encoding="utf-8")

    assert rename_prose.main([str(page)]) == 0
    reported = capsys.readouterr().out

    assert page.read_text(encoding="utf-8") == "teatree is here and t3 too.\n"
    assert "WOULD CHANGE" in reported
    assert "UNRESOLVED" in reported

    assert rename_prose.main(["--write", str(page)]) == 0

    assert page.read_text(encoding="utf-8") == "The factory is here and t3 too.\n"
