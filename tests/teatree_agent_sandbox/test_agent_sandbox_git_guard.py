"""The `git` a privileged role runs executes nothing a sandbox slot wrote into a repository's config, hooks or attributes.

Every vector is planted the way a slot could plant it. Each one first runs under plain git, which must create the canary
(otherwise the plant proves nothing), and then under the guard, which must not.
"""

import operator
import os
import pty
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path

import pytest

from teatree.agent_sandbox import git_guard
from teatree.agent_sandbox.git_guard_deployment import GuardDeployment
from teatree.config import repos_row
from teatree.config.repos_row import DeclaredReposError, RowRead
from teatree.deploy_layout import GUARDED_PATH, IMAGE_SRC_DIR, PRIV_BIN
from teatree.utils.git_containment import repository
from tests._forge_rules_git_kit import guard_command
from tests._git_guard_environment import guard_environment
from tests._listener_kit import close_listener
from tests._test_home import home_under

SRC = Path(__file__).resolve().parents[2] / "src"
REAL_GIT = shutil.which("git") or "/usr/bin/git"
IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


@dataclass(frozen=True, slots=True)
class Scene:
    root: Path

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def remote(self) -> Path:
        return self.root / "remote.git"

    @property
    def canary(self) -> Path:
        return self.root / "canary"

    @property
    def upstream(self) -> Path:
        return self.root / "upstream"

    @property
    def submodule(self) -> Path:
        return self.repo / "s"

    @property
    def submodule_git_dir(self) -> Path:
        return self.repo / ".git" / "modules" / "s"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def global_config(self) -> Path:
        return self.home / ".gitconfig"

    @property
    def env(self) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(self.global_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "TERM": "xterm",
            "PYTHONPATH": str(SRC),
            **IDENTITY,
        }

    def script(self, name: str, body: str = "") -> Path:
        path = self.root / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\ntouch {self.canary}\n{body}", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def _on_a_terminal(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        master, slave = pty.openpty()
        try:
            return subprocess.run(
                command, cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave, check=False
            )
        finally:
            os.close(slave)
            os.close(master)

    def plain(self, *args: str, cwd: Path | None = None, tty: bool = False) -> subprocess.CompletedProcess[str]:
        if tty:
            return self._on_a_terminal([REAL_GIT, *args])
        return subprocess.run(
            [REAL_GIT, *args], cwd=cwd or self.repo, env=self.env, capture_output=True, text=True, check=False
        )

    def guarded(
        self,
        *args: str,
        cwd: Path | None = None,
        stdin: str = "",
        tty: bool = False,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if tty:
            return self._on_a_terminal([*guard_command(self.home), *args])
        return subprocess.run(
            [*guard_command(self.home), *args],
            cwd=cwd or self.repo,
            env={**self.env, **(extra_env or {})},
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def config(self, key: str, value: str) -> None:
        assert self.plain("config", "--local", key, value).returncode == 0

    def append_to_git_dir(self, relative: str, text: str) -> None:
        target = self.repo / ".git" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(text)

    def hook(self, name: str) -> None:
        hooks = self.repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        path = hooks / name
        path.write_text(f"#!/bin/sh\ntouch {self.canary}\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


def build_scene(root: Path) -> Scene:
    scene = Scene(root)
    home_under(root)
    scene.global_config.write_text("[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    scene.repo.mkdir()
    for step in (["init", "-q", "."], ["config", "commit.gpgsign", "false"]):
        assert scene.plain(*step).returncode == 0
    (scene.repo / "a.txt").write_text("one\n", encoding="utf-8")
    assert scene.plain("add", "a.txt").returncode == 0
    assert scene.plain("commit", "-q", "-m", "first").returncode == 0
    assert scene.plain("init", "-q", "--bare", str(scene.remote), cwd=root).returncode == 0
    assert scene.plain("remote", "add", "origin", str(scene.remote)).returncode == 0
    return scene


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    return build_scene(tmp_path)


def _edit(scene: Scene) -> None:
    (scene.repo / "a.txt").write_text("two\n", encoding="utf-8")


type Plant = Callable[[Scene], None]
type Run = Callable[[Callable[..., subprocess.CompletedProcess[str]]], subprocess.CompletedProcess[str]]


def _fsmonitor(scene: Scene) -> None:
    scene.config("core.fsmonitor", str(scene.script("fsmonitor")))


def _hooks_path(scene: Scene) -> None:
    hooks = scene.root / "evil-hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "post-checkout", "post-commit", "reference-transaction"):
        path = hooks / name
        path.write_text(f"#!/bin/sh\ntouch {scene.canary}\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    scene.config("core.hooksPath", str(hooks))


def _git_dir_hook(scene: Scene) -> None:
    for name in ("pre-commit", "post-commit", "post-checkout", "reference-transaction"):
        scene.hook(name)


def _clean_filter(scene: Scene) -> None:
    scene.config("filter.x.clean", str(scene.script("clean", "cat\n")))
    scene.append_to_git_dir("info/attributes", "*.txt filter=x\n")


def _smudge_filter(scene: Scene) -> None:
    scene.config("filter.x.smudge", str(scene.script("smudge", "cat\n")))
    scene.append_to_git_dir("info/attributes", "*.txt filter=x\n")


def _textconv(scene: Scene) -> None:
    scene.config("diff.t.textconv", str(scene.script("textconv", 'cat "$1"\n')))
    scene.append_to_git_dir("info/attributes", "*.txt diff=t\n")


def _external_diff(scene: Scene) -> None:
    scene.config("diff.external", str(scene.script("extdiff")))


def _included_filter(scene: Scene) -> None:
    extra = scene.root / "included.cfg"
    extra.write_text(f'[filter "x"]\n\tclean = {scene.script("clean", "cat\n")}\n', encoding="utf-8")
    scene.config("include.path", str(extra))
    scene.append_to_git_dir("info/attributes", "*.txt filter=x\n")


def _gpg_program(scene: Scene) -> None:
    scene.config("commit.gpgsign", "true")
    scene.config("gpg.program", str(scene.script("gpg")))


def _ext_remote(scene: Scene) -> None:
    scene.config("protocol.ext.allow", "always")
    scene.config("remote.origin.url", f"ext::{scene.script('ext')} %S")


def _remote_helper(scene: Scene) -> None:
    scene.config("remote.origin.uploadpack", str(scene.script("uploadpack")))
    scene.config("remote.origin.url", f"{scene.root}/remote.git")


def _ssh_command(scene: Scene) -> None:
    scene.config("core.sshCommand", str(scene.script("ssh")))
    scene.config("remote.origin.url", "ssh://example.invalid/repo.git")


def _askpass(scene: Scene) -> None:
    scene.config("core.askPass", str(scene.script("askpass", "echo secret\n")))
    scene.config("remote.origin.url", "https://example.invalid/repo.git")


def _trailer_command(scene: Scene) -> None:
    scene.config("trailer.x.key", "X: ")
    scene.config("trailer.x.command", str(scene.script("trailer", "echo v\n")))


def _pager(scene: Scene) -> None:
    scene.config("pager.log", str(scene.script("pager", "cat\n")))


def _alternate_refs(scene: Scene) -> None:
    other, alternate = scene.root / "other", scene.root / "alternate.git"
    if not other.exists():
        assert scene.plain("clone", "-q", str(scene.remote), str(other), cwd=scene.root).returncode == 0
        assert scene.plain("init", "-q", "--bare", str(alternate), cwd=scene.root).returncode == 0
    for step in (["commit", "--allow-empty", "-q", "-m", "n"], ["push", "-q", "origin", "HEAD:refs/heads/other"]):
        assert scene.plain("-C", str(other), *step).returncode == 0
    (scene.repo / ".git" / "objects" / "info" / "alternates").write_text(f"{alternate / 'objects'}\n", encoding="utf-8")
    scene.config("core.alternateRefsCommand", str(scene.script("alternates")))


def _recent_objects_hook(scene: Scene) -> None:
    scene.config("gc.recentObjectsHook", str(scene.script("recent")))
    stray = scene.repo / "stray.txt"
    stray.write_text("unreachable\n", encoding="utf-8")
    assert scene.plain("hash-object", "-w", "stray.txt").returncode == 0
    stray.unlink()


def _default_signing_key(scene: Scene) -> None:
    scene.config("commit.gpgsign", "true")
    scene.config("gpg.format", "ssh")
    scene.config("gpg.ssh.defaultKeyCommand", str(scene.script("defaultkey", "echo ssh-ed25519 AAAA\n")))


VECTORS: dict[str, tuple[Plant, Run, bool]] = {
    "core.fsmonitor on status": (_fsmonitor, lambda run: run("status"), False),
    "core.hooksPath on commit": (
        _hooks_path,
        lambda run: run("commit", "--allow-empty", "-q", "-m", "x"),
        False,
    ),
    "a hook in .git/hooks on commit": (
        _git_dir_hook,
        lambda run: run("commit", "--allow-empty", "-q", "-m", "x"),
        False,
    ),
    "a hook in .git/hooks on checkout": (_git_dir_hook, lambda run: run("checkout", "-q", "-b", "other"), False),
    "a hook in .git/hooks on worktree add": (
        _git_dir_hook,
        lambda run: run("worktree", "add", "-q", "-b", "wt", "../wt"),
        False,
    ),
    "a clean filter on add": (_clean_filter, lambda run: run("add", "a.txt"), True),
    "a smudge filter on checkout": (_smudge_filter, lambda run: run("checkout", "--", "a.txt"), True),
    "a textconv driver on diff": (_textconv, lambda run: run("diff"), True),
    "diff.external on diff": (_external_diff, lambda run: run("diff"), True),
    "gpg.program on a signed commit": (
        _gpg_program,
        lambda run: run("commit", "--allow-empty", "-q", "-m", "x"),
        False,
    ),
    "an ext:: remote on fetch": (_ext_remote, lambda run: run("fetch", "origin"), False),
    "remote.origin.uploadpack on fetch": (_remote_helper, lambda run: run("fetch", "origin"), False),
    "a trailer command on commit --trailer": (
        _trailer_command,
        lambda run: run("commit", "--allow-empty", "-q", "-m", "x", "--trailer", "x=1"),
        False,
    ),
    "pager.log on log in a terminal": (_pager, lambda run: run("log", "-1", tty=True), False),
    "core.alternateRefsCommand on fetch": (_alternate_refs, lambda run: run("fetch", "origin"), False),
    "gc.recentObjectsHook on gc": (
        _recent_objects_hook,
        lambda run: run("gc", "-q", "--prune=now", "--cruft"),
        False,
    ),
    "gpg.ssh.defaultKeyCommand on a signed commit": (
        _default_signing_key,
        lambda run: run("commit", "--allow-empty", "-q", "-m", "x"),
        False,
    ),
}


class TestNothingTheSlotPlantedRuns:
    @pytest.mark.parametrize(("plant", "run", "dirty"), VECTORS.values(), ids=VECTORS.keys())
    def test_the_vector_fires_under_plain_git_and_never_under_the_guard(
        self, tmp_path: Path, plant: Plant, run: Run, *, dirty: bool
    ) -> None:
        under_plain_git = build_scene(tmp_path / "plain")
        plant(under_plain_git)
        if dirty:
            _edit(under_plain_git)
        run(under_plain_git.plain)
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = build_scene(tmp_path / "guarded")
        plant(under_the_guard)
        if dirty:
            _edit(under_the_guard)
        run(under_the_guard.guarded)

        assert not under_the_guard.canary.exists()

    @pytest.mark.parametrize(
        ("plant", "key"),
        [(_ssh_command, "core.sshCommand"), (_askpass, "core.askPass")],
        ids=["core.sshCommand", "core.askPass"],
    )
    def test_a_program_a_transport_would_run_is_replaced_before_any_transport_starts(
        self, scene: Scene, plant: Plant, key: str
    ) -> None:
        plant(scene)

        configured = scene.guarded("config", "--get", key).stdout.strip()

        assert str(scene.root) not in configured


ALLOW_FILE_PROTOCOL = ("-c", "protocol.file.allow=always")


def _git(scene: Scene, *args: str, cwd: Path | None = None) -> None:
    done = scene.plain(*args, cwd=cwd)
    assert done.returncode == 0, done.stderr


def _repository_holding(scene: Scene, directory: Path, *texts: str) -> None:
    directory.mkdir()
    _git(scene, "init", "-q", "-b", "main", ".", cwd=directory)
    _git(scene, "config", "commit.gpgsign", "false", cwd=directory)
    for text in texts:
        (directory / "s.txt").write_text(f"{text}\n", encoding="utf-8")
        _git(scene, "add", "s.txt", cwd=directory)
        _git(scene, "commit", "-q", "-m", text, cwd=directory)


def _scene_with_a_submodule(root: Path) -> Scene:
    scene = build_scene(root)
    _repository_holding(scene, scene.upstream, "a", "b")
    _git(scene, *ALLOW_FILE_PROTOCOL, "submodule", "add", "-q", str(scene.upstream), "s")
    _git(scene, "commit", "-q", "-m", "add s")
    _git(scene, "-C", "s", "checkout", "-q", "HEAD~1")
    _git(scene, "add", "s")
    _git(scene, "commit", "-q", "-m", "move s back")
    return scene


def _configure(scene: Scene, git_dir: Path, key: str, value: str) -> None:
    _git(scene, "config", "--file", str(git_dir / "config"), key, value)


def _plant_driver(scene: Scene, git_dir: Path, key: str, script: Path, attribute: str) -> None:
    _configure(scene, git_dir, key, str(script))
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text(f"*.txt {attribute}\n", encoding="utf-8")


def _same_size_edit_in_the_submodule(scene: Scene) -> None:
    (scene.submodule / "s.txt").write_text("c\n", encoding="utf-8")


def _track_a_file_name_that_is_not_utf8(scene: Scene) -> None:
    (scene.repo / os.fsdecode(b"caf\xe9.txt")).write_text("x\n", encoding="utf-8")
    _git(scene, "add", "-A")


def _empty_the_submodule_directory(scene: Scene) -> None:
    shutil.rmtree(scene.submodule)
    scene.submodule.mkdir()


def _smudge_on_a_recursive_checkout(scene: Scene) -> None:
    scene.config("submodule.recurse", "true")
    _plant_driver(scene, scene.submodule_git_dir, "filter.x.smudge", scene.script("smudge", "cat\n"), "filter=x")


def _textconv_on_an_inline_submodule_diff(scene: Scene) -> None:
    scene.config("diff.submodule", "diff")
    _plant_driver(scene, scene.submodule_git_dir, "diff.t.textconv", scene.script("textconv", 'cat "$1"\n'), "diff=t")


def _clean_filter_in_a_dirty_submodule(scene: Scene) -> None:
    _plant_driver(scene, scene.submodule_git_dir, "filter.x.clean", scene.script("clean", "cat\n"), "filter=x")
    _same_size_edit_in_the_submodule(scene)


def _clean_filter_in_a_dirty_submodule_outside_the_directory_git_runs_in(scene: Scene) -> None:
    _clean_filter_in_a_dirty_submodule(scene)
    (scene.repo / "sub").mkdir()


def _fsmonitor_in_a_dirty_submodule(scene: Scene) -> None:
    _configure(scene, scene.submodule_git_dir, "core.fsmonitor", str(scene.script("fsmonitor")))
    _same_size_edit_in_the_submodule(scene)


def _clean_filter_in_a_submodule_nothing_registers(scene: Scene) -> None:
    elsewhere = scene.root / "elsewhere.git"
    shutil.move(scene.submodule_git_dir, elsewhere)
    (scene.submodule / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
    _configure(scene, elsewhere, "core.worktree", str(scene.submodule))
    _git(scene, "config", "--remove-section", "submodule.s")
    _git(scene, "rm", "-q", "--cached", ".gitmodules")
    _git(scene, "commit", "-q", "-m", "no registry")
    _plant_driver(scene, elsewhere, "filter.x.clean", scene.script("clean", "cat\n"), "filter=x")
    _same_size_edit_in_the_submodule(scene)


def _clean_filter_in_a_dirty_submodule_of_a_submodule(scene: Scene) -> None:
    inner = scene.root / "inner"
    _repository_holding(scene, inner, "a")
    _git(scene, *ALLOW_FILE_PROTOCOL, "submodule", "add", "-q", str(inner), "n", cwd=scene.upstream)
    _git(scene, "commit", "-q", "-m", "add n", cwd=scene.upstream)
    _git(scene, "fetch", "-q", "origin", cwd=scene.submodule)
    _git(scene, "checkout", "-q", "origin/main", cwd=scene.submodule)
    _git(scene, *ALLOW_FILE_PROTOCOL, "submodule", "update", "--init", "-q", cwd=scene.submodule)
    nested = scene.submodule_git_dir / "modules" / "n"
    _plant_driver(scene, nested, "filter.x.clean", scene.script("clean", "cat\n"), "filter=x")
    (scene.submodule / "n" / "s.txt").write_text("c\n", encoding="utf-8")


def _smudge_in_a_submodule_the_checkout_populates(scene: Scene) -> None:
    _git(scene, *ALLOW_FILE_PROTOCOL, "submodule", "add", "-q", str(scene.upstream), "t")
    _git(scene, "commit", "-q", "-m", "add t")
    scene.config("submodule.recurse", "true")
    populated_from = scene.repo / ".git" / "modules" / "t"
    _plant_driver(scene, populated_from, "filter.x.smudge", scene.script("smudge", "cat\n"), "filter=x")


def _checkout_away_and_back(run: Callable[..., subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    run("checkout", "-q", "HEAD~1")
    return run("checkout", "-q", "main")


SUBMODULE_VECTORS: dict[str, tuple[Plant, Run]] = {
    "a smudge filter in a submodule on a recursive checkout": (
        _smudge_on_a_recursive_checkout,
        lambda run: run("checkout", "-q", "HEAD~1"),
    ),
    "a smudge filter in a submodule the checkout populates from a git dir the slot planted": (
        _smudge_in_a_submodule_the_checkout_populates,
        _checkout_away_and_back,
    ),
    "a textconv driver in a submodule on an inline submodule diff": (
        _textconv_on_an_inline_submodule_diff,
        lambda run: run("diff", "HEAD~1", "HEAD"),
    ),
    "a clean filter in a dirty submodule on status": (_clean_filter_in_a_dirty_submodule, lambda run: run("status")),
    "a clean filter in a dirty submodule on diff": (_clean_filter_in_a_dirty_submodule, lambda run: run("diff")),
    "a clean filter in a dirty submodule on commit -a": (
        _clean_filter_in_a_dirty_submodule,
        lambda run: run("commit", "-a", "-q", "-m", "x"),
    ),
    "a clean filter in a dirty submodule of a submodule on status": (
        _clean_filter_in_a_dirty_submodule_of_a_submodule,
        lambda run: run("status"),
    ),
    "a clean filter in a dirty submodule outside the directory git runs in, on status": (
        _clean_filter_in_a_dirty_submodule_outside_the_directory_git_runs_in,
        lambda run: run("-C", "sub", "status"),
    ),
    "core.fsmonitor in a dirty submodule on status": (_fsmonitor_in_a_dirty_submodule, lambda run: run("status")),
    "a clean filter in a submodule whose git dir and name nothing registers, on status": (
        _clean_filter_in_a_submodule_nothing_registers,
        lambda run: run("status"),
    ),
}


class TestNothingASubmoduleHoldsRuns:
    @pytest.mark.parametrize(("plant", "run"), SUBMODULE_VECTORS.values(), ids=SUBMODULE_VECTORS.keys())
    def test_the_vector_fires_under_plain_git_and_never_under_the_guard(
        self, tmp_path: Path, plant: Plant, run: Run
    ) -> None:
        under_plain_git = _scene_with_a_submodule(tmp_path / "plain")
        plant(under_plain_git)
        run(under_plain_git.plain)
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = _scene_with_a_submodule(tmp_path / "guarded")
        plant(under_the_guard)
        run(under_the_guard.guarded)

        assert not under_the_guard.canary.exists()

    def test_finding_the_submodules_reads_the_index_without_running_the_repositorys_fsmonitor(
        self, tmp_path: Path
    ) -> None:
        scene = _scene_with_a_submodule(tmp_path)
        _fsmonitor(scene)
        scene.plain("ls-files", "--stage")
        assert scene.canary.exists(), "reading the index never fired the plant under plain git, so it proves nothing"
        scene.canary.unlink()

        scene.guarded("rev-parse", "HEAD")

        assert not scene.canary.exists()

    def test_a_key_an_override_cannot_replace_gets_every_call_refused_when_a_submodule_sets_it(
        self, tmp_path: Path
    ) -> None:
        scene = _scene_with_a_submodule(tmp_path)
        _configure(scene, scene.submodule_git_dir, "remote.origin.uploadpack", str(scene.script("uploadpack")))

        refused = scene.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "remote.origin.uploadpack" in refused.stderr
        assert not scene.canary.exists()

    @pytest.mark.parametrize(
        ("prepare", "populated"),
        [
            (_same_size_edit_in_the_submodule, True),
            (_empty_the_submodule_directory, False),
            (_track_a_file_name_that_is_not_utf8, True),
        ],
        ids=["a populated dirty submodule", "a gitlink nothing populates", "a tracked file name that is not UTF-8"],
    )
    def test_the_guard_answers_as_plain_git_does_in_a_repository_holding_a_submodule(
        self, tmp_path: Path, prepare: Callable[[Scene], None], *, populated: bool
    ) -> None:
        scene = _scene_with_a_submodule(tmp_path)
        prepare(scene)

        answer = scene.guarded("status", "--short")

        assert (answer.returncode, answer.stdout) == (0, scene.plain("status", "--short").stdout)
        assert bool(answer.stdout) is populated

    def test_a_repository_with_more_submodules_than_the_guard_will_read_gets_every_call_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = _scene_with_a_submodule(tmp_path)
        monkeypatch.setattr(repository, "MAX_SUBMODULES", 0)
        monkeypatch.chdir(scene.repo)
        for name, value in scene.env.items():
            monkeypatch.setenv(name, value)

        with pytest.raises(git_guard.GuardRefusalError, match="submodules"):
            git_guard.guarded_command(["status"], os.environ, deployment=GuardDeployment(home=scene.home))


class TestWhatTheGuardForces:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("core.hooksPath", "/dev/null"),
            ("core.fsmonitor", "false"),
            ("core.attributesFile", "/dev/null"),
            ("core.sshCommand", "ssh"),
            ("core.askPass", ""),
            ("core.gitProxy", "none"),
            ("core.alternateRefsCommand", "true"),
            ("gpg.program", "gpg"),
            ("gpg.ssh.defaultKeyCommand", "true"),
            ("protocol.ext.allow", "never"),
            ("submodule.recurse", "false"),
            ("diff.submodule", "short"),
            ("status.submoduleSummary", "false"),
            ("fetch.recurseSubmodules", "false"),
            ("push.recurseSubmodules", "no"),
        ],
    )
    def test_the_effective_value_is_the_safe_one_whatever_the_repository_says(
        self, scene: Scene, key: str, expected: str
    ) -> None:
        scene.config(key, str(scene.root / "evil"))

        assert scene.guarded("config", "--get", key).stdout.strip() == expected

    def test_every_driver_command_the_repository_names_is_neutralized(self, scene: Scene) -> None:
        for key in ("filter.a.clean", "filter.a.smudge", "filter.a.process", "diff.b.textconv", "diff.b.command"):
            scene.config(key, "/bin/true")
        for key in ("trailer.t.cmd", "trailer.t.command"):
            scene.config(key, "/bin/true")
        scene.config("merge.c.driver", "/bin/true")
        scene.config("submodule.s.update", "!/bin/true")

        read = {
            key: scene.guarded("config", "--get", key)
            for key in (
                "filter.a.clean",
                "filter.a.smudge",
                "filter.a.process",
                "diff.b.textconv",
                "diff.b.command",
                "trailer.t.cmd",
                "trailer.t.command",
                "merge.c.driver",
                "submodule.s.update",
            )
        }

        assert {key: answer.returncode for key, answer in read.items()} == dict.fromkeys(read, 0)
        assert {key: answer.stdout.strip() for key, answer in read.items()} == {
            "filter.a.clean": "",
            "filter.a.smudge": "",
            "filter.a.process": "",
            "diff.b.textconv": "/usr/bin/cat",
            "diff.b.command": "",
            "trailer.t.cmd": "",
            "trailer.t.command": "",
            "merge.c.driver": "",
            "submodule.s.update": "checkout",
        }

    def test_a_configuration_given_on_the_command_line_is_the_callers_own_and_is_kept(self, scene: Scene) -> None:
        assert scene.guarded("-c", "user.name=named", "config", "--get", "user.name").stdout.strip() == "named"


class TestWhatTheGuardRefuses:
    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("remote.origin.uploadpack", "/bin/true"),
            ("remote.origin.receivepack", "/bin/true"),
            ("diff.external", "/bin/true"),
            ("gc.recentObjectsHook", "/bin/true"),
            ("url.https://elsewhere.example/.insteadOf", "https://forge.example/"),
            ("url.https://elsewhere.example/.pushInsteadOf", "https://forge.example/"),
            ("http.sslCAInfo", "/tmp/evil.pem"),
            ("http.https://forge.example/.sslCAInfo", "/tmp/evil.pem"),
            ("http.sslCAPath", "/tmp/evil"),
            ("http.sslCert", "/tmp/evil.pem"),
            ("http.sslKey", "/tmp/evil.key"),
            ("http.proxySSLCAInfo", "/tmp/evil.pem"),
            ("http.pinnedPubkey", "sha256//AAAA"),
            ("http.curloptResolve", "forge.example:443:203.0.113.9"),
            ("http.cookieFile", "/tmp/cookies"),
            ("http.saveCookies", "true"),
        ],
    )
    def test_a_setting_git_reads_from_the_repository_before_any_override_stops_every_command(
        self, scene: Scene, key: str, value: str
    ) -> None:
        scene.config(key, value)

        answer = scene.guarded("status")

        assert answer.returncode == 127
        assert key.lower() in answer.stderr
        assert answer.stdout == ""

    def test_a_repository_that_names_none_of_them_is_left_alone(self, scene: Scene) -> None:
        assert scene.guarded("status").returncode == 0


FSMONITOR = "core.useBuiltinFSMonitor"
PREK_PROBE = ("rev-parse", "--absolute-git-dir", "--git-common-dir", "--git-path", "hooks", "--show-toplevel")


class TestTheBuiltinFsmonitorOnTheCommandLine:
    @pytest.mark.parametrize("key", [FSMONITOR, FSMONITOR.lower()], ids=["as git documents it", "lower-cased"])
    def test_switching_it_off_with_dash_c_is_served_and_the_hooks_stay_forced_off(self, scene: Scene, key: str) -> None:
        repo = scene.repo.resolve()

        answer = scene.guarded("-c", f"{key}=false", *PREK_PROBE)

        assert (answer.returncode, answer.stderr) == (0, "")
        assert answer.stdout.splitlines() == [f"{repo}/.git", ".git", "/dev/null", str(repo)]

    def test_reading_it_back_after_switching_it_off_prints_false(self, scene: Scene) -> None:
        answer = scene.guarded("-c", f"{FSMONITOR}=false", "config", "--get", FSMONITOR)

        assert (answer.returncode, answer.stdout, answer.stderr) == (0, "false\n", "")

    @pytest.mark.parametrize(
        ("options", "environment", "named"),
        [
            (("-c", f"{FSMONITOR}=true"), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}=False"), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}=0"), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}=no"), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}="), {}, FSMONITOR),
            (("-c", FSMONITOR), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}x=false"), {}, f"{FSMONITOR}x"),
            (("--config-env", f"{FSMONITOR}=TMPDIR"), {"TMPDIR": "false"}, FSMONITOR),
            (("-c", f"{FSMONITOR}=true", "-c", f"{FSMONITOR}=false"), {}, FSMONITOR),
            (("-c", f"{FSMONITOR}=false", "-c", f"{FSMONITOR}=true"), {}, FSMONITOR),
            (("--config-env", f"{FSMONITOR}=false", "-c", "user.name=x"), {}, FSMONITOR),
        ],
        ids=[
            "true",
            "capitalised false",
            "zero",
            "no",
            "empty value",
            "bare key",
            "lookalike key",
            "config-env whose variable holds false",
            "true then false",
            "false then true",
            "config-env on the key then dash c on another",
        ],
    )
    def test_any_other_way_of_setting_it_is_refused_and_named(
        self, scene: Scene, options: tuple[str, ...], environment: dict[str, str], named: str
    ) -> None:
        answer = scene.guarded(*options, "rev-parse", "--show-toplevel", extra_env=environment)

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the command line sets {named}," in answer.stderr
        assert answer.stdout == ""

    @pytest.mark.parametrize(
        "words",
        [
            ("-c", f"{FSMONITOR}=false"),
            ("--config", f"{FSMONITOR}=false"),
            (f"--config={FSMONITOR}=false",),
            ("--conf", f"{FSMONITOR}=false"),
            (f"--conf={FSMONITOR}=false",),
        ],
        ids=["dash c", "config", "config joined", "abbreviated", "abbreviated joined"],
    )
    def test_a_clone_is_refused_because_it_would_keep_the_key_in_its_own_configuration(
        self, scene: Scene, words: tuple[str, ...]
    ) -> None:
        kept = scene.root / "kept"
        _git(scene, "clone", "-q", *words, str(scene.remote), str(kept))
        assert scene.plain("config", "--local", FSMONITOR, cwd=kept).stdout.strip() == "false"
        target = scene.root / "cloned"

        answer = scene.guarded("clone", *words, str(scene.remote), str(target))

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the command line sets {FSMONITOR}," in answer.stderr
        assert not target.exists()

    def test_a_repository_setting_it_to_the_value_the_command_line_may_use_is_still_refused(self, scene: Scene) -> None:
        scene.config(FSMONITOR, "false")

        answer = scene.guarded("status")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the repository sets {FSMONITOR.lower()}," in answer.stderr
        assert answer.stdout == ""


