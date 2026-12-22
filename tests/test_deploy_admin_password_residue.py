import re
import subprocess
from pathlib import Path

from teatree.deploy_layout import DEPLOY_DIR

_REPO = Path(__file__).resolve().parents[1]
_RESIDUE = re.compile(r"admin[-_ ]password", re.IGNORECASE)
_RETIRED_IDENTIFIERS = "|".join(
    (
        "T3_" + "ADMIN_PASSWORD",
        "FACTORY_" + "ADMIN_PASSWORD",
    )
)
_CORE_FILES_THAT_STILL_NAME_ONE = (
    "docs/blueprint",
    "src/teatree/cli/admin.py",
    "src/teatree/core/sealed/references.py",
    "tests",
)
_FILES_THAT_NEVER_ASK_FOR_ONE = (
    *(_REPO / DEPLOY_DIR).rglob("*"),
    *(_REPO / "docs").glob("*.md"),
    _REPO / "docs" / "ci.md",
)


def test_no_deploy_file_or_runbook_names_an_admin_password() -> None:
    named_in = [
        str(path.relative_to(_REPO))
        for path in _FILES_THAT_NEVER_ASK_FOR_ONE
        if path.is_file() and _RESIDUE.search(path.read_text(encoding="utf-8", errors="replace"))
    ]

    assert named_in == []


def test_no_tracked_file_outside_the_core_files_listed_names_a_retired_admin_password_identifier() -> None:
    found = subprocess.run(
        [
            "git",
            "grep",
            "-nE",
            _RETIRED_IDENTIFIERS,
            "--",
            ".",
            *(f":!{path}" for path in _CORE_FILES_THAT_STILL_NAME_ONE),
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (found.returncode, found.stdout) == (1, "")
