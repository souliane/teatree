"""No module, script, doc or setting brings back a master key or sealed values: secrets live in Secret Manager only.

Migrations are history and keep the names of the tables they once created; the ledgers of removed tests name the
tests that went with them. Everything else is scanned.
"""

import re
from pathlib import Path

import pytest

from teatree.deploy_layout import ENTRYPOINT

_ROOT = Path(__file__).resolve().parents[2]
_SCANNED = ("src", "deploy", "scripts", "dev", "hooks", "skills", "docs", "ci", "AGENTS.md")
_SKIPPED_PARTS = frozenset({"migrations", "__pycache__", "node_modules"})
_SKIPPED_NAMES = frozenset({"test_durations.json", "overlay_test_durations.json"})
_SUFFIXES = frozenset({".py", ".sh", ".md", ".toml", ".yaml", ".yml", ".json", ".txt", ".cfg", ".env", ""})
#: The one line that names the former key files: init closes them (mode 000) and keeps them beside the database copy.
_FORMER_FILES_LINE = (ENTRYPOINT, '    for former in "$FACTORY_CONFIG_DIR/master-key" ')
_FORBIDDEN = re.compile(
    r"master[_ -]?key|MasterKey|T3_MASTER_KEY|teatree\.utils\.sealing|SealedSecret|UserAiCredential"
    r"|sealed[_ ](?:secret|store|row|credential|value|table)",
    re.IGNORECASE,
)


def _files() -> list[Path]:
    found: list[Path] = []
    for name in _SCANNED:
        top = _ROOT / name
        candidates = [top] if top.is_file() else sorted(top.rglob("*")) if top.is_dir() else []
        found.extend(
            path
            for path in candidates
            if path.is_file()
            and path.suffix in _SUFFIXES
            and path.name not in _SKIPPED_NAMES
            and not _SKIPPED_PARTS.intersection(path.relative_to(_ROOT).parts)
        )
    return found


def _mentions(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []
    relative = str(path.relative_to(_ROOT))
    return [
        f"{relative}:{number}: {match.group(0)}"
        for number, line in enumerate(text.splitlines(), start=1)
        if (relative, line[: len(_FORMER_FILES_LINE[1])]) != _FORMER_FILES_LINE
        for match in _FORBIDDEN.finditer(line)
    ]


def test_nothing_outside_the_migrations_names_a_master_key_or_a_sealed_value() -> None:
    mentions = [mention for path in _files() for mention in _mentions(path)]

    assert mentions == []


@pytest.mark.parametrize(
    "planted",
    [
        "from teatree.utils.sealing import MasterKey",
        'os.environ["T3_MASTER_KEY_SOURCE"]',
        "class SealedSecret(models.Model):",
        "UserAiCredential.objects.store(user=user)",
        "the sealed store keeps the rows",
        "keep a copy of the master key",
    ],
)
def test_the_scan_sees_each_spelling(planted: str, tmp_path: Path) -> None:
    module = tmp_path / "planted.py"
    module.write_text(planted, encoding="utf-8")

    assert _FORBIDDEN.search(module.read_text(encoding="utf-8"))


def test_the_scan_reads_the_trees_it_guards() -> None:
    scanned = {path.relative_to(_ROOT).parts[0] for path in _files()}

    assert {"src", "deploy", "docs", "skills"} <= scanned
