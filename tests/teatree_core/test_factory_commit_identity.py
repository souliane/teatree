"""A real commit made as the identity the factory declares is the bot's, whatever the clone's own [user] says."""

import os
import subprocess
from pathlib import Path

import pytest

from teatree.core.push.factory_commit_identity import CommitIdentity
from teatree.utils.git_containment import gated_write

PERSON = "A Colleague <colleague@example.test>"
IDENTITY_NAMES = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
UNSIGNED = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
DECLARED = "Factory Bot <factory-bot@example.test>"


def _declared() -> dict[str, str]:
    return CommitIdentity.parse(DECLARED).env()


def _bot_line(declared: dict[str, str]) -> str:
    author = f"{declared['GIT_AUTHOR_NAME']} <{declared['GIT_AUTHOR_EMAIL']}>"
    committer = f"{declared['GIT_COMMITTER_NAME']} <{declared['GIT_COMMITTER_EMAIL']}>"
    return f"{author}|{committer}"


class _Clone:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "A Colleague")
        self.git("config", "user.email", "colleague@example.test")

    def git(self, *args: str, acting_as: dict[str, str] | None = None) -> str:
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            env={**environment, **UNSIGNED, **(acting_as or {})},
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    def stage(self, name: str) -> None:
        (self.path / name).write_text(name, encoding="utf-8")
        self.git("add", name)

    def commit_as(self, name: str, acting_as: dict[str, str] | None = None) -> None:
        self.stage(name)
        self.git("commit", "-q", "-m", name, acting_as=acting_as)

    def who(self, revision: str = "HEAD") -> str:
        return self.git("log", "-1", "--format=%an <%ae>|%cn <%ce>", revision)


def _person_work_on_a_branch_the_bot_then_moves(clone: _Clone) -> None:
    clone.commit_as("base")
    clone.git("checkout", "-q", "-b", "topic")
    clone.commit_as("person-work")
    clone.git("checkout", "-q", "main")
    clone.commit_as("main-moves")
    clone.git("checkout", "-q", "topic")


def test_a_commit_core_makes_under_the_declared_environment_is_the_bots_as_author_and_committer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = _declared()
    clone = _Clone(tmp_path)
    clone.stage("work")
    for name, value in {**UNSIGNED, **declared}.items():
        monkeypatch.setenv(name, value)

    gated_write.commit(str(tmp_path), "work")

    assert clone.who() == _bot_line(declared)
    assert PERSON not in clone.who()


def test_without_the_environment_the_clones_own_person_is_the_author_and_the_committer(tmp_path: Path) -> None:
    clone = _Clone(tmp_path)

    clone.commit_as("work")

    assert clone.who() == f"{PERSON}|{PERSON}"


def test_a_merge_commit_the_bot_makes_is_the_bots_as_author_and_committer(tmp_path: Path) -> None:
    declared = _declared()
    clone = _Clone(tmp_path)
    _person_work_on_a_branch_the_bot_then_moves(clone)

    clone.git("merge", "-q", "--no-ff", "-m", "merge main", "main", acting_as=declared)

    assert clone.who() == _bot_line(declared)


def test_a_persons_commit_keeps_its_author_through_a_rebase_a_cherry_pick_and_an_amend_and_the_committer_is_the_bot(
    tmp_path: Path,
) -> None:
    declared = _declared()
    bot_committer = f"{declared['GIT_COMMITTER_NAME']} <{declared['GIT_COMMITTER_EMAIL']}>"
    clone = _Clone(tmp_path)
    _person_work_on_a_branch_the_bot_then_moves(clone)

    clone.git("rebase", "-q", "main", acting_as=declared)
    after_rebase = clone.who()
    clone.git("checkout", "-q", "-b", "picked", "main")
    clone.git("cherry-pick", "topic", acting_as=declared)
    after_pick = clone.who()
    clone.git("commit", "-q", "--amend", "--no-edit", acting_as=declared)
    after_amend = clone.who()

    assert [after_rebase, after_pick, after_amend] == [f"{PERSON}|{bot_committer}"] * 3
