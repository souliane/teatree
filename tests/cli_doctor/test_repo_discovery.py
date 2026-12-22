"""``DoctorService.find_teatree_repo`` — repo discovery.

Lifted verbatim from the former monolithic ``tests/test_cli_doctor.py``.
No behavior change: same assertions and helpers,
only relocated under a focused package by concern.
"""

from unittest.mock import patch

from teatree.cli.doctor import DoctorService


class TestFindTeatreeRepo:
    def test_finds_via_t3_repo_env(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "teatree"\n')
        monkeypatch.setenv("FACTORY_SRC_DIR", str(tmp_path))
        monkeypatch.chdir(tmp_path.parent)

        assert DoctorService.find_teatree_repo() == tmp_path

    def test_auto_detects_via_find_project_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FACTORY_SRC_DIR", raising=False)
        monkeypatch.chdir(tmp_path.parent)

        with patch("teatree.find_project_root", return_value=tmp_path):
            assert DoctorService.find_teatree_repo() == tmp_path

    def test_returns_none_when_env_missing_and_auto_detect_fails(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FACTORY_SRC_DIR", raising=False)
        monkeypatch.chdir(tmp_path)

        with patch("teatree.find_project_root", return_value=None):
            assert DoctorService.find_teatree_repo() is None

    def test_prefers_cwd_worktree_over_t3_repo_env(self, tmp_path, monkeypatch):
        main_clone = tmp_path / "main"
        main_clone.mkdir()
        (main_clone / "pyproject.toml").write_text('[project]\nname = "teatree"\n')
        worktree = tmp_path / "ac-123-ticket" / "teatree"
        worktree.mkdir(parents=True)
        (worktree / "pyproject.toml").write_text('[project]\nname = "teatree"\n')
        monkeypatch.setenv("FACTORY_SRC_DIR", str(main_clone))
        monkeypatch.chdir(worktree)

        assert DoctorService.find_teatree_repo() == worktree
