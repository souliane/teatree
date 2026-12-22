"""A clone of a bare origin with a person's identity in its config, for what a factory run commits and pushes."""

import os
import tempfile
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.utils.run import run_checked
from tests._test_home import home_under

BOT = "Factory Bot <factory-bot@example.test>"
PERSON = "A Colleague <colleague@example.test>"
ADMIN = "An Admin <admin@example.test>"
UNSIGNED = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}


def banned_namespaces(*patterns: str) -> AbstractContextManager[MagicMock]:
    """The namespaces the installed overlays ban closing keywords in, as the cold reader answers for them."""
    return patch(
        "teatree.config.overlay_code_defaults.cold_close_trailer_banned_namespaces", return_value=list(patterns)
    )


class FactoryRepo:
    """A clone of a bare origin, with the admin's own identity in the global config and a colleague's in the clone."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = home_under(root)
        (self.home / ".gitconfig").write_text("[user]\n\tname = An Admin\n\temail = admin@example.test\n")
        self.path = root / "work"
        self.environment = {
            **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            **UNSIGNED,
        }
        origin = self.origin = root / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(origin), at=root)
        self.git("init", "-q", "-b", "main", str(self.path), at=root)
        self.git("remote", "add", "origin", str(origin))
        self.git("config", "user.name", "A Colleague")
        self.git("config", "user.email", "colleague@example.test")
        self.commit("base")
        self.git("push", "-q", "-u", "origin", "main")
        self.git("checkout", "-q", "-b", "topic")

    def git(self, *args: str, at: Path | None = None, acting_as: str = "", committing_as: str = "") -> str:
        environment = {**self.environment}
        author, committer = acting_as, committing_as or acting_as
        for role, who in (("AUTHOR", author), ("COMMITTER", committer)):
            if who:
                name, _, email = who.partition(" <")
                environment |= {f"GIT_{role}_NAME": name, f"GIT_{role}_EMAIL": email.rstrip(">")}
        return run_checked(["git", "-C", str(at or self.path), *args], env=environment).stdout.strip()

    def commit(self, name: str, *, acting_as: str = "", committing_as: str = "", message: str = "") -> None:
        (self.path / name).write_text(name, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", message or f"add {name}", acting_as=acting_as, committing_as=committing_as)

    def advance_remote_main(self, name: str, *, acting_as: str = PERSON, message: str = "") -> str:
        """Commit on the remote's main from another clone, so this clone has not seen the new tip."""
        other = self.root / f"other-{name}"
        self.git("clone", "-q", str(self.origin), str(other), at=self.root)
        (other / name).write_text(name, encoding="utf-8")
        self.git("add", name, at=other)
        self.git("commit", "-q", "-m", message or f"add {name}", at=other, acting_as=acting_as)
        self.git("push", "-q", "origin", "main", at=other)
        return self.git("rev-parse", "HEAD", at=other)

    def remote_heads(self) -> tuple[str, ...]:
        listing = self.git("ls-remote", "--heads", "origin")
        return tuple(line.split("\t")[0] for line in listing.splitlines())

    def signatures(self, revision_range: str = "origin/main..HEAD") -> list[str]:
        shown = self.git("log", "--reverse", "--format=%s|%an <%ae>|%cn <%ce>", revision_range)
        return shown.splitlines()


class FactoryRepoCase(TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = FactoryRepo(Path(directory.name))
        environment = patch.dict(os.environ, self.repo.environment, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def declare(self, identity: str = BOT) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", identity)
