"""Real-git scenes for the checkout-removal proof: a bare remote, a clone, and a second clone that plays the forge.

Not collected (no ``test_`` prefix). The forge, docker and ``dropdb`` are the only stubs; every git read and write is real.
"""

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path

import pytest

from teatree.core.cleanup.reap_pre_gates import reap_pre_gate
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.worktree_done import ReapOutcome, reap_done_worktree, reap_or_report

GIT = shutil.which("git") or "/usr/bin/git"
CACHEDIR_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55\n"
GITIGNORE = (
    "*.local\n*.pyc\n__pycache__/\nnode_modules/\ntagged-cache/\nlink-*\nbuild-output/\n"
    ".envrc\n.t3-docker-entrypoint.sh\ndocker-compose.override.yml\n"
    ".coverage*\n.pytest_cache/\n.ruff_cache/\n.mypy_cache/\n.t3-cache/\nnotes.txt\n"
)
_ticket_numbers = count(1000)


def git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def run_git(cwd: Path, *args: str, check: bool = True, backdated: bool = True) -> str:
    env = git_env()
    if backdated:
        when = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    result = subprocess.run([GIT, "-C", str(cwd), *args], check=check, capture_output=True, text=True, env=env)
    return result.stdout.strip()


def install_recording_git(
    directory: Path, monkeypatch: pytest.MonkeyPatch, *, refuse: str = ""
) -> Callable[[], list[str]]:
    log = directory / "git-calls.log"
    shim_dir = directory / "recording-git"
    shim_dir.mkdir()
    refusal = f'case "$*" in *{refuse}*) exit 1;; esac\n' if refuse else ""
    shim = shim_dir / "git"
    shim.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> {log}\n{refusal}exec {GIT} "$@"\n', encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim_dir}:{os.environ['PATH']}")
    log.touch()
    return lambda: log.read_text(encoding="utf-8").splitlines()


class ForgeStub:
    """The open-MR seam: FOUND for registered (clone, branch) pairs, UNKNOWN on demand, NONE otherwise."""

    def __init__(self) -> None:
        self.open: set[tuple[Path, str]] = set()
        self.unknown = False

    def open_mr(self, repo: "Repo", branch: str) -> None:
        self.open.add((repo.clone.resolve(), branch))

    def __call__(self, repo_dir: str | Path, branch: str) -> PrProbe:
        if self.unknown:
            return PrProbe.unknown()
        common = run_git(Path(repo_dir), "rev-parse", "--path-format=absolute", "--git-common-dir")
        clone = Path(common).parent.resolve()
        return PrProbe.found(f"https://forge.invalid/{branch}") if (clone, branch) in self.open else PrProbe.none()


