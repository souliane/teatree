from pathlib import Path

import pytest

from teatree.quality.docs_refs import ReferenceIndex, check_github_anchors, check_links, check_references, headings


@pytest.fixture
def reference_tree(tmp_path: Path) -> Path:
    source = tmp_path / "src/teatree/model.py"
    source.parent.mkdir(parents=True)
    source.write_text("class Model:\n    value = 1\n    def act(self):\n        return self.value\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "other.md").write_text("# Other page\n\n## A heading\n")
    return tmp_path


@pytest.mark.parametrize(
    ("citation", "valid"),
    [
        ("`src/teatree/model.py::Model.act`", True),
        ("`src/teatree/model.py::Model.value`", True),
        ("`src/teatree/model.py::Missing`", False),
        ("`src/teatree/missing.py`", False),
        ("`src/teatree/model.py:12`", False),
    ],
)
def test_source_references_resolve_without_importing(reference_tree: Path, citation: str, *, valid: bool) -> None:
    index = ReferenceIndex(reference_tree)
    assert (not check_references("docs/page.md", citation, index)) is valid


@pytest.mark.parametrize(
    ("target", "valid"),
    [("other.md#a-heading", True), ("other.md#missing", False), ("missing.md", False)],
)
def test_local_links_check_both_target_and_heading(reference_tree: Path, target: str, *, valid: bool) -> None:
    assert (not check_links("docs/page.md", f"[link]({target})", reference_tree)) is valid


def test_worked_markdown_link_placeholder_is_not_a_real_destination(reference_tree: Path) -> None:
    assert check_links("docs/page.md", "| [!X](url) |", reference_tree) == []
    assert check_links("docs/page.md", "| [!X](missing.md) |", reference_tree)


def test_nested_instructions_can_cite_their_local_source(reference_tree: Path) -> None:
    path = reference_tree / "hooks/scripts/handler.py"
    path.parent.mkdir(parents=True)
    path.write_text("def handle():\n    return True\n")
    assert check_references("hooks/CLAUDE.md", "`scripts/handler.py::handle`", ReferenceIndex(reference_tree)) == []


def test_anchor_parser_respects_fences_explicit_ids_and_duplicate_headings() -> None:
    text = '# One\n# One\n## Detailed {#stable-detail}\n```\n# Quoted\n```\n<a id="manual"></a>\n'
    assert headings(text) == {"one", "one_1", "stable-detail", "manual"}


def test_source_index_resolves_dotted_names_and_package_relative_paths(reference_tree: Path) -> None:
    package = reference_tree / "src/teatree/core/nested"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "other.py").write_text("typed: int = 1\nfrom pathlib import Path\n")
    index = ReferenceIndex(reference_tree)
    assert check_references("page.md", "`core/nested/other.py::typed`", index) == []
    assert check_references("page.md", "`nested/other.py::Path`", index) == []
    assert check_references("page.md", "`nested/missing.py`", index)
    assert check_references("page.md", "`teatree.model.Model.act`", index) == []
    assert check_references("page.md", "`teatree.model`", index) == []
    assert check_references("page.md", "`teatree.model.Missing`", index)
    assert check_references("page.md", "`teatree.missing`", index)


def test_structured_scenario_symbols_and_invalid_source_are_handled(reference_tree: Path) -> None:
    (reference_tree / "cases.yaml").write_text("- name: checked_case\n")
    index = ReferenceIndex(reference_tree)
    assert check_references("page.md", "`cases.yaml::checked_case`", index) == []
    assert check_references("page.md", "`cases.yaml::missing`", index)
    assert check_references("page.md", "`docs/other.md::Invalid`", index)
    (reference_tree / "src/teatree/invalid.py").write_text("def invalid(\n")
    assert check_references("page.md", "`src/teatree/invalid.py::invalid`", index)


def test_explicit_example_conventions_and_existing_pins_are_narrow(reference_tree: Path) -> None:
    index = ReferenceIndex(reference_tree)
    assert check_references("page.md", "`<root>/src/teatree/missing.py`", index) == []
    assert check_references("page.md", "`foreign/example.py`", index) == []
    assert check_references("page.md", "`teatree.entrypoint`", index, frozenset({"teatree.entrypoint"})) == []
    assert check_references("page.md", "`src/teatree/missing.py` <!-- skill-symbol-ref: fictional -->", index) == []
    assert (
        check_links("page.md", "```\n[example](absent.md)\n```\n[external](https://example.invalid)", reference_tree)
        == []
    )