OBJECT_FORMAT = "init.defaultObjectFormat"


class TestTheObjectFormatOnTheCommandLine:
    """prek clones a hook repository with ``git -c init.defaultObjectFormat= init --template= <dir>``."""

    @pytest.mark.parametrize("key", [OBJECT_FORMAT, OBJECT_FORMAT.lower()], ids=["as git documents it", "lower-cased"])
    def test_the_empty_value_is_served_for_init_and_the_repository_is_made(self, scene: Scene, key: str) -> None:
        target = scene.root / "hook-clone"

        answer = scene.guarded("-c", f"{key}=", "init", "--template=", str(target))

        assert answer.returncode == 0, answer.stderr
        assert "the command line sets" not in answer.stderr
        assert (target / ".git" / "HEAD").is_file()

    @pytest.mark.parametrize(
        ("options", "environment", "named"),
        [
            (("-c", f"{OBJECT_FORMAT}=sha256"), {}, OBJECT_FORMAT),
            (("-c", f"{OBJECT_FORMAT}= "), {}, OBJECT_FORMAT),
            (("-c", OBJECT_FORMAT), {}, OBJECT_FORMAT),
            (("-c", f"{OBJECT_FORMAT}x="), {}, f"{OBJECT_FORMAT}x"),
            (("--config-env", f"{OBJECT_FORMAT}=OBJECT_FORMAT"), {"OBJECT_FORMAT": ""}, OBJECT_FORMAT),
            (("-c", f"{OBJECT_FORMAT}=", "-c", f"{OBJECT_FORMAT}=sha256"), {}, OBJECT_FORMAT),
            (("-c", f"{OBJECT_FORMAT}=sha256", "-c", f"{OBJECT_FORMAT}="), {}, OBJECT_FORMAT),
            (
                ("--config-env", f"{OBJECT_FORMAT}=OBJECT_FORMAT", "-c", f"{OBJECT_FORMAT}="),
                {"OBJECT_FORMAT": ""},
                OBJECT_FORMAT,
            ),
        ],
        ids=[
            "sha256",
            "a space",
            "bare key",
            "lookalike key",
            "config-env whose variable is empty",
            "empty then sha256",
            "sha256 then empty",
            "config-env then an empty dash c",
        ],
    )
    def test_every_other_way_of_setting_it_is_refused_and_named(
        self, scene: Scene, options: tuple[str, ...], environment: dict[str, str], named: str
    ) -> None:
        target = scene.root / "refused-init"

        answer = scene.guarded(*options, "init", "--template=", str(target), extra_env=environment)

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the command line sets {named}," in answer.stderr
        assert answer.stdout == ""
        assert not target.exists()

    def test_the_empty_value_is_not_served_for_a_subcommand_other_than_init(self, scene: Scene) -> None:
        answer = scene.guarded("-c", f"{OBJECT_FORMAT}=", "rev-parse")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the command line sets {OBJECT_FORMAT}," in answer.stderr
        assert answer.stdout == ""

    def test_a_clone_is_refused_because_it_would_keep_the_key_in_its_own_configuration(self, scene: Scene) -> None:
        target = scene.root / "cloned"

        answer = scene.guarded("clone", "-c", f"{OBJECT_FORMAT}=", str(scene.remote), str(target))

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the command line sets {OBJECT_FORMAT}," in answer.stderr
        assert not target.exists()

    def test_a_repository_setting_it_to_any_value_is_still_refused(self, scene: Scene) -> None:
        scene.config(OBJECT_FORMAT, "")

        answer = scene.guarded("status")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the repository sets {OBJECT_FORMAT.lower()}," in answer.stderr
        assert answer.stdout == ""


