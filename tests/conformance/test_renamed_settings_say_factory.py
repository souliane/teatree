"""A renamed setting or handshake is spelled with the ``FACTORY_`` prefix; its former name never returns."""

import re
from pathlib import Path

import pytest

from teatree.utils.env import RUN_TASK_ENV
from tests.secret_memory_store import FILE_ENV, NAMES_ENV

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("src", "tests", "deploy", "docs", "skills", "dev", "scripts", "hooks", "evals")
SCANNED_FILES = (
    "docs/BLUEPRINT.md",
    "AGENTS.md",
    "README.md",
    "tach.toml",
    "pyproject.toml",
    ".pre-commit-config.yaml",
)
#: Written by a generator from the tree, so it follows the tree and is not checked here.
GENERATED = REPO_ROOT / "docs" / "generated"
TEXT_SUFFIXES = frozenset({".py", ".md", ".toml", ".yaml", ".yml", ".json", ".jsonl", ".sh", ".txt", ".cfg", ""})
#: The former names, each spelled here in two parts so this file does not name them.
RETIRED_TAILS = (
    "TASK_ID",
    "OWNER_ASK_BACKGROUND_SYNC",
    "OWNER_ASK_SYNC_TRANSPORT",
    "OWNER_ASK_LEDGER_PATH",
    "OWNER_ASK_CAPTURE_BUDGET_SECONDS",
    "TEST_SECRET_FILE",
    "TEST_SECRET_DIR",
)
RETIRED = re.compile(r"\bT3" + "_(?:" + "|".join(RETIRED_TAILS) + r")\b")
CURRENT = (RUN_TASK_ENV, FILE_ENV, NAMES_ENV)


def _text_files() -> list[Path]:
    found = [REPO_ROOT / name for name in SCANNED_FILES if (REPO_ROOT / name).is_file()]
    for root in SCANNED:
        if (REPO_ROOT / root).is_dir():
            found += [
                path
                for path in (REPO_ROOT / root).rglob("*")
                if path.is_file()
                and path.suffix in TEXT_SUFFIXES
                and "__pycache__" not in path.parts
                and not path.is_relative_to(GENERATED)
            ]
    return sorted(found)


def test_no_file_names_a_retired_name() -> None:
    hits = {
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for path in _text_files()
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1)
        if RETIRED.search(line)
    }
    assert hits == set()


@pytest.mark.parametrize("name", CURRENT)
def test_each_renamed_name_has_the_factory_prefix(name: str) -> None:
    assert name.startswith("FACTORY_")


@pytest.mark.parametrize("line", ["T3" + "_TASK_ID=12", '{"T3' + '_TASK_ID": "7"}', "T3" + "_OWNER_ASK_LEDGER_PATH=/x"])
def test_the_pin_sees_a_former_name(line: str) -> None:
    assert RETIRED.search(line)
