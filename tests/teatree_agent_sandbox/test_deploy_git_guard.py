"""The init and admin containers run git on volumes the worker writes: nothing a planted repository carries may execute there."""

import functools
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.agent_sandbox.git_guard import trusted_environment
from teatree.agent_sandbox.git_guard_deployment import HELPER_SETTINGS, GuardDeployment
from teatree.deploy_layout import BASE_DOCKERFILE, GUARDED_PATH, IMAGE_HOME, PRIV_BIN, RUNTIME_DOCKERFILE
from teatree.utils.host_os import running_in_a_container
from tests._git_guard_environment import HOOKS_DIR, guard_environment
from tests._test_home import home_under

IMAGE_HOME_BIN = f"{IMAGE_HOME}/.local/bin"
UBUNTU_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
REPO = Path(__file__).resolve().parents[2]
_IDENTITY = {
    "GIT_AUTHOR_NAME": "guard-test",
    "GIT_AUTHOR_EMAIL": "guard-test@invalid",
    "GIT_COMMITTER_NAME": "guard-test",
    "GIT_COMMITTER_EMAIL": "guard-test@invalid",
}


@functools.cache
def _dockerfile() -> str:
    return "\n".join((REPO / name).read_text(encoding="utf-8") for name in (BASE_DOCKERFILE, RUNTIME_DOCKERFILE))


def _image_path() -> str:
    (declared,) = re.findall(r'^ENV PATH="([^"]*)"', _dockerfile(), flags=re.MULTILINE)
    return declared.replace("${PATH}", UBUNTU_PATH)


class TestTheGuardedPathAndSettings:
    def test_the_system_directories_come_before_the_home_bin_the_worker_can_write(self) -> None:
        path = GUARDED_PATH.split(":")

        assert path.index("/usr/bin") < path.index(IMAGE_HOME_BIN)
        assert path.index("/opt/factory/venv/bin") < path.index("/usr/bin")

    def test_the_image_default_path_puts_the_home_bin_first_so_the_guarded_path_is_what_changes_it(self) -> None:
        assert _image_path().split(":").index(IMAGE_HOME_BIN) < _image_path().split(":").index("/usr/bin")

    def test_the_names_the_manifests_carry_are_among_the_settings_the_wrapper_reads_from_the_container(self) -> None:
        assert {"FACTORY_ROLE", "DJANGO_SETTINGS_MODULE"} <= HELPER_SETTINGS

    def test_the_helper_reads_its_secrets_from_the_mounted_directory_and_no_store_selector(self) -> None:
        assert "FACTORY_SECRET_DIR" in HELPER_SETTINGS
        assert not {"FACTORY_SECRET_STORE", "FACTORY_MASTER_KEY_SECRET"} & HELPER_SETTINGS

    @pytest.mark.parametrize("role", ["init", "admin"])
    def test_the_helper_runs_as_a_container_by_its_role_on_a_venue_without_dockerenv(
        self, tmp_path: Path, role: str
    ) -> None:
        settings = {
            "FACTORY_ROLE": role,
            "DJANGO_SETTINGS_MODULE": "teatree.settings",
        }
        deployment = GuardDeployment(home=tmp_path, helper_settings=settings)
        helper_environment = trusted_environment({"PATH": UBUNTU_PATH}, deployment)

        assert running_in_a_container((tmp_path / "no-dockerenv",), env=helper_environment)

    def test_the_launcher_fixes_the_source_tree_and_drops_every_python_variable_of_the_caller(self) -> None:
        launcher = (REPO / PRIV_BIN / "git").read_text(encoding="utf-8")

        assert "export PYTHONPATH=/src/src" in launcher
        assert 'unset "$name"' in launcher
        assert "FACTORY_SRC_DIR" not in launcher
        assert "$PYTHONPATH" not in launcher


class TestTheHooksDirectoryTheGuardPointsAt:
    def test_the_image_creates_it_empty_and_root_owned_with_no_write_bit_before_it_drops_to_the_factory_user(
        self,
    ) -> None:
        created = f"install -d -o root -g root -m 0555 {HOOKS_DIR}"

        dockerfile = _dockerfile()

        assert created in dockerfile
        assert dockerfile.index(created) < dockerfile.index("\nUSER factory")


