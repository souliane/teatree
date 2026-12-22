# test-path: cross-cutting — reads the root guide, every area guide and every file that cites one
"""Contributors can follow the root guide and citations to the sole owner of each area heading."""

import re
import subprocess
from collections import Counter
from pathlib import Path

from teatree.quality.local_verification import area_guides, instruction_pages

ROOT = Path(__file__).resolve().parents[2]


def _headings(page: Path) -> list[str]:
    return re.findall(r"^#{2,3} (.+)$", page.read_text(), re.MULTILINE)


def test_each_area_heading_has_one_linked_home() -> None:
    guides = area_guides(ROOT)
    counts = Counter(title for page in instruction_pages(ROOT) for title in _headings(page))
    routes = {ROOT / target for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", (ROOT / "AGENTS.md").read_text())}
    assert guides and set(guides) <= routes
    assert {title for page in guides for title in _headings(page) if counts[title] != 1} == set()


def test_citations_to_moved_headings_name_their_current_guide() -> None:
    titles = {heading.split(" (")[0].split(":")[0] for guide in area_guides(ROOT) for heading in _headings(guide)}
    moved = "|".join(re.escape(title) for title in sorted(titles, key=len, reverse=True))
    citation = re.compile(rf'\bAGENTS\.md`?\s+(?:§\s*)?["\']?(?:{moved})(?![\w-])', re.IGNORECASE)
    paths = subprocess.check_output(
        ["git", "grep", "-Ilz", "-F", "AGENTS.md", "--", "*.py", "*.md"], cwd=ROOT, text=True
    ).split("\0")
    assert [path for path in paths if path and citation.search(" ".join((ROOT / path).read_text().split()))] == []
