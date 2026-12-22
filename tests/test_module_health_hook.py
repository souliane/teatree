"""Tests for the module-health pre-commit hook."""

import subprocess
from pathlib import Path

import pytest

import scripts.hooks.check_module_health as mod


@pytest.fixture(autouse=True)
def _work_tree(tmp_path: Path) -> None:
    """Make the fixture directory a real work tree.

    The hook resolves the tree its staged names are relative to, and a
    pre-commit hook only ever runs inside one. A non-repo fixture was the only
    venue where it did not, and the silent degrade that tolerated it is the
    fail-open this module now refuses.
    """
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)  # noqa: S607 — `git` from PATH deliberately: the fixture must drive the same git the hook under test resolves


class TestModuleHealthGate:
    def test_blocks_when_dict_object_added(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A new dict[str, object] annotation blocks the commit."""
        target = tmp_path / "src" / "foo.py"
        target.parent.mkdir(parents=True)
        target.write_text("def f() -> dict[str, object]:\n    return {}\n", encoding="utf-8")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mod, "_staged_python_files", lambda: ["src/foo.py"])
        monkeypatch.setattr(mod, "_added_line_numbers", lambda _f, _h: {1})
        monkeypatch.setattr("sys.argv", ["check_module_health.py"])

        assert mod.main() == 1

    def test_relax_commit_message_does_not_bypass(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A ``relax:`` commit subject must NOT bypass the gate."""
        target = tmp_path / "src" / "foo.py"
        target.parent.mkdir(parents=True)
        target.write_text("def f() -> dict[str, object]:\n    return {}\n", encoding="utf-8")

        msg_file = tmp_path / "COMMIT_EDITMSG"
        msg_file.write_text("relax(scope): add dict[str, object] for legacy api\n", encoding="utf-8")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mod, "_staged_python_files", lambda: ["src/foo.py"])
        monkeypatch.setattr(mod, "_added_line_numbers", lambda _f, _h: {1})
        monkeypatch.setattr("sys.argv", ["check_module_health.py", str(msg_file)])

        assert mod.main() == 1


class TestWholeTreeDebtReport:
    """— the over-cap set is visible before it blocks."""

    def _tree(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "over.py").write_text("x = 1\n" * (mod.MAX_LOC + 3), encoding="utf-8")
        (src / "under.py").write_text("x = 1\n", encoding="utf-8")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_over.py").write_text("x = 1\n" * (mod.MAX_LOC + 3), encoding="utf-8")

    def test_report_lists_over_cap_first_party_modules(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._tree(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["check_module_health.py", "--report-debt"])

        assert mod.main() == 0
        out = capsys.readouterr().out
        assert "src/over.py" in out
        assert "src/under.py" not in out
        assert "tests/test_over.py" not in out

    def test_report_is_advisory_and_never_blocks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._tree(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["check_module_health.py", "--report-debt"])

        assert mod.main() == 0
        assert "advisory" in capsys.readouterr().out

    def test_report_says_clean_when_nothing_is_over_cap(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "small.py").write_text("x = 1\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["check_module_health.py", "--report-debt"])

        assert mod.main() == 0
        assert "no first-party module is over" in capsys.readouterr().out

    def test_report_lists_over_cap_module_function_counts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "src").mkdir()
        body = "".join(f"def f{i}(): pass\n" for i in range(mod.MAX_MODULE_FUNCTIONS))
        body += "def _private(): pass\nasync def _async(): pass\n"
        (tmp_path / "src" / "many.py").write_text(body, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["check_module_health.py", "--report-debt"])

        assert mod.main() == 0
        out = capsys.readouterr().out
        assert "src/many.py" in out
        assert f"{mod.MAX_MODULE_FUNCTIONS + 2} module-level functions" in out

    def test_report_measures_package_structure_including_guardrails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sources = {
            "src/teatree/example/first.py": "LOAD = True\n",
            "src/teatree/example/second.py": "def _read():\n    return 'value'\n",
            "src/teatree/example/nested/__init__.py": "",
            "scripts/hooks/guard.py": "def guard():\n    return 0  # noqa: PLR2004\n",
            "hooks/scripts/check.py": "def check():\n    return 0\n",
        }
        for name, body in sources.items():
            file = tmp_path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body, encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        assert mod.main(["--report-debt"]) == 0
        report = capsys.readouterr().out
        assert "src/teatree/example: LOC=3 modules=2 functions=1 suppressions=0" in report
        assert "scripts/hooks: LOC=2 modules=1 functions=1 suppressions=1" in report
        assert "hooks/scripts: LOC=2 modules=1 functions=1 suppressions=0" in report