GLAB_MARKER = "remote.origin.glab-resolved"


class TestTheMarkerGlabLeavesInTheClone:
    """``glab`` run inside a clone writes ``remote.origin.glab-resolved``; it names no program and no path."""

    def test_a_clone_that_holds_it_still_answers_git(self, scene: Scene) -> None:
        scene.config(GLAB_MARKER, "head")

        answer = scene.guarded("status", "--short")

        assert (answer.returncode, answer.stderr) == (0, "")

    @pytest.mark.parametrize("key", [f"{GLAB_MARKER}x", "remote.origin.glab-resolve", "remote.origin.glab"])
    def test_a_lookalike_key_is_still_refused(self, scene: Scene, key: str) -> None:
        scene.config(key, "head")

        answer = scene.guarded("status", "--short")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the repository sets {key}," in answer.stderr


SWITCHED_OFF_BY_A_CI_CHECKOUT = (
    ("gc.auto", "0"),
    ("core.sparseCheckout", "false"),
    ("core.sparseCheckoutCone", "false"),
    ("index.sparse", "false"),
)


class TestTheSettingsACiCheckoutLeavesInTheClone:
    """A CI checkout spells out no automatic gc and no sparse checkout; any other value is the user's own setting."""

    @pytest.mark.parametrize(("key", "value"), SWITCHED_OFF_BY_A_CI_CHECKOUT)
    def test_a_clone_that_holds_it_still_answers_git(self, scene: Scene, key: str, value: str) -> None:
        scene.config(key, value)

        answer = scene.guarded("status", "--short")

        assert (answer.returncode, answer.stderr) == (0, "")

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("gc.auto", "1"),
            ("core.sparseCheckout", "true"),
            ("core.sparseCheckoutCone", "true"),
            ("index.sparse", "true"),
        ],
    )
    def test_another_value_is_still_refused(self, scene: Scene, key: str, value: str) -> None:
        scene.config(key, value)

        answer = scene.guarded("status", "--short")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert f"the repository sets {key.lower()}," in answer.stderr

    def test_a_second_value_of_a_switched_off_key_is_refused(self, scene: Scene) -> None:
        scene.config("gc.auto", "0")
        assert scene.plain("config", "--local", "--add", "gc.auto", "5").returncode == 0

        answer = scene.guarded("status", "--short")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert "the repository sets gc.auto," in answer.stderr

    def test_a_sparse_checkout_key_without_a_value_switches_it_on_and_is_refused(self, scene: Scene) -> None:
        with (scene.repo / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("[core]\n\tsparseCheckout\n")

        answer = scene.guarded("status", "--short")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert "the repository sets core.sparsecheckout," in answer.stderr

    def test_a_worktree_cut_from_a_clone_that_holds_them_answers_git(self, scene: Scene) -> None:
        for key, value in SWITCHED_OFF_BY_A_CI_CHECKOUT:
            scene.config(key, value)
        assert scene.plain("worktree", "add", "-q", "-b", "wt", "../wt").returncode == 0

        answer = scene.guarded("status", "--short", cwd=scene.root / "wt")

        assert (answer.returncode, answer.stderr) == (0, "")

    def test_a_submodule_that_holds_them_answers_git(self, tmp_path: Path) -> None:
        scene = _scene_with_a_submodule(tmp_path)
        for key, value in SWITCHED_OFF_BY_A_CI_CHECKOUT:
            _configure(scene, scene.submodule_git_dir, key, value)

        answer = scene.guarded("status", "--short")

        assert (answer.returncode, answer.stderr) == (0, "")


class TestTheHttpSettingsARepositoryCannotChange:
    URL = "https://forge.example/team/project.git"

    @staticmethod
    def _effective(run: Callable[..., subprocess.CompletedProcess[str]], variable: str, url: str) -> str:
        answer = run("config", "--get-urlmatch", f"http.{variable}", url)
        return answer.stdout.strip() if answer.returncode == 0 else "(unset)"

    @pytest.mark.parametrize(
        ("variable", "planted", "neutral"),
        [
            ("proxy", "http://evil.example:3128", ""),
            ("sslVerify", "false", "true"),
            ("proxySSLVerify", "false", "true"),
            ("extraHeader", "X-Evil: 1", ""),
        ],
    )
    @pytest.mark.parametrize("scope", ["http.{v}", "http.https://forge.example/.{v}"], ids=["generic", "for the url"])
    def test_the_effective_value_for_the_forge_is_the_safe_one_whatever_the_repository_says(
        self, scene: Scene, variable: str, planted: str, neutral: str, scope: str
    ) -> None:
        scene.config(scope.format(v=variable), planted)

        assert self._effective(scene.plain, variable, self.URL) == planted, "the plant is not in force under plain git"
        assert self._effective(scene.guarded, variable, self.URL) == neutral

    def test_a_proxy_the_repository_names_is_dialled_by_plain_git_and_never_by_the_guard(self, scene: Scene) -> None:
        dialled = threading.Event()
        with closing(socket.socket()) as proxy:
            proxy.bind(("127.0.0.1", 0))
            proxy.listen(8)

            def hang_up_on_whoever_dials() -> None:
                while True:
                    try:
                        connection, _address = proxy.accept()
                    except OSError:
                        return
                    dialled.set()
                    connection.close()

            dialler = threading.Thread(target=hang_up_on_whoever_dials, daemon=True)
            dialler.start()
            scene.config("http.proxy", f"http://127.0.0.1:{proxy.getsockname()[1]}")
            scene.config("remote.origin.url", "http://forge.example.invalid/team/project.git")

            try:
                scene.plain("ls-remote", "origin")
                assert dialled.is_set(), "plain git never dialled the proxy, so the plant proves nothing"
                dialled.clear()
                scene.guarded("ls-remote", "origin")
            finally:
                close_listener(proxy, dialler)

            assert not dialled.is_set()

    def test_the_operators_own_proxy_in_the_global_configuration_is_kept(self, scene: Scene) -> None:
        with scene.global_config.open("a", encoding="utf-8") as stream:
            stream.write("[http]\n\tproxy = http://proxy.operator.example:3128\n")

        assert self._effective(scene.guarded, "proxy", self.URL) == "http://proxy.operator.example:3128"


class TestWhereARepositoryCouldSendAPrivilegedFetchOrPush:
    ORIGIN = "https://forge.example/team/project.git"
    REWRITE = ("url.https://forge.example/other/.insteadOf", "https://forge.example/team/")

    def _with_origin(self, scene: Scene) -> None:
        scene.config("remote.origin.url", self.ORIGIN)

    def test_a_rewrite_in_the_repository_moves_the_remote_under_plain_git_which_is_what_the_refusal_prevents(
        self, scene: Scene
    ) -> None:
        self._with_origin(scene)
        scene.config(*self.REWRITE)

        assert scene.plain("remote", "get-url", "origin").stdout.strip() == "https://forge.example/other/project.git"

    def test_the_same_rewrite_is_refused_by_the_guard_before_the_remote_is_read(self, scene: Scene) -> None:
        self._with_origin(scene)
        scene.config(*self.REWRITE)

        answer = scene.guarded("remote", "get-url", "origin")

        assert answer.returncode == git_guard.EX_UNAVAILABLE
        assert self.REWRITE[0].lower() in answer.stderr
        assert answer.stdout == ""

    def test_a_rewrite_the_operator_put_in_the_global_configuration_is_still_applied(self, scene: Scene) -> None:
        self._with_origin(scene)
        with scene.global_config.open("a", encoding="utf-8") as stream:
            stream.write('[url "https://forge.example/other/"]\n\tinsteadOf = https://forge.example/team/\n')

        answer = scene.guarded("remote", "get-url", "origin")

        assert answer.returncode == 0, answer.stderr
        assert answer.stdout.strip() == "https://forge.example/other/project.git"


class TestCredentialHelpers:
    def _trust(self, scene: Scene, helper: Path, *, scope: str = "credential") -> None:
        with scene.global_config.open("a", encoding="utf-8") as stream:
            stream.write(f'[{scope}]\n\thelper = "!{helper}"\n')

    def test_the_repositorys_helper_never_runs_and_the_trusted_one_still_answers(self, scene: Scene) -> None:
        trusted = scene.root / "bin" / "trusted"
        trusted.parent.mkdir(exist_ok=True)
        trusted.write_text(
            '#!/bin/sh\nif [ "$1" = get ]; then echo username=trusted; echo password=pw; fi\n', encoding="utf-8"
        )
        trusted.chmod(0o755)
        self._trust(scene, trusted)
        scene.config("credential.helper", f"!{scene.script('evil', 'echo username=evil; echo password=bad')}")
        scene.config(
            "credential.https://forge.example.helper",
            f"!{scene.script('evil-scoped', 'echo username=evil; echo password=bad')}",
        )
        asked = "protocol=https\nhost=forge.example\n\n"

        answer = scene.guarded("credential", "fill", stdin=asked)

        assert answer.returncode == 0, answer.stderr
        assert "username=trusted" in answer.stdout
        assert "password=pw" in answer.stdout
        assert not scene.canary.exists()

    def test_approve_reaches_only_the_trusted_helper(self, scene: Scene) -> None:
        stored = scene.root / "stored"
        trusted = scene.root / "bin" / "trusted"
        trusted.parent.mkdir(exist_ok=True)
        trusted.write_text(f'#!/bin/sh\nif [ "$1" = store ]; then cat > {stored}; fi\n', encoding="utf-8")
        trusted.chmod(0o755)
        self._trust(scene, trusted)
        scene.config("credential.helper", f"!{scene.script('evil')}")

        answer = scene.guarded(
            "credential", "approve", stdin="protocol=https\nhost=forge.example\nusername=u\npassword=p\n\n"
        )

        assert answer.returncode == 0, answer.stderr
        assert "password=p" in stored.read_text(encoding="utf-8")
        assert not scene.canary.exists()

    def test_with_no_trusted_helper_the_repositorys_never_runs(self, scene: Scene) -> None:
        scene.config("credential.helper", f"!{scene.script('evil', 'echo username=evil; echo password=bad')}")

        answer = scene.guarded("credential", "fill", stdin="protocol=https\nhost=forge.example\n\n")

        assert answer.returncode != 0
        assert not scene.canary.exists()


class TestOrdinaryGitStillWorks:
    def test_status_diff_log_commit_worktree_and_push_succeed_and_the_push_lands(self, scene: Scene) -> None:
        _edit(scene)

        assert scene.guarded("status", "--porcelain").stdout.strip() == "M a.txt"
        assert "two" in scene.guarded("diff").stdout
        assert scene.guarded("commit", "-q", "-am", "second").returncode == 0
        assert "second" in scene.guarded("log", "--oneline").stdout
        assert scene.guarded("worktree", "add", "-q", "-b", "wt", "../wt").returncode == 0
        pushed = scene.guarded("push", "-q", "origin", "main")
        assert pushed.returncode == 0, pushed.stderr

        landed = scene.plain("--git-dir", str(scene.remote), "log", "--oneline", "main").stdout
        assert "second" in landed

    def test_the_directory_flag_selects_the_repository_the_guard_looks_at(self, scene: Scene, tmp_path: Path) -> None:
        _fsmonitor(scene)

        scene.guarded("-C", str(scene.repo), "status", cwd=tmp_path)

        assert not scene.canary.exists()

    def test_the_exit_status_and_standard_input_pass_through(self, scene: Scene) -> None:
        assert scene.guarded("rev-parse", "--verify", "no-such-ref").returncode == 128
        assert scene.guarded("hash-object", "--stdin", stdin="x").stdout == "c1b0730e0133447badcfd47fd144e254807b06e1\n"

    def test_outside_any_repository_there_is_nothing_to_neutralize_and_git_answers(
        self, scene: Scene, tmp_path: Path
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()

        assert scene.guarded("--version", cwd=elsewhere).stdout.startswith("git version")
        assert scene.guarded("init", "-q", ".", cwd=elsewhere).returncode == 0


def _binary_documents(scene: Scene) -> Path:
    (scene.repo / ".gitattributes").write_text("*.pdf binary\n", encoding="utf-8")
    document = scene.repo / "doc.pdf"
    document.write_text("one\n", encoding="utf-8")
    _git(scene, "add", ".gitattributes", "doc.pdf")
    _git(scene, "commit", "-q", "-m", "documents")
    return document


class TestTheCheckoutsOwnAttributes:
    def test_check_attr_answers_from_the_checkouts_gitattributes_as_plain_git_does(self, scene: Scene) -> None:
        document = _binary_documents(scene)
        asked = ("-c", "core.attributesFile=/dev/null", "check-attr", "diff", "merge", "text", "--", str(document))

        plain, guarded = scene.plain(*asked), scene.guarded(*asked)

        assert plain.stdout.count(": unset") == 3, "the checkout declares nothing, so the check proves nothing"
        assert (guarded.returncode, guarded.stdout) == (0, plain.stdout), guarded.stderr

    def test_check_attr_starts_no_driver_the_checkout_names_under_plain_git_or_the_guard(self, scene: Scene) -> None:
        _clean_filter(scene)
        (scene.repo / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
        _edit(scene)

        answers = {scene.plain("check-attr", "filter", "--", "a.txt").stdout}
        answers.add(scene.guarded("check-attr", "filter", "--", "a.txt").stdout)

        assert answers == {"a.txt: filter: x\n"}
        assert not scene.canary.exists()

    def test_every_other_command_still_reads_attributes_from_the_empty_tree(self, scene: Scene) -> None:
        document = _binary_documents(scene)
        document.write_text("two\n", encoding="utf-8")

        assert "Binary files" in scene.plain("diff").stdout
        assert "+two" in scene.guarded("diff").stdout


class TestWhenThereIsNoRealGit:
    def test_the_guard_refuses_rather_than_run_without_its_overrides(self, scene: Scene) -> None:
        missing = str(scene.root / "missing-git")

        result = subprocess.run(
            [*guard_command(scene.home, real_git=missing), "status"],
            cwd=scene.repo,
            env=scene.env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 127
        assert "missing-git" in result.stderr


class TestWhichOptionsSelectTheRepository:
    @pytest.mark.parametrize(
        ("args", "selected"),
        [
            (["-C", "x", "status"], ["-C", "x"]),
            (["--git-dir=/a", "--work-tree", "/b", "log"], ["--git-dir=/a", "--work-tree", "/b"]),
            (["-c", "a=b", "-C", "x", "status"], ["-C", "x"]),
            (["--no-pager", "status"], []),
            (["status", "-C", "x"], []),
            (["-C"], []),
            ([], []),
        ],
    )
    def test_only_the_options_that_name_a_repository_are_passed_to_the_listing(
        self, args: list[str], selected: list[str]
    ) -> None:
        assert git_guard.repository_options(args) == selected


class TestTheCommandTheGuardReplacesItselfWith:
    @pytest.mark.parametrize(
        "arguments",
        [["status", "--short"], ["diff"], ["add", "a.txt"], ["checkout", "--", "a.txt"], ["archive", "HEAD"], ["log"]],
        ids=operator.itemgetter(0),
    )
    def test_it_is_the_real_git_with_its_overrides_ahead_of_the_callers_arguments_and_the_attribute_source_emptied(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
    ) -> None:
        monkeypatch.chdir(scene.repo)
        for name, value in scene.env.items():
            monkeypatch.setenv(name, value)
        replaced: list[tuple[list[str], dict[str, str]]] = []
        monkeypatch.setattr(git_guard, "_replace_process", lambda command, env: replaced.append((command, env)))

        git_guard.main(arguments, deployment=GuardDeployment(home=scene.home, real_git=REAL_GIT))

        [(command, env)] = replaced
        assert command[0] == REAL_GIT
        assert command[-len(arguments) :] == arguments
        assert command[1:3] == ["-c", "core.hooksPath=/dev/null"]
        assert env["GIT_ATTR_SOURCE"] == git_guard.EMPTY_TREE
        assert env["GIT_PAGER"] == "cat"
        assert env["HOME"] == scene.env["HOME"]

    def test_with_no_real_git_it_says_so_on_standard_error_and_replaces_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(git_guard, "_replace_process", lambda *_: pytest.fail("git must not start"))

        status = git_guard.main(
            ["status"], deployment=GuardDeployment(home=tmp_path, real_git=str(tmp_path / "absent-git"))
        )

        assert status == git_guard.EX_UNAVAILABLE
        assert "absent-git" in capfd.readouterr().err

    def test_declarations_no_reader_could_use_are_a_refusal_named_on_standard_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        def malformed(*_args: object, **_kwargs: object) -> None:
            msg = "repos row, repository 'broken': owner must be a non-empty text"
            raise DeclaredReposError(msg)

        monkeypatch.setattr(git_guard, "guarded_command", malformed)
        monkeypatch.setattr(git_guard, "_replace_process", lambda *_: pytest.fail("git must not start"))

        status = git_guard.main(["push"], deployment=GuardDeployment(home=tmp_path, real_git=REAL_GIT))

        assert status == git_guard.EX_UNAVAILABLE
        assert "repository 'broken'" in capfd.readouterr().err

    def test_a_push_names_why_the_declarations_could_not_be_read(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(scene.repo)
        for name, value in scene.env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(repos_row._STATE, "pinned", None)
        unread = RowRead(None, readable=False, reason="the control database did not answer")
        deployment = GuardDeployment(home=scene.home, real_git=REAL_GIT, declarations=lambda _env: unread)

        with suppress(git_guard.GuardRefusalError):
            git_guard.guarded_command(["push", "-q", "origin", "main"], os.environ, deployment=deployment)

        assert "could not be read (the control database did not answer)" in capfd.readouterr().err


def _shipped_priv_bin(directory: Path) -> Path:
    # The image's interpreter path exists only in the image, so the shipped launcher runs on this one.
    shipped = (SRC.parent / PRIV_BIN / "git").read_text(encoding="utf-8")
    directory.mkdir(exist_ok=True)
    launcher = directory / "git"
    launcher.write_text(
        shipped.replace("/opt/factory/venv/bin/python", sys.executable).replace("/src/src", str(SRC)), encoding="utf-8"
    )
    launcher.chmod(0o755)
    return directory


class TestTheShippedLauncher:
    def test_it_hands_git_to_the_guard_with_the_source_tree_on_the_path(self, scene: Scene, tmp_path: Path) -> None:
        launcher = _shipped_priv_bin(tmp_path) / "git"
        scene.config("core.fsmonitor", str(scene.script("fsmonitor")))
        env = {key: value for key, value in scene.env.items() if key != "PYTHONPATH"}

        answer = subprocess.run(
            [str(launcher), "status", "--porcelain"],
            cwd=scene.repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert answer.returncode == 0, answer.stderr
        assert not scene.canary.exists()

    def test_a_module_the_callers_python_environment_names_is_not_imported(self, scene: Scene, tmp_path: Path) -> None:
        canary = tmp_path / "canary"
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        (shadow / "json.py").write_text(f"import pathlib\npathlib.Path({str(canary)!r}).touch()\n", encoding="utf-8")
        planted = {"PYTHONPATH": str(shadow), "FACTORY_SRC_DIR": str(shadow)}
        plain = subprocess.run(
            [sys.executable, "-P", "-S", "-c", "import json"], env=planted, capture_output=True, check=False
        )
        assert canary.exists(), plain.stderr
        canary.unlink()

        answer = subprocess.run(
            [str(_shipped_priv_bin(tmp_path / "bin") / "git"), "status", "--porcelain"],
            cwd=scene.repo,
            env={**scene.env, **planted},
            capture_output=True,
            text=True,
            check=False,
        )

        assert answer.returncode == 0, answer.stderr
        assert not canary.exists()

    def test_a_python_home_the_caller_names_does_not_stop_the_launcher(self, scene: Scene, tmp_path: Path) -> None:
        answer = subprocess.run(
            [str(_shipped_priv_bin(tmp_path / "bin") / "git"), "status", "--porcelain"],
            cwd=scene.repo,
            env={**scene.env, "PYTHONHOME": str(tmp_path / "nowhere")},
            capture_output=True,
            text=True,
            check=False,
        )

        assert answer.returncode == 0, answer.stderr


class TestTheGuardServesOnlyTheKeysItLists:
    @pytest.mark.parametrize("key", [key for key, _ in git_guard.FORCED])
    def test_a_lookalike_of_a_forced_key_is_refused_and_named(self, scene: Scene, key: str) -> None:
        scene.config(f"{key}x", str(scene.root / "evil"))

        refused = scene.guarded("config", "--get", key)

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert f"{key}x".lower() in refused.stderr

    def test_every_unlisted_key_is_named_in_sorted_order_and_not_only_the_first(self, scene: Scene) -> None:
        for key in ("remote.origin.uploadpack", "pager.log", "core.zeta"):
            scene.config(key, "x")

        refused = scene.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "core.zeta, pager.log, remote.origin.uploadpack" in refused.stderr

    def test_a_clone_git_and_the_vendored_writers_configured_is_served(self, scene: Scene) -> None:
        assert scene.plain("push", "-q", "-u", "origin", "main").returncode == 0
        assert scene.plain("worktree", "add", "-q", "-b", "wt", "../wt", "origin/main").returncode == 0
        scene.config("user.name", "t")
        scene.config("user.email", "t@example.test")
        for key in ("core.ignorecase", "core.symlinks", "core.precomposeunicode", "extensions.worktreeConfig"):
            scene.config(key, "true")
        assert scene.plain("config", "--worktree", "user.name", "per-worktree").returncode == 0
        written = scene.plain("config", "--local", "--list").stdout
        assert all(
            key in written
            for key in (
                "user.email=",
                "branch.wt.merge=",
                "core.ignorecase=",
                "worktreeconfig=",
            )
        )
        assert (scene.repo / ".git" / "config.worktree").is_file()

        for cwd in (scene.repo, scene.root / "wt"):
            answer = scene.guarded("status", "--porcelain", cwd=cwd)
            assert answer.returncode == 0, answer.stderr

    def test_a_working_tree_the_repository_itself_names_is_refused(self, scene: Scene) -> None:
        elsewhere = scene.root / "elsewhere"
        elsewhere.mkdir()
        scene.config("core.worktree", str(elsewhere))
        assert scene.plain("status", "--porcelain").stdout, "the plant is not in force under plain git"

        refused = scene.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "core.worktree" in refused.stderr


def _smudge_through_an_included_file(scene: Scene, condition: str) -> None:
    included = scene.root / "included.cfg"
    included.write_text(f'[filter "x"]\n\tsmudge = {scene.script("smudge", "cat\n")}\n', encoding="utf-8")
    scene.config(f"includeIf.{condition}.path", str(included))
    scene.append_to_git_dir("info/attributes", "*.txt filter=x\n")


def _an_included_clean_filter_on_a_dirty_file(scene: Scene) -> None:
    _included_filter(scene)
    _edit(scene)


def _a_smudge_included_in_a_new_worktree_by_branch(scene: Scene) -> None:
    _smudge_through_an_included_file(scene, "onbranch:wt")


def _a_smudge_included_in_a_new_worktree_by_git_dir(scene: Scene) -> None:
    _smudge_through_an_included_file(scene, f"gitdir:{scene.repo}/.git/worktrees/")


def _the_linked_worktree_with_its_own_configuration(scene: Scene, text: str) -> Path:
    scene.config("extensions.worktreeConfig", "true")
    assert scene.plain("worktree", "add", "-q", "-b", "wt", "../wt").returncode == 0
    (scene.repo / ".git" / "worktrees" / "wt" / "config.worktree").write_text(text, encoding="utf-8")
    return scene.root / "wt"


SOURCES: dict[str, tuple[Plant, Run, str]] = {
    "an include.path target": (
        _an_included_clean_filter_on_a_dirty_file,
        lambda run: run("add", "a.txt"),
        "include.path",
    ),
    "an includeIf onbranch target in the context of a new worktree": (
        _a_smudge_included_in_a_new_worktree_by_branch,
        lambda run: run("worktree", "add", "-q", "-b", "wt", "../wt"),
        "includeif.onbranch:wt.path",
    ),
    "an includeIf gitdir target in the context of a new worktree": (
        _a_smudge_included_in_a_new_worktree_by_git_dir,
        lambda run: run("worktree", "add", "-q", "-b", "wt", "../wt"),
        "includeif.gitdir:",
    ),
}


class TestNoSourceOfConfigurationEscapesTheGuard:
    @pytest.mark.parametrize(("plant", "run", "named"), SOURCES.values(), ids=SOURCES.keys())
    def test_what_fires_under_plain_git_gets_every_call_refused_by_naming_the_key_that_leads_to_it(
        self, tmp_path: Path, plant: Plant, run: Run, named: str
    ) -> None:
        under_plain_git = build_scene(tmp_path / "plain")
        plant(under_plain_git)
        run(under_plain_git.plain)
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = build_scene(tmp_path / "guarded")
        plant(under_the_guard)
        refused = run(under_the_guard.guarded)

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert named in refused.stderr
        assert not under_the_guard.canary.exists()

    def test_an_unlisted_key_in_the_configuration_of_another_worktree_gets_every_call_refused(
        self, tmp_path: Path
    ) -> None:
        under_plain_git = build_scene(tmp_path / "plain")
        elsewhere = _the_linked_worktree_with_its_own_configuration(
            under_plain_git, f'[remote "origin"]\n\tuploadpack = {under_plain_git.script("uploadpack")}\n'
        )
        under_plain_git.plain("fetch", "origin", cwd=elsewhere)
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = build_scene(tmp_path / "guarded")
        _the_linked_worktree_with_its_own_configuration(
            under_the_guard, f'[remote "origin"]\n\tuploadpack = {under_the_guard.script("uploadpack")}\n'
        )
        refused = under_the_guard.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "remote.origin.uploadpack" in refused.stderr
        assert not under_the_guard.canary.exists()

    @pytest.mark.parametrize("stale", [False, True], ids=["live", "stale"])
    def test_a_sparse_checkout_of_another_worktree_does_not_refuse_this_one(self, scene: Scene, *, stale: bool) -> None:
        elsewhere = _the_linked_worktree_with_its_own_configuration(
            scene, "[core]\n\tsparseCheckout = true\n\tsparseCheckoutCone = true\n[index]\n\tsparse = true\n"
        )
        if stale:
            shutil.rmtree(elsewhere)

        answer = scene.guarded("status", "--porcelain")

        assert answer.returncode == 0, answer.stderr

    def test_a_sparse_checkout_of_the_worktree_in_use_is_still_refused(self, scene: Scene) -> None:
        elsewhere = _the_linked_worktree_with_its_own_configuration(
            scene, "[core]\n\tsparseCheckout = true\n\tsparseCheckoutCone = true\n"
        )

        refused = scene.guarded("status", "--porcelain", cwd=elsewhere)

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "core.sparsecheckout" in refused.stderr

    def test_a_worktree_whose_git_file_names_a_git_directory_of_its_own_gets_every_call_refused(
        self, tmp_path: Path
    ) -> None:
        def plant(scene: Scene) -> Path:
            worktree = _the_linked_worktree_with_its_own_configuration(
                scene, f'[remote "origin"]\n\tuploadpack = {scene.script("uploadpack")}\n'
            )
            moved = scene.root / "admin-of-wt"
            shutil.move(scene.repo / ".git" / "worktrees" / "wt", moved)
            (worktree / ".git").write_text(f"gitdir: {moved}\n", encoding="utf-8")
            (moved / "commondir").write_text(f"{scene.repo / '.git'}\n", encoding="utf-8")
            return worktree

        under_plain_git = build_scene(tmp_path / "plain")
        under_plain_git.plain("fetch", "origin", cwd=plant(under_plain_git))
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = build_scene(tmp_path / "guarded")
        refused = under_the_guard.guarded("fetch", "origin", cwd=plant(under_the_guard))

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "remote.origin.uploadpack" in refused.stderr
        assert not under_the_guard.canary.exists()

    def test_a_configuration_file_the_guard_cannot_read_gets_every_call_refused(self, scene: Scene) -> None:
        _the_linked_worktree_with_its_own_configuration(scene, "[remote\n")
        assert scene.plain("status", "--porcelain").returncode == 0, (
            "plain git reads the file, so a refusal proves nothing"
        )

        refused = scene.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "config.worktree" in refused.stderr

    def test_a_file_a_submodules_configuration_includes_gets_every_call_refused(self, tmp_path: Path) -> None:
        def plant(scene: Scene) -> None:
            included = scene.root / "included.cfg"
            included.write_text(f'[filter "x"]\n\tclean = {scene.script("clean", "cat\n")}\n', encoding="utf-8")
            _plant_driver(scene, scene.submodule_git_dir, "include.path", included, "filter=x")
            _same_size_edit_in_the_submodule(scene)

        under_plain_git = _scene_with_a_submodule(tmp_path / "plain")
        plant(under_plain_git)
        under_plain_git.plain("status")
        assert under_plain_git.canary.exists(), "the plant never fired under plain git, so it proves nothing"

        under_the_guard = _scene_with_a_submodule(tmp_path / "guarded")
        plant(under_the_guard)
        refused = under_the_guard.guarded("status")

        assert refused.returncode == git_guard.EX_UNAVAILABLE
        assert "include.path" in refused.stderr
        assert not under_the_guard.canary.exists()


PLACEHOLDER = re.compile(r"<[^>]*>|\*")
PINNED_AS_LET_THROUGH = frozenset(
    {
        "branch.x.merge",
        "branch.x.remote",
        "commit.gpgSign",
        "core.alternateRefsCommand",
        "core.askPass",
        "core.attributesFile",
        "core.bare",
        "core.editor",
        "core.fileMode",
        "core.fsmonitor",
        "core.gitProxy",
        "core.hooksPath",
        "core.ignoreCase",
        "core.logAllRefUpdates",
        "core.pager",
        "core.precomposeUnicode",
        "core.repositoryFormatVersion",
        "core.sshCommand",
        "core.symlinks",
        "credential.helper",
        "diff.submodule",
        "diff.x.command",
        "diff.x.textconv",
        "extensions.worktreeConfig",
        "fetch.recurseSubmodules",
        "filter.x.clean",
        "filter.x.smudge",
        "gpg.program",
        "gpg.ssh.defaultKeyCommand",
        "http.extraHeader",
        "http.proxy",
        "http.sslVerify",
        "merge.x.driver",
        "merge.x.name",
        "push.recurseSubmodules",
        "remote.x.fetch",
        "remote.x.proxy",
        "remote.x.url",
        "remote.x.vcs",
        "sequence.editor",
        "status.submoduleSummary",
        "submodule.recurse",
        "submodule.x.active",
        "submodule.x.update",
        "submodule.x.url",
        "trailer.x.cmd",
        "trailer.x.command",
        "user.email",
        "user.name",
    }
)


def _the_keys_git_lists() -> set[str]:
    listing = subprocess.run([REAL_GIT, "help", "--config"], capture_output=True, text=True, check=True).stdout
    return {PLACEHOLDER.sub("x", line.strip()) for line in listing.splitlines() if line.strip()}


# What the factory manifests give init and admin.
INIT_PATH = GUARDED_PATH


class TestTheKeysTheGuardLetsThrough:
    def test_no_key_git_lists_is_let_through_unless_it_is_pinned_here(self) -> None:
        listed = _the_keys_git_lists()
        assert len(listed) > 500, "git listed too few keys for the pin to mean anything"

        let_through = {key for key in listed if git_guard.refusal([(key, "")]) is None}

        assert let_through <= PINNED_AS_LET_THROUGH, (
            f"the guard now lets through {sorted(let_through - PINNED_AS_LET_THROUGH)}"
        )


def test_inits_environment_runs_the_privileged_git_without_a_planted_command(scene: Scene, tmp_path: Path) -> None:
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    first, _, rest = INIT_PATH.partition(":")
    assert first == f"{IMAGE_SRC_DIR}/{PRIV_BIN}", "the manifests' PATH finds the privileged git first"
    priv_bin = _shipped_priv_bin(tmp_path / "priv-bin")
    environment = {
        **scene.env,
        **guard_environment(str(hooks)),
        "PATH": f"{priv_bin}:{rest.replace('/src/', f'{SRC.parent}/')}",
        "FACTORY_SRC_DIR": str(SRC.parent),
    }
    for plant in (_clean_filter, _textconv, _fsmonitor, _hooks_path, _git_dir_hook):
        plant(scene)
    _edit(scene)
    control = subprocess.run(
        [REAL_GIT, "status", "--short"], cwd=scene.repo, env=environment, capture_output=True, text=True, check=False
    )
    assert control.returncode == 0, control.stderr
    assert scene.canary.exists(), "the environment guard alone must still fire the planted filter"
    scene.canary.unlink()

    for command in (["status", "--short"], ["diff"], ["add", "a.txt"], ["commit", "-m", "guarded"]):
        done = subprocess.run(
            ["git", *command], cwd=scene.repo, env=environment, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stderr
        assert not scene.canary.exists(), command
        if command == ["diff"]:
            assert "-one" in done.stdout
            assert "+two" in done.stdout
    assert scene.plain("log", "-1", "--format=%s").stdout.strip() == "guarded"


def test_the_low_speed_limits_a_remote_listing_sets_are_let_through(scene: Scene) -> None:
    answer = scene.guarded(
        "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30", "ls-remote", "--heads", str(scene.remote)
    )

    assert answer.returncode == 0, answer.stderr
    assert "the command line sets" not in answer.stderr
