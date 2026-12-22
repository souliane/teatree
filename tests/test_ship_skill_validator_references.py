"""Ship/SKILL.md validator-reference doc-invariant guard.

The ship skill describes how MR/PR title+description linking is enforced.
It must name validators that actually exist: the overlay extension hook
``MetadataHooks.validate_pr`` and its CLI surface ``t3 tool validate-mr``.

This guard asserts that the names are present both in the skill prose and
in the code it points at (anti-vacuous).
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIP_SKILL = REPO_ROOT / "skills" / "ship" / "SKILL.md"
# ``validate_pr`` lives on the overlay's metadata hook class; the guard points at the file that defines it.
OVERLAY_METADATA_MODULE = REPO_ROOT / "src" / "teatree" / "core" / "overlays" / "metadata.py"
TOOLS_CLI = REPO_ROOT / "src" / "teatree" / "cli" / "tools.py"


class TestShipSkillNamesRealValidators:
    def test_names_the_validate_pr_hook(self) -> None:
        prose = SHIP_SKILL.read_text(encoding="utf-8")
        assert "validate_pr" in prose

    def test_names_the_validate_mr_cli_surface(self) -> None:
        prose = SHIP_SKILL.read_text(encoding="utf-8")
        assert "validate-mr" in prose


class TestReferencedSymbolsExistInCode:
    def test_validate_pr_hook_exists_on_overlay_metadata(self) -> None:
        assert "def validate_pr(" in OVERLAY_METADATA_MODULE.read_text(encoding="utf-8")

    def test_validate_mr_cli_command_exists(self) -> None:
        assert 'command("validate-mr")' in TOOLS_CLI.read_text(encoding="utf-8")
