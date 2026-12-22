"""prek in a slot installs the hook repositories a project's default branch pins, from mirrors the worker fetched."""

import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from teatree.agent_sandbox.env_scope import RUNS_DIR_SETTING
from teatree.agent_sandbox.home import seed_home
from teatree.agent_sandbox.hook_mirrors import mirror_hook_repos
from teatree.core.overlay_loader import get_overlay
from teatree.forge_identity.forge_auth import GITLAB_HOST
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.git_run import git_env_without_overrides, run_with_status
from teatree.utils.prek_config import HOOK_CONFIG
from teatree.utils.run import CompletedProcess

OWNED_GROUP = "example-group"
HOOK_PROJECT = f"{OWNED_GROUP}/hook-repo"
FORGE = "https://gitlab.com"
TARGET = "refs/remotes/origin/main"
PROJECT = "example-group/example-product"


def _git(*args: str, cwd: Path) -> str:
    git = shutil.which("git") or "git"
    return subprocess.run(
        [git, "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=git_env_without_overrides(),
        check=True,
    ).stdout.strip()


def _config(url: str, rev: str) -> str:
    return f"repos:\n  - repo: {url}\n    rev: {rev}\n    hooks:\n      - id: noop\n"


def _prek_toml(url: str, rev: str, *, multiline: bool = False) -> str:
    hook = '{\n  id = "noop",\n}' if multiline else '{ id = "noop" }'
    return f'[[repos]]\nrepo = "{url}"\nrev = "{rev}"\nhooks = [{hook}]\n'


@dataclass(frozen=True, slots=True)
class Box:
    root: Path
    rev: str
    served: dict[str, str | int] = field(default_factory=dict)
    requested: list[str] = field(default_factory=list)

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    def checkout(self, target_config: str, branch_config: str | None = None, *, name: str = HOOK_CONFIG) -> Path:
        work_tree = self.root / f"checkout-{len(list(self.root.glob('checkout-*')))}"
        work_tree.mkdir()
        _git("init", "-q", "-b", "main", ".", cwd=work_tree)
        (work_tree / name).write_text(target_config, encoding="utf-8")
        self.served[name] = target_config
        _git("add", ".", cwd=work_tree)
        _git("commit", "-q", "-m", "target", cwd=work_tree)
        _git("update-ref", TARGET, "HEAD", cwd=work_tree)
        if branch_config is not None:
            _git("checkout", "-q", "-b", "agent", cwd=work_tree)
            (work_tree / name).write_text(branch_config, encoding="utf-8")
            _git("commit", "-q", "-am", "agent", cwd=work_tree)
        return work_tree

    def slot_env(self) -> dict[str, str]:
        home = self.root / "slot-home"
        home.mkdir(exist_ok=True)
        seed_home(self.root / "no-templates", home)
        return {
            **git_env_without_overrides(),
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            "PREK_HOME": str(self.root / "prek"),
            RUNS_DIR_SETTING: str(self.runs),
        }

    def assert_installs_offline(self, checkout: Path) -> None:
        installed = subprocess.run(
            [shutil.which("prek") or "prek", "install-hooks"],
            cwd=checkout,
            env=self.slot_env(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert installed.returncode == 0, installed.stdout + installed.stderr

    def _forge_api(self, url: str, **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        self.requested.append(request.url.path.split("/")[-2])
        for name, reply in self.served.items():
            if url.endswith(f"projects/{quote(PROJECT, safe='')}/repository/files/{quote(name, safe='')}/raw?ref=HEAD"):
                if isinstance(reply, int):
                    return httpx.Response(reply, request=request)
                return httpx.Response(200, text=reply, request=request)
        return httpx.Response(404, json={}, request=request)

    @contextmanager
    def worker(self) -> Iterator[None]:
        with (
            patch("teatree.agent_sandbox.bot_forge_read.factory_bot_token", return_value="factory"),
            patch("teatree.forge_client.pool.api.get", side_effect=self._forge_api),
        ):
            yield

    def mirror(self) -> None:
        with self.worker():
            mirror_hook_repos(PROJECT)

    def fetches(self) -> list[list[str]]:
        with patch("teatree.agent_sandbox.hook_mirrors.run_with_status", wraps=run_with_status) as git:
            self.mirror()
        return [call.kwargs["args"] for call in git.call_args_list if "fetch" in call.kwargs["args"]]


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    forge = tmp_path / "forge" / f"{HOOK_PROJECT}.git"
    forge.mkdir(parents=True)
    _git("init", "-q", "-b", "main", ".", cwd=forge)
    manifest = "- id: noop\n  name: noop\n  entry: 'true'\n  language: system\n"
    (forge / ".pre-commit-hooks.yaml").write_text(manifest, encoding="utf-8")
    _git("add", ".", cwd=forge)
    _git("commit", "-q", "-m", "hooks", cwd=forge)
    worker_home = tmp_path / "worker-home"
    worker_home.mkdir()
    (worker_home / ".gitconfig").write_text(
        f'[url "file://{tmp_path / "forge"}/"]\n\tinsteadOf = {FORGE}/\n'
        '[protocol]\n\tallow = never\n[protocol "file"]\n\tallow = always\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(worker_home))
    monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "owned_repos", {GITLAB_HOST: [OWNED_GROUP]})
    monkeypatch.setenv(RUNS_DIR_SETTING, str(tmp_path / "runs"))
    return Box(tmp_path, _git("rev-parse", "HEAD", cwd=forge))


class TestAHookRepositoryTheDefaultBranchPins:
    @pytest.mark.parametrize("url", [f"{FORGE}/{HOOK_PROJECT}", f"{FORGE}/{HOOK_PROJECT}.git"])
    @pytest.mark.parametrize(
        ("lookups", "pinning"),
        [
            (["prek.toml"], _prek_toml),
            pytest.param(["prek.toml"], partial(_prek_toml, multiline=True), id="toml-multiline"),
            (["prek.toml", HOOK_CONFIG], _config),
            (["prek.toml", HOOK_CONFIG, ".pre-commit-config.yml"], _config),
        ],
    )
    def test_prek_in_a_seeded_slot_installs_it_offline_from_the_worker_mirror(
        self, box: Box, url: str, lookups: list[str], pinning: Callable[[str, str], str]
    ) -> None:
        checkout = box.checkout(pinning(url, box.rev), name=lookups[-1])

        box.mirror()
        box.assert_installs_offline(checkout)
        assert box.requested == lookups

    @pytest.mark.parametrize("spelling", ["1.00", "'1.00'"])
    def test_a_yaml_revision_preserves_the_git_tag_spelling(self, box: Box, spelling: str) -> None:
        _git("tag", "1.00", cwd=box.root / "forge" / f"{HOOK_PROJECT}.git")
        checkout = box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", spelling))

        box.mirror()
        box.assert_installs_offline(checkout)

    def test_only_the_mirrored_project_is_redirected_in_a_slot_and_any_other_forge_url_goes_direct(
        self, box: Box
    ) -> None:
        box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))
        box.mirror()

        def resolved(url: str) -> str:
            asked = ["git", "ls-remote", "--get-url", url]
            return subprocess.run(asked, env=box.slot_env(), capture_output=True, text=True, check=True).stdout.strip()

        assert resolved(f"{FORGE}/{HOOK_PROJECT}") == f"file://{box.runs}/hook-mirrors/{HOOK_PROJECT}"
        assert resolved(f"{FORGE}/{HOOK_PROJECT}.git") == f"file://{box.runs}/hook-mirrors/{HOOK_PROJECT}.git"
        assert resolved(f"{FORGE}/elsewhere-group/hooks") == f"{FORGE}/elsewhere-group/hooks"
        assert resolved(f"{FORGE}/{HOOK_PROJECT}2") == f"{FORGE}/{HOOK_PROJECT}2"
        assert resolved(f"{FORGE}/{HOOK_PROJECT}-other.git") == f"{FORGE}/{HOOK_PROJECT}-other.git"
        assert resolved(f"{FORGE}/example-group/example-product.git") == f"{FORGE}/example-group/example-product.git"

    def test_a_repository_it_cannot_fetch_is_returned_as_lasting(self, box: Box) -> None:
        box.checkout(_config(f"{FORGE}/example-group/absent", box.rev))

        with box.worker():
            unmirrored = mirror_hook_repos(PROJECT)

        assert [(missing.project, missing.lasting) for missing in unmirrored] == [("example-group/absent", True)]

    @pytest.mark.parametrize(
        ("refusal", "lasting"),
        [
            ("fatal: could not read Username for 'https://gitlab.com': terminal prompts disabled", False),
            ("fatal: Authentication failed for 'https://gitlab.com/example-group/hook-repo.git/'", True),
        ],
    )
    def test_only_a_fetch_no_credential_reached_is_tried_again(self, box: Box, refusal: str, *, lasting: bool) -> None:
        box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))

        def git(
            *, repo: str, args: list[str], env: dict[str, str] | None = None, timeout: float | None = None
        ) -> CompletedProcess[str]:
            refused = CompletedProcess(args, 128, "", refusal)
            return refused if "fetch" in args else run_with_status(repo=repo, args=args, env=env, timeout=timeout)

        with box.worker(), patch("teatree.agent_sandbox.hook_mirrors.run_with_status", side_effect=git):
            unmirrored = mirror_hook_repos(PROJECT)

        assert [(missing.project, missing.lasting) for missing in unmirrored] == [(HOOK_PROJECT, lasting)]

    def test_a_mirror_that_holds_the_pinned_revision_is_not_fetched_again(self, box: Box) -> None:
        box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))
        box.mirror()

        assert box.fetches() == []