def test_static_declarations_metadata_and_file_names_are_not_missing_symbols(reference_tree: Path) -> None:
    source = reference_tree / "src/teatree/model.py"
    source.write_text(source.read_text() + "\nif TYPE_CHECKING:\n    LAZY: str\n")
    registration = reference_tree / "src/teatree/registration.py"
    registration.write_text('GROUP = "teatree.extensions"\nentry_points(group=GROUP)\n')
    index = ReferenceIndex(reference_tree)
    valid = (
        "`teatree.model.LAZY` `teatree.model.__file__` `teatree.extensions` "
        "`[tool.teatree.custom]` `teatree.env` `teatree.container-label` `teatree.agents._*`"
    )
    assert check_references("page.md", valid, index) == []
    assert check_references("page.md", "`teatree.invented`", index)
    assert check_references("page.md", "`teatree.model.MISSING`", index)


def test_pragma_requires_a_reason_and_applies_only_to_its_example(reference_tree: Path) -> None:
    index = ReferenceIndex(reference_tree)
    assert check_references("page.md", "`teatree.missing` <!-- skill-symbol-ref: -->", index)
    example = "<!-- skill-symbol-ref: fictional example -->\n\n```\n`teatree.missing`\n```\n"
    assert check_references("page.md", example, index) == []
    assert check_references("page.md", example + "\n`teatree.missing`\n", index)


def test_route_glob_and_placeholder_do_not_hide_an_adjacent_broken_reference(reference_tree: Path) -> None:
    index = ReferenceIndex(reference_tree)
    assert check_references("page.md", "`GET /docs/route.json?download=1`", index) == []
    assert check_references("page.md", "`GET /docs/route.json src/teatree/missing.py`", index)
    assert check_references("page.md", "`<root>/src/teatree/missing.py`", index) == []
    assert check_references("page.md", "`src/teatree/*.py src/teatree/missing.py`", index)
    assert check_references("page.md", "`$ROOT src/teatree/missing.py`", index)


def test_image_links_are_validated_like_other_local_links(reference_tree: Path) -> None:
    assert check_links("docs/page.md", "![diagram](missing.png)", reference_tree)


def test_untracked_source_cannot_vouch_for_a_reference(reference_tree: Path) -> None:
    (reference_tree / "src/teatree/untracked.py").write_text("class Invented:\n    pass\n")
    index = ReferenceIndex(reference_tree, tracked=frozenset({"src/teatree/model.py"}))
    assert check_references("page.md", "`teatree.model.Model`", index) == []
    assert check_references("page.md", "`teatree.untracked.Invented`", index)
    assert check_references("page.md", "`src/teatree/untracked.py::Invented`", index)


def test_parent_links_and_citations_stay_within_the_repository(reference_tree: Path) -> None:
    index = ReferenceIndex(reference_tree)
    assert index.is_source(reference_tree / "../outside.py") is False
    assert check_links("docs/page.md", "[outside](../../outside.md)", reference_tree)
    assert check_references("docs/page.md", "`../src/teatree/model.py::Model`", index) == []


@pytest.mark.parametrize(
    ("markdown", "valid", "invalid"),
    [
        ("## Café {#CaseID}\n", "CaseID", "caseid"),
        ("## Café {#CaseID}\n", "CaseID", "café"),
        ("# One\n# One\n", "one_1", "one-1"),
        ("## Résumé\n", "resume", "résumé"),
        ("## Two   spaces\n", "two-spaces", "two---spaces"),
        ("## My <span>title</span>\n", "my-title", "my-spantitlespan"),
        ("## `_literal_`\n", "_literal_", "literal"),
        ("## &#95;Entity&#95;\n", "_entity_", "entity"),
        ("## __Bold__\n", "bold", "__bold__"),
        ("## [Title][label]\n\n[label]: https://example.invalid\n", "title", "titlelabel"),
        ("Setext heading\n=============\n", "setext-heading", "invented"),
        ("````\n```\n## Example only\n```\n````\n\n## Actual\n", "actual", "example-only"),
        ("## A {#123:other}\n", "123:other", "a-123other"),
    ],
)
def test_site_links_match_the_configured_markdown_renderer(
    reference_tree: Path, markdown: str, valid: str, invalid: str
) -> None:
    (reference_tree / "docs/other.md").write_text(markdown)
    assert check_links("docs/page.md", f"[link](other.md#{valid})", reference_tree) == []
    assert check_links("docs/page.md", f"[link](other.md#{invalid})", reference_tree)


