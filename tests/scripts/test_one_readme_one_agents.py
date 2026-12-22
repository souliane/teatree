"""Each top-level agent page has one title: its second one is a section, not a second document."""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGES = ("README.md", "AGENTS.md", "CLAUDE.md")


def _titles(text: str) -> list[str]:
    titles = []
    fence = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        marker = stripped[:3]
        if marker in {"```", "~~~"}:
            fence = "" if fence == marker else fence or marker
        elif not fence and line.startswith("# "):
            titles.append(line)
    return titles


@pytest.mark.parametrize("page", PAGES)
def test_the_page_has_one_title(page: str) -> None:
    assert len(_titles((REPO_ROOT / page).read_text(encoding="utf-8"))) == 1


def test_a_hash_comment_inside_a_fence_is_not_a_title() -> None:
    text = "# Title\n\n```bash\n# a comment\n```\n\n~~~\n# another\n~~~\n\n# Second\n"

    assert _titles(text) == ["# Title", "# Second"]
