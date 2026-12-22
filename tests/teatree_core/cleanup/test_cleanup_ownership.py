"""Ownership guard — exclude a colleague's work on a product repo, real git.

Anti-vacuous: a repo the agent fixes is never excluded; on a repo the agent
reports on the owner's own branch is kept but a colleague-authored branch is
excluded up front.
"""

import subprocess
from pathlib import Path

from teatree.core.cleanup.cleanup_ownership import is_excluded_by_ownership
from teatree.core.overlays.review import RepoFixMode
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git


def _repo(tmp: Path, *, author_name: str, author_email: str, owner_name: str = "fixture-owner") -> Path:
    """A repo whose local git identity is the OWNER, with a feature branch authored by ``author``."""
    work = tmp / "product"
    work.mkdir()
    _run_git("init", "-q", "-b", "main", cwd=work)
    _run_git("remote", "add", "origin", "https://github.com/acme-product/backend.git", cwd=work)
    _run_git("config", "user.name", owner_name, cwd=work)
    _run_git("config", "user.email", f"{owner_name}@users.noreply.github.com", cwd=work)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    _run_git("commit", "-q", "-m", "initial", cwd=work)
    _run_git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "f.txt").write_text("work\n", encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    env = {**_clean_env(), "GIT_AUTHOR_NAME": author_name, "GIT_AUTHOR_EMAIL": author_email}
    subprocess.run([_GIT, "-C", str(work), "commit", "-q", "-m", "feat: work"], check=True, env=env)
    return work


def test_a_repo_the_agent_fixes_is_never_excluded(tmp_path: Path) -> None:
    work = _repo(tmp_path, author_name="someone-else", author_email="other@corp.com")
    verdict = is_excluded_by_ownership(str(work), "feature", owner_aliases=[], fix_mode=RepoFixMode.FIX)
    assert verdict.excluded is False


def test_a_reported_repo_keeps_the_owner_authored_branch(tmp_path: Path) -> None:
    work = _repo(tmp_path, author_name="fixture-owner", author_email="fixture-owner@users.noreply.github.com")
    verdict = is_excluded_by_ownership(
        str(work), "feature", owner_aliases=["fixture-owner"], fix_mode=RepoFixMode.REPORT
    )
    assert verdict.excluded is False


def test_a_reported_repo_excludes_the_colleague_authored_branch(tmp_path: Path) -> None:
    work = _repo(tmp_path, author_name="a-colleague", author_email="colleague@acme.com")
    verdict = is_excluded_by_ownership(
        str(work), "feature", owner_aliases=["fixture-owner"], fix_mode=RepoFixMode.REPORT
    )
    assert verdict.excluded is True
    assert "colleague-authored" in verdict.reason


def test_owner_alias_matches_even_when_git_identity_differs(tmp_path: Path) -> None:
    # The branch author is a secondary owner alias, not the repo's configured identity.
    work = _repo(tmp_path, author_name="fixture-owner-alt", author_email="alt@personal.com", owner_name="fixture-owner")
    verdict = is_excluded_by_ownership(
        str(work), "feature", owner_aliases=["fixture-owner-alt"], fix_mode=RepoFixMode.REPORT
    )
    assert verdict.excluded is False