class TestWhatTheWorkerNeverFetches:
    def test_a_hook_repository_only_the_agents_branch_names(self, box: Box) -> None:
        box.checkout("repos: []\n", branch_config=_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))

        assert box.fetches() == []
        assert not box.runs.exists()

    @pytest.mark.parametrize(
        "url",
        [
            f"https://elsewhere.example/{HOOK_PROJECT}",
            f"https://gitlab.com.elsewhere.example/{HOOK_PROJECT}",
            f"https://someone@gitlab.com/{HOOK_PROJECT}",
            f"https://gitlab.com:8443/{HOOK_PROJECT}",
            f"http://gitlab.com/{HOOK_PROJECT}",
            "https://gitlab.com/../outside",
        ],
    )
    def test_a_repository_that_is_not_on_the_forge_host(self, box: Box, url: str) -> None:
        box.checkout(_config(url, box.rev))

        assert box.fetches() == []

    @pytest.mark.parametrize(("token", "named"), [("", "BotTokenMissingError"), ("factory", "HTTP 404")])
    def test_a_hook_config_the_forge_does_not_give_and_the_log_names_why(
        self, box: Box, caplog: pytest.LogCaptureFixture, token: str, named: str
    ) -> None:
        with (
            patch("teatree.agent_sandbox.bot_forge_read.factory_bot_token", return_value=token),
            patch("teatree.forge_client.pool.api.get", side_effect=box._forge_api),
        ):
            mirror_hook_repos(PROJECT)

        assert not box.runs.exists()
        assert named in caplog.text

    def test_a_server_error_reading_prek_toml_stops_before_a_served_yaml_config(
        self, box: Box, caplog: pytest.LogCaptureFixture
    ) -> None:
        box.served["prek.toml"] = 500
        box.served[HOOK_CONFIG] = _config(f"{FORGE}/{HOOK_PROJECT}", box.rev)

        box.mirror()

        assert not box.runs.exists()
        assert "HTTP 500" in caplog.text

    def test_a_revision_that_reads_as_an_option(self, box: Box) -> None:
        box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", "--upload-pack=x"))

        assert box.fetches() == []