def test_site_heading_ids_reserve_explicit_names_and_ignore_fenced_examples() -> None:
    text = '# One\n# One\n# One\n## Café {#one_1}\n```\n<a id="fictional"></a>\n```\n# !!!\n# !!!\n'
    assert headings(text) == {"one", "one_1", "one_2", "one_3", "_1", "_2"}


def test_repository_page_links_keep_github_heading_ids(reference_tree: Path) -> None:
    (reference_tree / "README.md").write_text("# Résumé\n# Résumé\n# `code <root>`\n# _Emphasis_\n")
    assert check_links("docs/page.md", "[root](../README.md#résumé-1)", reference_tree) == []
    assert check_links("docs/page.md", "[root](../README.md#resume_1)", reference_tree)
    assert headings("# `code <root>`\n# _Emphasis_\n", github=True) == {"code-root", "emphasis"}


@pytest.mark.parametrize(
    ("heading", "anchor", "lands"),
    [
        ('### <a id="detail-ab12"></a>Custody', "detail-ab12", True),
        ('### <a id="detail-ab12"></a>Custody', "custody", True),
        ("### Custody {#detail-ab12}", "detail-ab12", False),
        ("## Fast — and safe", "fast--and-safe", True),
        ("## Fast — and safe", "fast-and-safe", False),
        ("## Résumé", "resume", False),
    ],
)
def test_a_heading_link_counts_only_when_it_lands_on_github_too(
    reference_tree: Path, *, heading: str, anchor: str, lands: bool
) -> None:
    (reference_tree / "docs/other.md").write_text(f"# Other\n\n{heading}\n")

    findings = check_github_anchors("docs/page.md", f"[link](other.md#{anchor})", reference_tree)

    assert [finding.message for finding in findings] == (
        [] if lands else [f"missing link anchor on GitHub: other.md#{anchor}"]
    )


def test_a_link_to_our_own_page_on_github_is_checked_like_a_local_one(reference_tree: Path) -> None:
    (reference_tree / "README.md").write_text("# First steps\n")
    page = "[link](https://github.com/souliane/teatree/blob/main/{})"

    assert check_github_anchors("docs/page.md", page.format("README.md#first-steps"), reference_tree) == []
    assert check_github_anchors("docs/page.md", page.format("README.md#last-steps"), reference_tree)
    assert check_github_anchors("docs/page.md", page.format("GONE.md#first-steps"), reference_tree)
    assert check_github_anchors("docs/page.md", "[link](https://example.invalid/x.md#y)", reference_tree) == []


def test_metadata_requires_a_parseable_shipped_group_declaration(reference_tree: Path) -> None:
    source = reference_tree / "src/teatree/registration.py"
    source.write_text('entry_points(group="teatree.ghost")\ndef broken(\n')
    assert not ReferenceIndex(reference_tree).is_metadata("teatree.ghost")
    source.write_text('entry_points(group="teatree.extensions", name="teatree.ghost")\n')
    index = ReferenceIndex(reference_tree)
    assert index.is_metadata("teatree.extensions")
    assert not index.is_metadata("teatree.ghost")


def test_untracked_package_cannot_change_a_shipped_short_source_alias(reference_tree: Path) -> None:
    package = reference_tree / "src/teatree/nested/extension"
    package.mkdir(parents=True)
    init = package / "__init__.py"
    init.write_text("")
    source = package / "service.py"
    source.write_text("class Service:\n    pass\n")
    untracked = reference_tree / "src/teatree/scratch/extension"
    untracked.mkdir(parents=True)
    (untracked / "__init__.py").write_text("")
    (untracked / "service.py").write_text("class Invented:\n    pass\n")
    tracked = frozenset(path.relative_to(reference_tree).as_posix() for path in (init, source))
    index = ReferenceIndex(reference_tree, tracked=tracked)
    assert check_references("docs/page.md", "`extension/service.py::Service`", index) == []
    assert check_references("docs/page.md", "`extension/service.py::Invented`", index)