def _plant_fsmonitor(repo: Path, _home: Path, marker: Path) -> list[str]:
    script = repo.parent / "fsmonitor.sh"
    script.write_text(f"#!/bin/sh\necho fsmonitor >> {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(script))
    return ["status"]


def _hook(directory: Path, name: str, marker: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    hook = directory / name
    hook.write_text(f"#!/bin/sh\necho {name} >> {marker}\n", encoding="utf-8")
    hook.chmod(0o755)


def _plant_post_checkout(repo: Path, _home: Path, marker: Path) -> list[str]:
    _hook(repo / ".git" / "hooks", "post-checkout", marker)
    return ["checkout", "-b", "feature"]


def _plant_pre_commit(repo: Path, _home: Path, marker: Path) -> list[str]:
    _hook(repo / ".git" / "hooks", "pre-commit", marker)
    (repo / "change.txt").write_text("change\n", encoding="utf-8")
    _git(repo, "add", "change.txt")
    return ["commit", "-m", "change"]


def _plant_repo_config_hooks_path(repo: Path, _home: Path, marker: Path) -> list[str]:
    _hook(repo.parent / "planted-hooks", "pre-commit", marker)
    _git(repo, "config", "core.hooksPath", str(repo.parent / "planted-hooks"))
    (repo / "change.txt").write_text("change\n", encoding="utf-8")
    _git(repo, "add", "change.txt")
    return ["commit", "-m", "change"]


def _plant_template_hook(repo: Path, home: Path, marker: Path) -> list[str]:
    _hook(repo.parent / "templates" / "hooks", "post-checkout", marker)
    (home / ".gitconfig").write_text(f"[init]\n\ttemplateDir = {repo.parent / 'templates'}\n", encoding="utf-8")
    return ["clone", str(repo), str(repo.parent / "cloned")]


def _plant_reference_transaction(repo: Path, _home: Path, marker: Path) -> list[str]:
    _hook(repo / ".git" / "hooks", "reference-transaction", marker)
    return ["update-ref", "refs/heads/moved", "HEAD"]


PLANTS: dict[str, Callable[[Path, Path, Path], list[str]]] = {
    "a repository fsmonitor on status": _plant_fsmonitor,
    "a post-checkout hook on checkout": _plant_post_checkout,
    "a pre-commit hook on commit": _plant_pre_commit,
    "a hooksPath in the repository config on commit": _plant_repo_config_hooks_path,
    "a template-directory hook on clone": _plant_template_hook,
    "a reference-transaction hook on update-ref": _plant_reference_transaction,
}


def _base_environment(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C",
        **_IDENTITY,
    }


def _git(repo: Path, *args: str, environment: dict[str, str] | None = None) -> None:
    home = repo.parent / "home"
    subprocess.run(
        ["git", "-C", str(repo), *args],
        env=environment or _base_environment(home),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )


def _fire(plant: Callable[[Path, Path, Path], list[str]], root: Path, guard: dict[str, str] | None) -> bool:
    root.mkdir()
    home = home_under(root)
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "first")
    marker = root / "fired"
    command = plant(repo, home, marker)
    subprocess.run(
        ["git", "-C", str(repo), *command] if command[0] != "clone" else ["git", *command],
        env={**_base_environment(home), **(guard or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return marker.exists()


@pytest.fixture
def empty_hooks_directory(tmp_path: Path) -> Path:
    hooks = tmp_path / "guard-hooks"
    hooks.mkdir()
    hooks.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return hooks


class TestAPlantedRepositoryDoesNotRunUnderTheGuard:
    @pytest.mark.parametrize("plant", PLANTS, ids=list(PLANTS))
    def test_it_fires_without_the_guard_and_not_under_the_environment_init_and_admin_get(
        self, tmp_path: Path, empty_hooks_directory: Path, plant: str
    ) -> None:
        fired = {
            "no guard": _fire(PLANTS[plant], tmp_path / "control", None),
            "guarded": _fire(
                PLANTS[plant],
                tmp_path / "guarded",
                guard_environment(str(empty_hooks_directory)),
            ),
        }

        assert fired == {"no guard": True, "guarded": False}


class TestAGitPlantedInTheHomeBin:
    def _resolved(self, path: str) -> str:
        return subprocess.run(
            ["sh", "-c", "command -v git"], env={"PATH": path}, capture_output=True, text=True, check=True
        ).stdout.strip()

    def test_it_is_found_under_the_image_default_path_and_not_under_the_guarded_one(self, tmp_path: Path) -> None:
        home_bin = tmp_path / "home" / ".local" / "bin"
        home_bin.mkdir(parents=True)
        planted = home_bin / "git"
        planted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        planted.chmod(0o755)
        guarded = GUARDED_PATH

        under_image = self._resolved(_image_path().replace(IMAGE_HOME, str(tmp_path / "home")))
        under_guard = self._resolved(guarded.replace(IMAGE_HOME, str(tmp_path / "home")))

        assert under_image == str(planted)
        assert under_guard == shutil.which("git", path=guarded.replace(IMAGE_HOME, str(tmp_path / "home")))
        assert under_guard != str(planted)
