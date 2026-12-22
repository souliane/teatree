"""Anti-relaxation prek-hook end-to-end (§17.6.1/§17.6.2).

Drives the real hook ``main()`` against a real git repo under ``tmp_path`` with
a genuinely-staged diff, so the block/allow/never-lockout paths are proven on
the actual ``git diff --cached`` surface the hook reads — not a mocked diff.
"""

import subprocess
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command

from scripts.hooks.check_gate_relaxation import main


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)  # noqa: S607 — git resolved from PATH in test


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real git repo with one committed baseline file, cwd set into it."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "m.py")
    _git(tmp_path, "commit", "-qm", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _stage(repo: Path, name: str, content: str) -> None:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", name)


def test_staged_relaxation_blocks(repo: Path) -> None:
    _stage(repo, "m.py", "x = 1\ny = bad()  # noqa\n")
    assert main() == 1


def test_clean_staged_change_passes(repo: Path) -> None:
    _stage(repo, "m.py", "x = 1\ny = 2\n")
    assert main() == 0


def test_nothing_staged_passes(repo: Path) -> None:
    assert main() == 0


def test_allow_env_marker_lets_relaxation_through(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(repo, "m.py", "x = 1\ny = bad()  # noqa\n")
    monkeypatch.setenv("ALLOW_GATE_RELAX", "reviewed with maintainer, vendored quirk")
    assert main() == 0


def test_empty_allow_marker_does_not_bypass(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(repo, "m.py", "x = 1\ny = bad()  # noqa\n")
    monkeypatch.setenv("ALLOW_GATE_RELAX", "   ")
    assert main() == 1


def test_warn_only_test_vacuity_does_not_block(repo: Path) -> None:
    _stage(repo, "tests/test_x.py", "def test_it():\n    compute()\n")
    assert main() == 0


def test_scan_error_fails_open(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(repo, "m.py", "x = 1\ny = bad()  # noqa\n")

    def _boom(_diff: str) -> list[object]:
        msg = "scan engine crashed"
        raise RuntimeError(msg)

    monkeypatch.setattr("scripts.hooks.check_gate_relaxation.scan_relaxation", _boom)
    assert main() == 0


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestDbKillSwitch:
    def test_db_kill_switch_disables_gate(self, repo: Path) -> None:
        # `t3 config_setting set gate_relaxation_gate_enabled false` is a DB write; the
        # hook must honour it via the canonical DB-first resolver. RED before the fix:
        # the old hook read the kill-switch from the legacy file tier RAW, so the DB row was
        # ignored and the un-justified `# noqa` still blocked (main() stayed 1).
        _stage(repo, "m.py", "x = 1\ny = bad()  # noqa\n")
        assert main() == 1  # enabled by default -> the relaxation blocks
        call_command("config_setting", "set", "gate_relaxation_gate_enabled", "false", stdout=StringIO())
        assert main() == 0  # the DB kill-switch now actuates the hook


_IGNORE_OLD = 'lint.per-file-ignores."src/old/*.py" = [ "C901" ]\n'
_IGNORE_NEW = 'lint.per-file-ignores."src/new/*.py" = [ "C901" ]\n'


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def _move_old_directory(repo: Path, *, existing_in_new: bool, moved: int) -> None:
    """Commit ``src/old`` (4 files) and a config ignoring it, then stage a move of *moved* files into ``src/new``."""
    for index in range(4):
        _stage(repo, f"src/old/f{index}.py", f"value_{index} = {index}\n" * (index + 3))
    if existing_in_new:
        _stage(repo, "src/new/kept.py", "kept = True\n")
    _stage(repo, "pyproject.toml", _IGNORE_OLD)
    _commit_all(repo, "tree")
    for index in range(moved):
        (repo / "src/new").mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", f"src/old/f{index}.py", f"src/new/f{index}.py")
    _stage(repo, "pyproject.toml", _IGNORE_NEW)


def test_directory_moved_whole_into_an_empty_destination_keeps_its_ignore(repo: Path) -> None:
    _move_old_directory(repo, existing_in_new=False, moved=4)
    assert main() == 0


def test_ignore_relocated_onto_a_destination_that_already_held_files_blocks(repo: Path) -> None:
    _move_old_directory(repo, existing_in_new=True, moved=4)
    assert main() == 1


def test_ignore_relocated_when_most_of_the_source_directory_stayed_behind_blocks(repo: Path) -> None:
    _move_old_directory(repo, existing_in_new=False, moved=1)
    assert main() == 1


_TACH_BASE = 'exclude = [\n  "**/tests",\n]\n'
_REASON = "a second test source root, excluded like tests"


def _stage_tach_exclude(repo: Path, added: str) -> None:
    _stage(repo, "tach.toml", _TACH_BASE)
    _commit_all(repo, "tach")
    _stage(repo, "tach.toml", f'exclude = [\n  "**/tests",\n{added}]\n')


@pytest.mark.parametrize(
    ("path", "base", "relaxed"),
    [
        (
            "tach.toml",
            _TACH_BASE,
            f'exclude = [\n  "**/tests",\n  "**/more",  # gate-relax[tach_exclude_added]: {_REASON}\n]\n',
        ),
        (
            "pyproject.toml",
            "fail_under = 93\n",
            f"fail_under = 90  # gate-relax[coverage_floor_lowered]: {_REASON}\n",
        ),
        (
            "m.py",
            "x = 0\n",
            f"def wide(a, b, c, d, e, f):  # noqa: PLR0913  # gate-relax[complexity_suppression]: {_REASON}\n",
        ),
    ],
)
def test_a_relaxation_allowed_on_its_own_line_passes_and_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], path: str, base: str, relaxed: str
) -> None:
    _stage(repo, path, base)
    _commit_all(repo, "base")
    _stage(repo, path, relaxed)

    assert main() == 0
    assert _REASON in capsys.readouterr().out


@pytest.mark.parametrize(
    "added",
    [
        pytest.param(f'  # gate-relax[tach_exclude_added]: {_REASON}\n  "**/more",\n', id="marker-on-the-line-above"),
        pytest.param(f'  "**/more",  # gate-relax[tach_utility_added]: {_REASON}\n', id="another-kind"),
        pytest.param('  "**/more",  # gate-relax[tach_exclude_added]: ok\n', id="no-real-reason"),
        pytest.param('  "**/more",  # gate-relax[tach_exclude_added]:\n', id="empty-reason"),
        pytest.param(f'  "**/more # gate-relax[tach_exclude_added]: {_REASON}",\n', id="inside-a-string"),
    ],
)
def test_a_marker_that_is_not_bound_to_the_relaxed_line_blocks(repo: Path, added: str) -> None:
    _stage_tach_exclude(repo, added)
    assert main() == 1


def test_a_marker_in_an_ini_config_blocks_because_its_parser_would_read_the_comment_as_the_value(repo: Path) -> None:
    _stage(repo, ".coveragerc", "[report]\nfail_under = 93\n")
    _commit_all(repo, "base")
    _stage(repo, ".coveragerc", f"[report]\nfail_under = 90  # gate-relax[coverage_floor_lowered]: {_REASON}\n")

    assert main() == 1


def test_an_allowed_line_does_not_cover_a_second_relaxation_in_the_same_diff(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stage_tach_exclude(repo, f'  "**/more",  # gate-relax[tach_exclude_added]: {_REASON}\n  "**/other",\n')

    assert main() == 1
    blocked = capsys.readouterr().out.split("BLOCKED", 1)[1]
    assert '"**/other",' in blocked
    assert '"**/more",' not in blocked