PLANTED = "example-group/planted"


def _planted_commit(checkout: Path, box: Box) -> str:
    (checkout / ".pre-commit-config.yaml").write_text(_config(f"{FORGE}/{PLANTED}", box.rev), encoding="utf-8")
    _git("add", ".", cwd=checkout)
    return _git("commit-tree", _git("write-tree", cwd=checkout), "-m", "planted", cwd=checkout)


def _fetched_projects(fetches: list[list[str]]) -> str:
    return " ".join(word for args in fetches for word in args)


class TestTheCheckoutCannotChooseWhatTheWorkerFetches:
    def test_a_replace_ref_in_the_checkout(self, box: Box) -> None:
        checkout = box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))
        _git("replace", _git("rev-parse", TARGET, cwd=checkout), _planted_commit(checkout, box), cwd=checkout)

        assert PLANTED not in _fetched_projects(box.fetches())

    def test_a_rewritten_remote_ref_in_the_checkout(self, box: Box) -> None:
        checkout = box.checkout(_config(f"{FORGE}/{HOOK_PROJECT}", box.rev))
        _git("update-ref", TARGET, _planted_commit(checkout, box), cwd=checkout)

        assert PLANTED not in _fetched_projects(box.fetches())

    def test_a_project_outside_the_owned_groups_and_the_log_names_it(
        self, box: Box, caplog: pytest.LogCaptureFixture
    ) -> None:
        box.checkout(_config(f"{FORGE}/elsewhere-group/hooks", box.rev))

        assert box.fetches() == []
        assert f"{PROJECT} pins {FORGE}/elsewhere-group/hooks, which is not an owned repository" in caplog.text

    def test_a_hook_repository_on_another_host_is_dropped_without_a_warning(
        self, box: Box, caplog: pytest.LogCaptureFixture
    ) -> None:
        box.checkout(_config("https://github.com/acme/hooks", box.rev))

        assert box.fetches() == []
        assert "not an owned repository" not in caplog.text
