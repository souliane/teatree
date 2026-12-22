"""Inside a slot `ruff` is a shim: the checkout's pinned ruff, which writes only files the branch changed."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.agent_sandbox import ruff_shim
from teatree.deploy_layout import BASE_DOCKERFILE, LAUNCHER_DIRECTORY

REPO = Path(__file__).resolve().parents[2]
AGENT_BIN = REPO / LAUNCHER_DIRECTORY
IMAGE_PYTHON = "/opt/factory/venv/bin/python"
TEST_RUFF = shutil.which("ruff", path=str(Path(sys.executable).parent))
UNUSED_IMPORT = "import os\n"
_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *_IDENTITY, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    assert TEST_RUFF, "the test environment carries no ruff to pin the fixture checkout to"
    checkout = tmp_path / "checkout"
    (checkout / "pkg").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text('[tool.ruff]\nfix = true\nlint.select = ["F401"]\n', encoding="utf-8")
    (checkout / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (checkout / "pkg" / "old.py").write_text(UNUSED_IMPORT, encoding="utf-8")
    _git(checkout, "init", "-q", "-b", "main")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "base")
    _git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(checkout, "switch", "-q", "-c", "feature")
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".venv" / "bin" / "ruff").symlink_to(TEST_RUFF)
    monkeypatch.chdir(checkout)
    return checkout


# Stands in for the image's uv: `run` drops its own options and starts the command only when it is the slot's ruff.
FAKE_UV = """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_LOG"
[ "$1" = run ] || exit 0
shift
while [ $# -gt 0 ]; do case "$1" in -*) shift ;; *) break ;; esac; done
case "$1" in */ruff) exec "$@" ;; esac
exit 0
"""


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain")


@pytest.fixture
def slot_env(tmp_path: Path) -> dict[str, str]:
    launchers = tmp_path / "agent-bin"
    launchers.mkdir()
    for name in ("ruff", "uv"):
        launcher = launchers / name
        launcher.write_text((AGENT_BIN / name).read_text(encoding="utf-8").replace(IMAGE_PYTHON, sys.executable))
        launcher.chmod(0o755)
    real_uv = tmp_path / "real-uv"
    real_uv.write_text(FAKE_UV, encoding="utf-8")
    real_uv.chmod(0o755)
    path = f"{launchers}{os.pathsep}{os.environ['PATH']}"
    return {**os.environ, "PATH": path, "FACTORY_AGENT_REAL_UV": str(real_uv), "UV_LOG": str(tmp_path / "uv.log")}


class TestThroughTheSlotsPath:
    @pytest.mark.parametrize("command", [["ruff"], ["uv", "run", "ruff"], ["uv", "run", "--no-sync", "ruff"]])
    def test_a_check_of_a_package_reports_and_leaves_the_tree_untouched(
        self, repo: Path, slot_env: dict[str, str], command: list[str]
    ) -> None:
        done = subprocess.run(
            [*command, "check", "pkg/"], cwd=repo, env=slot_env, capture_output=True, text=True, check=False
        )

        assert done.returncode == 1, done.stderr
        assert "F401" in done.stdout
        assert _status(repo) == ""
        assert (repo / "pkg" / "old.py").read_text(encoding="utf-8") == UNUSED_IMPORT

    @pytest.mark.parametrize(
        "argv", [["sync", "--frozen"], ["run", "pytest", "-q"], ["run", "--with", "ruff", "pytest"]]
    )
    def test_every_other_uv_command_reaches_the_images_uv_unchanged(
        self, repo: Path, slot_env: dict[str, str], argv: list[str]
    ) -> None:
        subprocess.run(["uv", *argv], cwd=repo, env=slot_env, check=True)

        assert Path(slot_env["UV_LOG"]).read_text(encoding="utf-8") == " ".join(argv) + "\n"

    def test_the_uv_wrapper_hands_over_to_the_uv_the_image_installs(self) -> None:
        dockerfile = (REPO / BASE_DOCKERFILE).read_text(encoding="utf-8")

        assert "COPY --from=uv /uv /uvx /usr/local/bin/" in dockerfile
        assert "/usr/local/bin/uv}" in (AGENT_BIN / "uv").read_text(encoding="utf-8")


class TestWhatTheShimLetsRuffWrite:
    def test_a_bare_check_never_writes_whatever_the_repo_config_says(
        self, repo: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = ruff_shim.main(["check", "pkg/"])

        assert status == 1
        assert "F401" in capfd.readouterr().out
        assert _status(repo) == ""
        assert not (repo / ".ruff_cache").exists()

    def test_an_explicit_fix_on_a_file_the_branch_changed_fixes_it(self, repo: Path) -> None:
        (repo / "pkg" / "new.py").write_text(UNUSED_IMPORT, encoding="utf-8")

        status = ruff_shim.main(["check", "--fix", "pkg/new.py"])

        assert status == 0
        assert (repo / "pkg" / "new.py").read_text(encoding="utf-8") == ""

    def test_a_pre_commit_style_fix_of_a_file_committed_on_the_branch_fixes_it(self, repo: Path) -> None:
        (repo / "pkg" / "committed.py").write_text(UNUSED_IMPORT, encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "change")

        status = ruff_shim.main(["check", "--fix", "--", "pkg/committed.py"])

        assert status == 0
        assert (repo / "pkg" / "committed.py").read_text(encoding="utf-8") == ""

    @pytest.mark.parametrize(
        "args",
        [
            ["check", "--fix", "pkg/"],
            ["check", "--fix"],
            ["check", "--add-noqa", "pkg/old.py"],
            ["check", "--no-fix", "--fix", "pkg/new.py", "pkg/old.py"],
            ["format", "pkg/"],
            ["check", "--add-noqa", "--no-fix", "pkg/old.py"],
            ["check", "-o", "pkg/old.py", "pkg/new.py"],
            ["check", "--output-file=pkg/old.py", "pkg/new.py"],
            ["check", "--cache-dir=pkg", "pkg/new.py"],
            ["check", "--watch", "pkg/new.py"],
            ["clean"],
            ["--config", "pyproject.toml", "check", "pkg/new.py"],
            ["check", "--no-fix", "--config=output-file = 'pkg/old.py'", "pkg/new.py"],
            ["check", "--isolated", "--fix", "pkg/new.py"],
            ["-o", "rule", "rule", "F401"],
        ],
        ids=[
            "fix-a-directory",
            "fix-the-whole-tree",
            "add-noqa-unchanged-file",
            "fix-wins-last",
            "format-a-directory",
            "add-noqa-is-not-undone-by-no-fix",
            "output-file-onto-an-unchanged-file",
            "output-file-equals-form",
            "cache-dir",
            "an-option-nobody-listed",
            "a-subcommand-nobody-listed",
            "a-global-option-value-before-the-subcommand",
            "an-inline-config-override",
            "isolated-drops-the-repo-config",
            "a-path-writer-before-a-read-subcommand",
        ],
    )
    def test_a_write_reaching_an_unchanged_file_is_refused_and_writes_nothing(
        self, repo: Path, args: list[str], capfd: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "pkg" / "new.py").write_text(UNUSED_IMPORT, encoding="utf-8")

        status = ruff_shim.main(args)

        assert status == os.EX_USAGE
        assert "t3 teatree run lint" in capfd.readouterr().err
        assert (repo / "pkg" / "old.py").read_text(encoding="utf-8") == UNUSED_IMPORT
        assert (repo / "pkg" / "new.py").read_text(encoding="utf-8") == UNUSED_IMPORT

    @pytest.mark.parametrize(
        "args", [["check", "--fix", "pkg/link.py"], ["check", "--fix", "--", "pkg/new.py", "pkg/link.py"]]
    )
    def test_a_symlinked_target_is_skipped_and_the_unchanged_file_it_points_at_stays_untouched(
        self, repo: Path, args: list[str], capfd: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "pkg" / "new.py").write_text(UNUSED_IMPORT, encoding="utf-8")
        (repo / "pkg" / "link.py").symlink_to(repo / "pkg" / "old.py")

        status = ruff_shim.main(args)

        assert status == 0
        assert "skipping pkg/link.py" in capfd.readouterr().err
        assert (repo / "pkg" / "old.py").read_text(encoding="utf-8") == UNUSED_IMPORT
        assert (repo / "pkg" / "new.py").read_text(encoding="utf-8") == ("" if "pkg/new.py" in args else UNUSED_IMPORT)

    def test_a_changed_file_named_through_a_symlinked_directory_is_fixed(self, repo: Path, tmp_path: Path) -> None:
        (repo / "pkg" / "new.py").write_text(UNUSED_IMPORT, encoding="utf-8")
        (tmp_path / "alias").symlink_to(repo)

        assert ruff_shim.main(["check", "--fix", str(tmp_path / "alias" / "pkg" / "new.py")]) == 0
        assert (repo / "pkg" / "new.py").read_text(encoding="utf-8") == ""

    def test_standard_input_is_a_read_target(self, repo: Path) -> None:
        assert ruff_shim.guarded(["format", "-"], repo) == ["format", "--no-cache", "-"]

    def test_a_ruff_killed_by_a_signal_reports_the_shells_status(self, repo: Path) -> None:
        pinned = repo / ".venv" / "bin" / "ruff"
        pinned.unlink()
        pinned.write_text("#!/bin/sh\nkill -TERM $$\n", encoding="utf-8")
        pinned.chmod(0o755)

        assert ruff_shim.main(["check", "pkg/"]) == 128 + 15

    def test_without_a_resolvable_base_the_uncommitted_files_are_the_changed_set(self, repo: Path) -> None:
        _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        (repo / "pkg" / "new.py").write_text(UNUSED_IMPORT, encoding="utf-8")

        assert ruff_shim.main(["check", "--fix", "pkg/new.py"]) == 0
        assert ruff_shim.main(["check", "--fix", "pkg/old.py"]) == os.EX_USAGE
        assert (repo / "pkg" / "new.py").read_text(encoding="utf-8") == ""
        assert (repo / "pkg" / "old.py").read_text(encoding="utf-8") == UNUSED_IMPORT

    @pytest.mark.parametrize("git_init", [False, True], ids=["no-repository", "a-repository-with-no-commit"])
    def test_outside_a_committed_checkout_nothing_counts_as_changed(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, git_init: bool
    ) -> None:
        loose = tmp_path / "loose"
        (loose / ".venv" / "bin").mkdir(parents=True)
        if git_init:
            _git(loose, "init", "-q", "-b", "main")
        (loose / ".venv" / "bin" / "ruff").symlink_to(repo / ".venv" / "bin" / "ruff")
        (loose / "a.py").write_text(UNUSED_IMPORT, encoding="utf-8")
        monkeypatch.chdir(loose)

        assert ruff_shim.main(["check", "--fix", "a.py"]) == os.EX_USAGE
        assert (loose / "a.py").read_text(encoding="utf-8") == UNUSED_IMPORT

    @pytest.mark.parametrize(
        ("args", "status"),
        [
            (["format", "--check", "pkg/"], 0),
            (["check", "--fix", "--diff", "pkg/old.py"], 1),
            (["version"], 0),
            (["--version"], 0),
            (["-q", "check", "-n", "pkg/old.py"], 1),
            (["rule", "--all"], 0),
        ],
        ids=[
            "format-check",
            "fix-with-diff",
            "version-subcommand",
            "version-flag",
            "valueless-flags-and-own-no-cache",
            "a-read-subcommands-own-options",
        ],
    )
    def test_a_read_runs_and_writes_nothing(self, repo: Path, args: list[str], status: int) -> None:
        assert ruff_shim.main(args) == status
        assert _status(repo) == ""


class TestWhichRuffRuns:
    def test_a_checkout_without_its_pinned_ruff_is_refused_rather_than_served_another_one(
        self, repo: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (repo / ".venv" / "bin" / "ruff").unlink()

        status = ruff_shim.main(["check", "pkg/"])

        assert status == os.EX_USAGE
        assert "uv sync" in capfd.readouterr().err

    def test_a_subdirectory_resolves_the_checkouts_pinned_ruff(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(repo / "pkg")

        assert ruff_shim.main(["check", "old.py"]) == 1
        assert "F401" in capfd.readouterr().out
        assert _status(repo) == ""
