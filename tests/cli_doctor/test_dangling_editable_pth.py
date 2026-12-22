# test-path: cross-cutting
"""``_check_project_venv_editable_pths`` + the editable-.pth reading primitives.

Cross-cutting: the doctor check lives in ``teatree.cli`` while the primitives live in
``teatree.utils.editable_pth``, so no single mirror dir covers both imports.
"""

import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.cli.doctor.checks_environment import _check_project_venv_editable_pths
from teatree.utils import editable_pth


class TestEditablePthPrimitives:
    def test_uv_tool_dir_default_when_env_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        assert editable_pth.uv_tool_dir() == Path.home() / ".local" / "share" / "uv" / "tools"

    def test_uv_tool_dir_honours_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "custom"))
        assert editable_pth.uv_tool_dir() == tmp_path / "custom"

    def test_teatree_pth_path_none_when_no_pth_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # lib/python*/site-packages exists but holds no teatree.pth.
        site = tmp_path / "uvtools" / "teatree" / "lib" / "python3.13" / "site-packages"
        site.mkdir(parents=True)
        monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "uvtools"))
        assert editable_pth.teatree_pth_path() is None

    def test_pth_source_dirs_empty_on_unreadable_file(self, tmp_path: Path) -> None:
        # A directory (not a file) read as text raises OSError → empty list.
        not_a_file = tmp_path / "as-dir"
        not_a_file.mkdir()
        assert editable_pth.pth_source_dirs(not_a_file) == []


def _project_venv_pth(root: Path, line: str) -> Path:
    site = root / ".venv" / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    pth = site / "teatree.pth"
    pth.write_text(f"import _virtualenv\n{line}\n", encoding="utf-8")
    return pth


def _project_check_output(repos: list[tuple[str, Path]]) -> tuple[bool, str]:
    out = io.StringIO()
    with patch("teatree.cli.doctor.known_repos.collect_repos", return_value=repos), redirect_stdout(out):
        verdict = _check_project_venv_editable_pths()
    return verdict, out.getvalue()


class TestSitePackages:
    def test_of_project_is_the_venv_site_dir(self, tmp_path: Path) -> None:
        pth = _project_venv_pth(tmp_path, str(tmp_path))
        assert editable_pth.SitePackages.of_project(tmp_path) == editable_pth.SitePackages(pth.parent)

    def test_of_project_is_none_without_a_venv(self, tmp_path: Path) -> None:
        assert editable_pth.SitePackages.of_project(tmp_path) is None

    def test_dangling_entries_name_each_gone_line_and_resolve_relative_ones(self, tmp_path: Path) -> None:
        site = tmp_path / "site"
        site.mkdir()
        (site / "kept").mkdir()
        gone = tmp_path / "gone"
        (site / "a.pth").write_text(f"kept\n{gone}\n# comment\n", encoding="utf-8")
        assert editable_pth.SitePackages(site).dangling_entries() == ((site / "a.pth", gone),)

    def test_referrers_are_the_pth_files_naming_a_dir_inside_the_checkout(self, tmp_path: Path) -> None:
        checkout = tmp_path / "wt"
        pth = _project_venv_pth(tmp_path / "clone", str(checkout / "src"))
        _project_venv_pth(tmp_path / "other", str(tmp_path / "elsewhere"))
        assert editable_pth.SitePackages(pth.parent).referrers(checkout) == (pth,)
        assert editable_pth.SitePackages.of_project(tmp_path / "other").referrers(checkout) == ()

    def test_an_unreadable_pth_raises_rather_than_reading_as_no_referrer(self, tmp_path: Path) -> None:
        site = tmp_path / "site"
        (site / "unreadable.pth").mkdir(parents=True)
        with pytest.raises(OSError, match=r"unreadable\.pth"):
            editable_pth.SitePackages(site).referrers(tmp_path / "wt")


class TestCheckProjectVenvEditablePths:
    def test_an_unreadable_pth_warns_instead_of_passing_silently(self, tmp_path: Path) -> None:
        root = tmp_path / "clone"
        (root / ".venv" / "lib" / "python3.13" / "site-packages" / "unreadable.pth").mkdir(parents=True)
        ok, output = _project_check_output([("clone", root)])
        assert ok is True
        assert f"WARN  Could not read the .pth files of {root}/.venv" in output

    def test_fails_naming_the_pth_the_missing_dir_and_the_repair(self, tmp_path: Path) -> None:
        root = tmp_path / "clone"
        gone = tmp_path / "reaped-worktree" / "src"
        pth = _project_venv_pth(root, str(gone))
        verdict, output = _project_check_output([("teatree", root)])
        assert verdict is False
        assert str(pth) in output
        assert str(gone) in output
        assert f"uv sync --directory {root} --reinstall" in output

    def test_passes_when_every_line_resolves(self, tmp_path: Path) -> None:
        root = tmp_path / "clone"
        (root / "src").mkdir(parents=True)
        _project_venv_pth(root, str(root / "src"))
        assert _project_check_output([("teatree", root)]) == (True, "")

    def test_scans_the_venv_of_the_fork_that_vendors_core(self, tmp_path: Path) -> None:
        fork = tmp_path / "fork"
        vendored = fork / "vendor" / "teatree"
        vendored.mkdir(parents=True)
        (vendored / "pyproject.toml").write_text('[project]\nname = "teatree"\n', encoding="utf-8")
        (fork / "pyproject.toml").write_text('[project]\nname = "acme-factory"\n', encoding="utf-8")
        _project_venv_pth(fork, str(tmp_path / "reaped"))
        verdict, output = _project_check_output([("teatree", vendored)])
        assert verdict is False
        assert f"uv sync --directory {fork} --reinstall" in output
