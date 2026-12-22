"""The plugin page's laptop section is two actions and asks for nothing local, and the documentation check passes on the pages.

A command that stops resolving, or a plugin name the manifests no longer carry, fails CI.
"""

import json
import re
from pathlib import Path

import pytest

from scripts.hooks import check_docs
from teatree.quality.docs_map import corpus_paths, load_map

_ROOT = Path(__file__).resolve().parents[2]
_USER_HEADING = "## Install on a developer laptop"
_CHECKED_PAGES = ("README.md", "docs/plugins.md")
_NOT_ON_A_LAPTOP = re.compile(
    r"\bt3 [a-z<]|\buv\b|\bdocker\b|\bpip\b|\bvenv\b|virtual environment|\bgit clone\b|\bFACTORY_CLONE_DIR\b",
    re.IGNORECASE,
)
_MARKETPLACE_ADD = re.compile(r"^\s*/plugin marketplace add (\S+)$", re.MULTILINE)
_PLUGIN_INSTALL = re.compile(r"^\s*/plugin install (\S+)$", re.MULTILINE)


def _section(text: str, heading: str) -> str:
    _, found, rest = text.partition(f"{heading}\n")
    assert found, f"{heading!r} is missing"
    return re.split(r"^## ", rest, maxsplit=1, flags=re.MULTILINE)[0]


def _read(relative: str) -> str:
    return (_ROOT / relative).read_text(encoding="utf-8")


def _asks_for_something_local(section: str) -> list[str]:
    return [match[0] for match in _NOT_ON_A_LAPTOP.finditer(section)]


def test_the_laptop_section_installs_the_plugin_the_manifests_name() -> None:
    section = _section(_read("docs/plugins.md"), _USER_HEADING)
    marketplace = json.loads(_read(".claude-plugin/marketplace.json"))
    plugin = json.loads(_read(".claude-plugin/plugin.json"))

    assert _PLUGIN_INSTALL.findall(section) == [f"{plugin['name']}@{marketplace['name']}"]
    assert plugin["name"] in {entry["name"] for entry in marketplace["plugins"]}
    assert len(_MARKETPLACE_ADD.findall(section)) == 1


def test_the_laptop_section_asks_for_nothing_beyond_the_plugin_and_a_google_sign_in() -> None:
    section = _section(_read("docs/plugins.md"), _USER_HEADING)

    assert _asks_for_something_local(section) == []
    assert "gcloud auth login" in section


@pytest.mark.parametrize(
    "planted",
    [
        "Run `t3 setup` once.",
        "uv tool install --editable .",
        "Start Docker first.",
        "Create a virtual environment.",
        "git clone the repository",
    ],
)
def test_a_planted_local_step_in_the_laptop_section_is_found(planted: str) -> None:
    section = _section(f"{_USER_HEADING}\n1. Open Claude Code.\n2. {planted}\n\n## Next\n", _USER_HEADING)

    assert _asks_for_something_local(section)


def test_the_documentation_check_passes_on_the_pages_a_colleague_reads() -> None:
    corpus = {item.relative_to(_ROOT).as_posix() for item in corpus_paths(_ROOT, load_map(_ROOT))}

    assert set(_CHECKED_PAGES) <= corpus
    assert check_docs.check_tree(_ROOT, pages=frozenset(_CHECKED_PAGES)) == []