@dataclass
class Repo:
    name: str
    root: Path
    workspace: Path
    remote: Path = field(init=False)
    clone: Path = field(init=False)
    other: Path = field(init=False)

    def __post_init__(self) -> None:
        self.remote = self.root / f"{self.name}-remote.git"
        self.clone = self.workspace / self.name
        self.other = self.root / f"{self.name}-other"
        subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True, env=git_env())
        self.clone.mkdir(parents=True)
        run_git(self.clone, "init", "-q", "-b", "main")
        run_git(self.clone, "remote", "add", "origin", str(self.remote))
        for name, text in (
            ("base.txt", "base\n"),
            (".gitignore", GITIGNORE),
            ("package-lock.json", "{}\n"),
            ("pkg/mod.py", "VALUE = 1\n"),
        ):
            self._write(self.clone, name, text)
        run_git(self.clone, "add", "-A")
        run_git(self.clone, "commit", "-q", "-m", "initial")
        run_git(self.clone, "push", "-q", "origin", "main")
        subprocess.run([GIT, "clone", "-q", str(self.remote), str(self.other)], check=True, env=git_env())
        self.fetch()

    @staticmethod
    def _write(base: Path, name: str, text: str) -> None:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def fetch(self) -> None:
        """A plain fetch: remote branches that were deleted keep a stale tracking ref here, as in the field."""
        run_git(self.clone, "fetch", "-q", "origin")

    def advance_main(self, name: str = "unrelated.txt") -> None:
        run_git(self.other, "checkout", "-q", "main")
        run_git(self.other, "pull", "-q", "--ff-only", "origin", "main")
        self._write(self.other, name, "other work\n")
        run_git(self.other, "add", "-A")
        run_git(self.other, "commit", "-q", "-m", f"chore: {name}")
        run_git(self.other, "push", "-q", "origin", "main")

    def delete_remote_branch(self, branch: str) -> None:
        run_git(self.other, "push", "-q", "origin", "--delete", branch)

    def squash_merge(self, branch: str, *, delete_branch: bool = True) -> None:
        run_git(self.other, "fetch", "-q", "origin")
        run_git(self.other, "checkout", "-q", "main")
        run_git(self.other, "pull", "-q", "--ff-only", "origin", "main")
        run_git(self.other, "merge", "-q", "--squash", f"origin/{branch}")
        run_git(self.other, "commit", "-q", "-m", f"squash {branch}")
        run_git(self.other, "push", "-q", "origin", "main")
        if delete_branch:
            self.delete_remote_branch(branch)

    def fast_forward_main_to_a_squash_of(self, branch: str) -> None:
        """Main moves to a squash commit the clone already holds under another branch name."""
        run_git(self.other, "fetch", "-q", "origin")
        run_git(self.other, "checkout", "-q", "-B", "squashed", "origin/main")
        run_git(self.other, "merge", "-q", "--squash", f"origin/{branch}")
        run_git(self.other, "commit", "-q", "-m", f"squash {branch}")
        run_git(self.other, "push", "-q", "origin", "squashed")
        self.fetch()
        run_git(self.other, "push", "-q", "origin", "squashed:main")

    def plain_merge(self, branch: str, *, delete_branch: bool = True) -> None:
        run_git(self.other, "fetch", "-q", "origin")
        run_git(self.other, "checkout", "-q", "main")
        run_git(self.other, "pull", "-q", "--ff-only", "origin", "main")
        run_git(self.other, "merge", "-q", "--no-ff", "-m", f"merge {branch}", f"origin/{branch}")
        run_git(self.other, "push", "-q", "origin", "main")
        if delete_branch:
            self.delete_remote_branch(branch)

    def break_remote(self) -> None:
        shutil.move(self.remote, self.remote.with_suffix(".gone"))


def plant_regenerable_files(checkout: "Checkout") -> None:
    """One file of every kind a rule proves regenerable: bytecode beside its source, a tagged cache, an artefact, a link."""
    checkout.write(f"pkg/__pycache__/mod.{sys.implementation.cache_tag}.pyc", "bytecode")
    checkout.write("tagged-cache/CACHEDIR.TAG", CACHEDIR_SIGNATURE)
    checkout.write("tagged-cache/data.bin", "cache")
    checkout.write("node_modules/dep/index.js", "module.exports = 1\n")
    (checkout.path / "link-shared").symlink_to("base.txt")


