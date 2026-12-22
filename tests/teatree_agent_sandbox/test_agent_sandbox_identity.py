"""The user an agent child runs as, and the proof that this user cannot write the runner's socket directory."""

import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.agent_sandbox import identity
from teatree.agent_sandbox.identity import ChildIdentity, SeparationError

ME = ChildIdentity(uid=os.getuid(), gid=os.getgid())
ANOTHER_USER = ChildIdentity(uid=64321, gid=64322)
SAME_GROUP_ANOTHER_USER = ChildIdentity(uid=64321, gid=os.getgid())


class TestWhoCanWriteADirectory:
    @pytest.mark.parametrize(
        ("mode", "who", "can_write"),
        [
            (0o755, ME, True),
            (0o555, ME, False),
            (0o755, ANOTHER_USER, False),
            (0o775, SAME_GROUP_ANOTHER_USER, True),
            (0o755, SAME_GROUP_ANOTHER_USER, False),
            (0o757, ANOTHER_USER, True),
        ],
    )
    def test_the_owner_bit_the_group_bit_or_the_other_bit_decides_by_who_the_user_is(
        self, tmp_path: Path, mode: int, who: ChildIdentity, *, can_write: bool
    ) -> None:
        directory = tmp_path / "slot"
        directory.mkdir()
        directory.chmod(mode)

        assert who.can_write(directory) is can_write

    def test_a_directory_the_user_cannot_write_is_accepted(self, tmp_path: Path) -> None:
        ANOTHER_USER.require_cannot_write(tmp_path)

    def test_a_directory_that_is_not_there_is_refused_not_assumed_safe(self, tmp_path: Path) -> None:
        with pytest.raises(SeparationError, match="cannot be read"):
            ANOTHER_USER.require_cannot_write(tmp_path / "missing")


class TestTheUserTheChildRunsAs:
    def test_it_is_looked_up_by_name(self) -> None:
        assert ChildIdentity.of_user(pwd.getpwuid(os.getuid()).pw_name) == ME

    def test_a_name_with_no_account_is_refused_so_the_runner_never_starts_without_one(self) -> None:
        with pytest.raises(SeparationError, match="no-such-agent-user"):
            ChildIdentity.of_user("no-such-agent-user")

    def test_the_child_is_started_as_that_user_and_that_group_with_no_other_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(identity.os, "geteuid", lambda: 0)

        assert ANOTHER_USER.popen_arguments() == {"user": 64321, "group": 64322, "extra_groups": []}

    def test_a_runner_that_is_not_root_cannot_drop_groups_so_it_asks_only_for_the_switch_the_kernel_will_refuse(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(identity.os, "geteuid", lambda: 1000)

        assert ANOTHER_USER.popen_arguments() == {"user": 64321, "group": 64322}


class TestARunWritesNoCoreFile:
    def test_every_process_started_after_the_limit_inherits_a_zero_core_size(self) -> None:
        child = "import resource; print(*resource.getrlimit(resource.RLIMIT_CORE))"
        program = (
            "import subprocess, sys\n"
            "from teatree.agent_sandbox.identity import forbid_core_files\n"
            "forbid_core_files()\n"
            f"subprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
        )

        started = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=True)

        assert started.stdout.split() == ["0", "0"]

    def test_only_this_module_sets_the_core_size_limit(self) -> None:
        src = Path(identity.__file__).resolve().parents[1]
        setters = sorted(
            path.relative_to(src).as_posix()
            for path in src.rglob("*.py")
            if "RLIMIT_CORE" in path.read_text(encoding="utf-8")
        )

        assert setters == ["agent_sandbox/identity.py"]
