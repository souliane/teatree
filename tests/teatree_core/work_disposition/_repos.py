"""Real-git scenes for the work-disposition tests: one clone, one bare origin, and the ways work reaches main."""

from collections.abc import Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from teatree.utils import git_run
from teatree.utils.run import CommandFailedError
from tests._git_repo import make_git_repo, run_git


class Scene:
    """A clone of a bare origin whose ``origin/main`` is a real remote-tracking ref."""

    def __init__(self, root: Path) -> None:
        self.origin = make_git_repo(root / "origin", bare=True)
        self.work = make_git_repo(root / "work")
        run_git(self.work, "config", "user.name", "Test")
        run_git(self.work, "config", "user.email", "test@example.com")
        self.write("README.md", "base\n")
        self.commit("base")
        run_git(self.work, "remote", "add", "origin", str(self.origin))
        self.publish_main()

    @property
    def repo(self) -> str:
        return str(self.work)

    def write(self, name: str, body: str) -> None:
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    def commit(self, message: str) -> str:
        run_git(self.work, "add", "-A")
        run_git(self.work, "commit", "-q", "--allow-empty", "-m", message)
        return run_git(self.work, "rev-parse", "HEAD")

    def branch(self, name: str, files: dict[str, str], *, start: str = "main") -> str:
        run_git(self.work, "checkout", "-q", "-b", name, start)
        for file_name, body in files.items():
            self.write(file_name, body)
        tip = self.commit(f"feat: {name}")
        run_git(self.work, "checkout", "-q", "main")
        return tip

    def on_main(self, files: dict[str, str], message: str) -> str:
        run_git(self.work, "checkout", "-q", "main")
        for file_name, body in files.items():
            self.write(file_name, body)
        sha = self.commit(message)
        self.publish_main()
        return sha

    def squash_merge(self, *branches: str, message: str = "chore: land") -> None:
        run_git(self.work, "checkout", "-q", "main")
        for name in branches:
            run_git(self.work, "merge", "-q", "--squash", name)
        run_git(self.work, "commit", "-q", "-m", message)
        self.publish_main()

    def landing_merge(self, landing: str, *members: str, squash: bool = True) -> None:
        """A grouping MR: a landing branch merges every member, then main takes the landing branch."""
        run_git(self.work, "checkout", "-q", "-b", landing, "main")
        for name in members:
            run_git(self.work, "merge", "-q", "--no-ff", "-m", f"chore(merge): land {name}", name)
        run_git(self.work, "checkout", "-q", "main")
        message = f"Merge branch '{landing}' into 'main'"
        if squash:
            run_git(self.work, "merge", "-q", "--squash", landing)
            run_git(self.work, "commit", "-q", "-m", message)
        else:
            run_git(self.work, "merge", "-q", "--no-ff", "-m", message, landing)
        self.publish_main()

    def push(self, branch: str) -> None:
        run_git(self.work, "push", "-q", "origin", branch)
        run_git(self.work, "fetch", "-q", "origin")

    def publish_main(self) -> None:
        run_git(self.work, "push", "-q", "origin", "main")
        run_git(self.work, "fetch", "-q", "origin")


class FailingGitRead:
    """Makes every git call whose arguments start with *verb* exit 128, through both runners."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, verb: tuple[str, ...]) -> None:
        self.verb = verb
        self.real_lenient = git_run.run_allowed_to_fail
        self.real_strict = git_run.run_checked
        monkeypatch.setattr(git_run, "run_allowed_to_fail", self.lenient)
        monkeypatch.setattr(git_run, "run_checked", self.strict)

    def _hit(self, cmd: Sequence[str]) -> bool:
        args = list(cmd)[3:]
        return tuple(args[: len(self.verb)]) == self.verb

    def lenient(self, cmd: Sequence[str], **kwargs: object) -> CompletedProcess[str]:
        if self._hit(cmd):
            return CompletedProcess(list(cmd), 128, stdout="", stderr="fatal: unreadable")
        return self.real_lenient(cmd, **kwargs)

    def strict(self, cmd: Sequence[str], **kwargs: object) -> CompletedProcess[str]:
        if self._hit(cmd):
            raise CommandFailedError(cmd, 128, "", "fatal: unreadable")
        return self.real_strict(cmd, **kwargs)
