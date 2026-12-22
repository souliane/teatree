"""A test serves Git over a fake SSH transport through ``tests/_ssh_forge.py`` alone, inside the folder it names."""

import os
import subprocess
from pathlib import Path

from tests._forge_rules_git_kit import REAL_GIT
from tests._ssh_forge import ssh_forge_env
from tests.conformance._src_tree import REPO_ROOT, python_files

HOME = "tests/_ssh_forge.py"
_SPLITS_THE_SSH_COMMAND = "shlex.split(" + "sys.argv[-1])"


def test_only_the_home_writes_an_ssh_service_transport() -> None:
    writers = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in python_files(REPO_ROOT / "tests")
        if _SPLITS_THE_SSH_COMMAND in path.read_text(encoding="utf-8")
    }

    assert writers == {HOME}


def test_an_address_is_served_inside_the_root_and_one_climbing_out_of_it_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "forge"
    root.mkdir()
    for bare in (root / "group" / "app.git", tmp_path / "outside.git"):
        subprocess.run([REAL_GIT, "init", "-q", "--bare", str(bare)], check=True)
    env = {**os.environ, **ssh_forge_env(root)}

    def served(address: str) -> bool:
        return (
            subprocess.run([REAL_GIT, "ls-remote", address], env=env, capture_output=True, check=False).returncode == 0
        )

    assert served("git@example.test:group/app.git")
    assert served("ssh://git@example.test/group/app.git")
    assert not served("git@example.test:../outside.git")
