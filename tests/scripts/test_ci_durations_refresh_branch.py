# test-path: cross-cutting — the subject is a scripts/ci script that reads the durations home.
"""The durations refresh updates its branch and never rebuilds it over a hand fix: real git against a bare origin."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.ci.durations_refresh_branch import main
from teatree.quality.durations_file import DURATIONS_PATH

GIT = shutil.which("git") or "/usr/bin/git"
BRANCH = "ci/test-durations-refresh"
GENERATED = DURATIONS_PATH.as_posix()
HAND_FIXED = "tests/test_ceilings.py"
BASE_DURATIONS = '{\n "tests/a.py": 1.0\n}\n'
BRANCH_DURATIONS = '{\n "tests/a.py": 2.0\n}\n'
LANDED_DURATIONS = '{\n "tests/a.py": 3.0\n}\n'
FRESH_DURATIONS = '{\n "tests/a.py": 4.0\n}\n'
HAND_FIX = "TIGHT_FRACTION = 0.10\n"


def _env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_env()).stdout


def _write(repo: Path, relative: str, content: str) -> None:
    (repo / relative).parent.mkdir(parents=True, exist_ok=True)
    (repo / relative).write_text(content, encoding="utf-8")


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    probe = [GIT, "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant]
    return subprocess.run(probe, check=False, capture_output=True, env=_env()).returncode == 0


def _refresh(repo: Path, *, fresh: str = FRESH_DURATIONS) -> int:
    _write(repo, GENERATED, fresh)
    return main(["--branch", BRANCH, "--repo", str(repo)])


def _advance_main(repo: Path, relative: str, content: str) -> None:
    _write(repo, relative, content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Move {relative} on main")
    _git(repo, "push", "-q", "origin", "main")


def _push_refresh_branch(repo: Path, *, hand_fix: str | None) -> str:
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _write(repo, GENERATED, BRANCH_DURATIONS)
    _git(repo, "commit", "-qam", "Refresh the durations")
    if hand_fix is not None:
        _write(repo, HAND_FIXED, hand_fix)
        _git(repo, "commit", "-qam", "Drop the stale ceilings")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "push", "-q", "origin", BRANCH)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-qD", BRANCH)
    return tip


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=_env())
    subprocess.run([GIT, "clone", "-q", str(origin), str(work)], check=True, capture_output=True, env=_env())
    for key, value in (("user.name", "refresh-bot"), ("user.email", "refresh-bot"), ("commit.gpgsign", "false")):
        _git(work, "config", key, value)
    _write(work, GENERATED, BASE_DURATIONS)
    _write(work, HAND_FIXED, "TIGHT_FRACTION = 0.75\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "init")
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.mark.integration
class TestRebuildWhenNothingWouldBeLost:
    def test_a_missing_remote_branch_is_built_from_the_base(
        self, clone: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _refresh(clone) == 0

        assert _git(clone, "rev-parse", "--abbrev-ref", "HEAD").strip() == BRANCH
        assert (clone / GENERATED).read_text(encoding="utf-8") == FRESH_DURATIONS
        assert _git(clone, "rev-list", "--count", "origin/main..HEAD").strip() == "1"
        assert "mode=fresh" in capsys.readouterr().out

    def test_a_branch_carrying_only_the_durations_is_rebuilt(
        self, clone: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _push_refresh_branch(clone, hand_fix=None)

        assert _refresh(clone) == 0

        assert _git(clone, "rev-list", "--count", "origin/main..HEAD").strip() == "1"
        assert "mode=fresh" in capsys.readouterr().out


@pytest.mark.integration
class TestHandFixesSurvive:
    def test_a_commit_touching_another_file_survives_the_refresh(
        self, clone: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hand = _push_refresh_branch(clone, hand_fix=HAND_FIX)
        _advance_main(clone, "README.md", "main moved on\n")

        assert _refresh(clone) == 0

        head = _git(clone, "rev-parse", "HEAD").strip()
        assert _is_ancestor(clone, hand, head)
        assert _is_ancestor(clone, _git(clone, "rev-parse", "origin/main").strip(), head)
        assert (clone / HAND_FIXED).read_text(encoding="utf-8") == HAND_FIX
        assert (clone / GENERATED).read_text(encoding="utf-8") == FRESH_DURATIONS
        out = capsys.readouterr().out
        assert "mode=preserved" in out
        assert HAND_FIXED in out

    def test_a_conflict_confined_to_the_durations_takes_the_fresh_file(self, clone: Path) -> None:
        hand = _push_refresh_branch(clone, hand_fix=HAND_FIX)
        _advance_main(clone, GENERATED, LANDED_DURATIONS)

        assert _refresh(clone) == 0

        assert _is_ancestor(clone, hand, _git(clone, "rev-parse", "HEAD").strip())
        assert (clone / GENERATED).read_text(encoding="utf-8") == FRESH_DURATIONS
        assert (clone / HAND_FIXED).read_text(encoding="utf-8") == HAND_FIX


@pytest.mark.integration
class TestItRefusesRatherThanDiscard:
    def test_a_conflict_outside_the_durations_refuses_and_leaves_the_branch(
        self, clone: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hand = _push_refresh_branch(clone, hand_fix=HAND_FIX)
        _advance_main(clone, HAND_FIXED, "TIGHT_FRACTION = 0.50\n")

        assert _refresh(clone) == 1

        err = capsys.readouterr().err
        assert "::error::" in err
        assert HAND_FIXED in err
        assert not (clone / ".git" / "MERGE_HEAD").exists()
        assert _git(clone, "rev-parse", "HEAD").strip() == hand

    def test_a_missing_durations_file_fails_loud(self, clone: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (clone / GENERATED).unlink()

        assert main(["--branch", BRANCH, "--repo", str(clone)]) == 1

        assert "::error::" in capsys.readouterr().err
