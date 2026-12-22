"""Enforce document budgets and the aggregate Markdown budget outside `skills/`.

The long-form Factory visual guide is excluded from the aggregate budget, and so is every page `.gitattributes` marks
generated: its generator decides its size.

A budget starts at the size a document had when it was set and is lowered in the change that shrinks the document,
until it meets the target beside it; a document still below its target may grow up to it.
"""

from tests._ci_workflows import REPO_ROOT, generated_files, tracked_files

#: path -> (budget, target), in lines.
DOCUMENT_BUDGETS: dict[str, tuple[int, int]] = {
    # The archived project's one introduction: it carries the design and its diagrams, so readers need no second page.
    "README.md": (320, 320),
    "AGENTS.md": (74, 74),
    "docs/BLUEPRINT.md": (900, 900),
    "evals/README.md": (600, 500),
}
#: (budget, target) for the tracked Markdown covered by the aggregate check.
MARKDOWN_OUTSIDE_SKILLS: tuple[int, int] = (11_873, 5_900)


def _lines(path: str) -> int:
    return len((REPO_ROOT / path).read_text(encoding="utf-8").splitlines())


def markdown_outside_skills() -> list[str]:
    """The hand-written Markdown outside `skills/`."""
    generated = generated_files()
    return [
        path
        for path in tracked_files()
        if path.endswith(".md") and not path.startswith("skills/") and path not in generated
    ]


def over_budget(budgets: dict[str, tuple[int, int]]) -> list[str]:
    return [f"{path}: {_lines(path)} > {budget}" for path, (budget, _) in budgets.items() if _lines(path) > budget]


def test_every_budgeted_document_is_within_its_budget() -> None:
    assert over_budget(DOCUMENT_BUDGETS) == []


def test_the_markdown_outside_skills_is_within_its_budget() -> None:
    files = [path for path in markdown_outside_skills() if path != "docs/a-visual-guide-to-the-harness.md"]

    assert len(files) > 50
    assert sum(_lines(path) for path in files) <= MARKDOWN_OUTSIDE_SKILLS[0]


def test_the_aggregate_counts_the_hand_written_pages_and_no_generated_one() -> None:
    counted = set(markdown_outside_skills())
    generated_pages = {path for path in generated_files() if path.endswith(".md")}

    assert generated_pages
    assert generated_pages.isdisjoint(counted)
    assert {"README.md", "evals/README.md", "docs/gates.md"} <= counted


def test_no_budget_is_below_its_target() -> None:
    assert [path for path, (budget, target) in DOCUMENT_BUDGETS.items() if budget < target] == []
    assert MARKDOWN_OUTSIDE_SKILLS[0] >= MARKDOWN_OUTSIDE_SKILLS[1]


def test_a_document_grown_past_its_budget_is_named() -> None:
    assert over_budget({"README.md": (_lines("README.md") - 1, 150)}) == [
        f"README.md: {_lines('README.md')} > {_lines('README.md') - 1}"
    ]