@dataclass
class Checkout:
    repo: Repo
    branch: str
    path: Path
    row: Worktree | None

    def git(self, *args: str, check: bool = True) -> str:
        return run_git(self.path, *args, check=check)

    def commit(self, name: str = "feat.txt", text: str = "feature work\n", message: str = "feat: work") -> str:
        Repo._write(self.path, name, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write(self, name: str, text: str = "local\n") -> None:
        Repo._write(self.path, name, text)

    def push(self, *, force: bool = False) -> None:
        self.git("push", "-q", *(["--force"] if force else []), "origin", self.branch)
        self.repo.fetch()

    def tip(self) -> str:
        return self.git("rev-parse", "HEAD")

    def drop_branch_ref(self) -> None:
        run_git(self.repo.clone, "update-ref", "-d", f"refs/heads/{self.branch}")

    def commit_exists(self, sha: str) -> bool:
        return (
            subprocess.run(
                [GIT, "-C", str(self.repo.clone), "cat-file", "-e", f"{sha}^{{commit}}"], check=False
            ).returncode
            == 0
        )

    def branch_ref_exists(self) -> bool:
        return bool(
            run_git(self.repo.clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}", check=False)
        )


def plant_index_only_change(checkout: Checkout, state: str) -> tuple[str, str]:
    if state not in {"MM", "AD"}:
        message = f"unsupported index state: {state}"
        raise ValueError(message)
    content = f"staged content for {state}\n"
    if state == "MM":
        path = "base.txt"
        checkout.write(path, content)
        checkout.git("add", path)
        checkout.write(path, "base\n")
    else:
        path = "staged-new.txt"
        checkout.write(path, content)
        checkout.git("add", path)
        (checkout.path / path).unlink()
    assert checkout.git("status", "--porcelain", "--", path).startswith(state)
    return path, content


class Scene:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.root = tmp_path
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        self.repos: dict[str, Repo] = {}
        self.forge = ForgeStub()
        self.docker_down: list[tuple[str, bool]] = []
        self.dropped_dbs: list[str] = []
        for key, value in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_SYSTEM", os.devnull)):
            monkeypatch.setenv(key, value)
        for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            monkeypatch.setenv(key, "Test")
        for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            monkeypatch.setenv(key, "test@example.com")
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(self.workspace))
        monkeypatch.setattr("teatree.core.worktree.branch_classification.find_open_pr_for_branch", self.forge)
        monkeypatch.setattr("teatree.core.forge_pr_probe.find_open_pr_for_branch", self.forge)
        monkeypatch.setattr("teatree.core.worktree.branch_classification.forge_for_repo", lambda _repo: "github")
        monkeypatch.setattr("teatree.core.worktree.branch_classification.probe_host_cli", lambda *_a, **_k: "")
        monkeypatch.setattr(
            "teatree.core.runners.worktree_start.docker_compose_down",
            lambda project, **kwargs: self.docker_down.append((project, bool(kwargs.get("remove_volumes")))),
        )
        monkeypatch.setattr(
            "teatree.core.cleanup.cleanup.drop_db", lambda name, **_kwargs: self.dropped_dbs.append(name)
        )

    def repo(self, name: str = "myrepo") -> Repo:
        if name not in self.repos:
            self.repos[name] = Repo(name, self.root, self.workspace)
        return self.repos[name]

    @staticmethod
    def ticket(state: str = Ticket.State.MERGED) -> Ticket:
        return Ticket.objects.create(issue_url=f"https://example.com/issues/{next(_ticket_numbers)}", state=state)

    def checkout(self, branch: str = "feat", *, repo: str = "myrepo", commits: int = 1, push: bool = False) -> Checkout:
        source = self.repo(repo)
        path = self.workspace / branch / repo
        run_git(source.clone, "worktree", "add", "-q", "-b", branch, str(path), "main")
        checkout = Checkout(source, branch, path, None)
        for number in range(commits):
            checkout.commit(f"{branch}-{number}.txt", f"{branch} work {number}\n", f"feat: {branch} work {number}")
        if push:
            checkout.push()
        return checkout

    def track(
        self, checkout: Checkout, *, ticket: Ticket | None = None, state: str = Ticket.State.MERGED, compose: str = ""
    ) -> Worktree:
        owner = ticket or self.ticket(state)
        checkout.row = Worktree.objects.create(
            overlay="no-such-overlay",
            ticket=owner,
            repo_path=checkout.repo.name,
            branch=checkout.branch,
            db_name=f"wt_{owner.pk}",
            compose_project=compose,
            extra={"worktree_path": str(checkout.path), "clone_path": str(checkout.repo.clone)},
        )
        return checkout.row

    def work_from(self, repo: str = "myrepo") -> None:
        """Run from inside a clone, which is how the orphan pass learns the clone exists."""
        self.monkeypatch.chdir(self.repo(repo).clone)

    def sweep_line(self, checkout: Checkout, *, dry_run: bool = False) -> ReapOutcome:
        assert checkout.row is not None
        return reap_or_report(checkout.row, workspace=self.workspace, dry_run=dry_run)

    def reap(self, checkout: Checkout, *, dry_run: bool = False) -> ReapOutcome:
        assert checkout.row is not None
        assert reap_pre_gate(checkout.row, workspace=self.workspace) is None, (
            "liveness would mask the verdict under test"
        )
        return reap_done_worktree(checkout.row, workspace=self.workspace, dry_run=dry_run)
