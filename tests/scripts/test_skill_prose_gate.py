"""Tests for ``scripts/hooks/check_skill_prose.py`` against THIS repo's layout.

Drives the real script by subprocess against a throwaway ``git`` repo that
mirrors the layout — ``skills/`` beside the source directories — because the gate reads its own staged diff and so is
only meaningful against a real index.

The gate is inert unless three things agree: the ``git diff --cached``
PATHSPEC reaches the file, the path regex selects it, and the companion regex
recognises the repo's actual code directories. A root-anchored pathspec
short-circuits ``main`` before the regex is ever consulted, so a violation
staged in this repo passed silently — which is what these tests pin.
"""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "hooks" / "check_skill_prose.py"

VIOLATION = "- **Always re-provision before the suite (Non-Negotiable).** Planted.\n"
COMPANION = "def handler() -> None:\n    return None\n"

#: Where authored skills are mounted — none of them at the repo root.
SKILL_MOUNTS = [
    "skills/t3-widget/SKILL.md",
    "skills/t3-widget/references/playbook.md",
    "skills/ship/SKILL.md",
    "skills/ship/references/foo.md",
]

#: Where the repo keeps the code a rule could move into.
COMPANION_MOUNTS = [
    "src/teatree/core/models/ticket.py",
    "hooks/scripts/hook_router.py",
    "scripts/hooks/check_skill_prose.py",
    "tests/teatree_google_tokens/test_overlay_config.py",
]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def _write(repo: Path, relative: str, body: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    _write(tmp_path, "README.md", "# base\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _run_gate(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(SCRIPT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


class TestGateFiresOnThisRepoLayout:
    @pytest.mark.parametrize("skill_path", SKILL_MOUNTS)
    def test_a_planted_rule_in_a_mounted_skill_is_refused(self, repo: Path, skill_path: str) -> None:
        _write(repo, skill_path, VIOLATION)
        _git(repo, "add", "-A")
        result = _run_gate(repo)
        assert result.returncode == 1, f"gate stayed silent on {skill_path}: {result.stdout}"
        assert skill_path in result.stdout

    @pytest.mark.parametrize("companion_path", COMPANION_MOUNTS)
    def test_a_companion_code_change_clears_the_gate(self, repo: Path, companion_path: str) -> None:
        _write(repo, SKILL_MOUNTS[0], VIOLATION)
        _write(repo, companion_path, COMPANION)
        _git(repo, "add", "-A")
        assert _run_gate(repo).returncode == 0

    def test_a_clean_skill_edit_passes(self, repo: Path) -> None:
        _write(repo, SKILL_MOUNTS[0], "Frame findings as personal takeaways.\n")
        _git(repo, "add", "-A")
        assert _run_gate(repo).returncode == 0

    def test_a_skill_shaped_test_fixture_is_not_authored_prose(self, repo: Path) -> None:
        _write(repo, "evals/fixtures/skill_catalog/skills/ac-python/SKILL.md", VIOLATION)
        _git(repo, "add", "-A")
        assert _run_gate(repo).returncode == 0

    def test_a_non_skill_markdown_file_is_ignored(self, repo: Path) -> None:
        _write(repo, "docs/notes.md", VIOLATION)
        _git(repo, "add", "-A")
        assert _run_gate(repo).returncode == 0
