"""A ruled GitLab remote served by a local bare repository: the configured URL stays gitlab.com, `insteadOf` redirects it."""

import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import unquote

import pytest

from teatree.agent_sandbox.git_guard_deployment import GuardDeployment
from teatree.config.repos_row import RowRead
from tests._declared_repos import FACTORY_ACTIONS, RULED_ACTIONS, entry, row_of
from tests._ruled_repos_kit import SCENE_COLLEAGUES
from tests._test_home import home_under

SRC = Path(__file__).resolve().parents[1] / "src"
REAL_GIT = shutil.which("git") or "/usr/bin/git"
RULED_URL = "https://gitlab.com/example-group/example-product.git"
FACTORY_URL = "https://gitlab.com/example-group/tooling/example-factory.git"
_LAUNCH = (
    "import json, sys; from pathlib import Path; from teatree.agent_sandbox import git_guard; "
    "from teatree.agent_sandbox.git_guard_deployment import GuardDeployment; "
    "from teatree.config.repos_row import RowRead; "
    "given = json.loads(sys.argv[1]); "
    "sys.exit(git_guard.main(sys.argv[2:], deployment=GuardDeployment(home=Path(given['home']), "
    "real_git=given['real_git'], helper_settings=given['helper_settings'], forge_api=given['forge_api'], "
    "declarations=lambda env: RowRead(given['row'], readable=True))))"
)
UNREADABLE = "the forge answers 404 for this project"
#: The ``repos`` row the guard is given: the scene's colleague repositories with their protected CI files.
SCENE_ROW = row_of(
    *(
        entry(project.rpartition("/")[2], project, actions=list(RULED_ACTIONS), **details)
        for project, details in SCENE_COLLEAGUES.items()
    ),
    entry(
        "factory", FACTORY_URL.removeprefix("https://gitlab.com/").removesuffix(".git"), actions=list(FACTORY_ACTIONS)
    ),
)
DEFAULT_TABLE = "default"


def _scene_declarations(_env: Mapping[str, str]) -> RowRead:
    return RowRead(SCENE_ROW, readable=True)


class _CiPathAnswers(BaseHTTPRequestHandler):
    tables: ClassVar[dict[str, dict[str, object]]] = {DEFAULT_TABLE: {}}

    def do_GET(self) -> None:
        _, table, *_, project = self.path.split("/")
        answers = self.tables.get(table, {})
        value = answers.get(unquote(project))
        status, body = (
            (404, {"message": "404 Project Not Found"}) if value == UNREADABLE else (200, {"ci_config_path": value})
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *_: object) -> None:
        return


@functools.cache
def forge_api_base() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CiPathAnswers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


forge_api_base()  # serves for the whole process from import, so it is no test's thread


def guard_command(
    home: Path,
    *,
    real_git: str = REAL_GIT,
    table: str = DEFAULT_TABLE,
    helper_settings: dict[str, str] | None = None,
    row: Mapping[str, object] = SCENE_ROW,
) -> list[str]:
    """The guard as the deployment starts it: the home, the git binary, the helper settings and the forge API are given, not read from the caller."""
    given = {
        "home": str(home),
        "real_git": real_git,
        "helper_settings": helper_settings or {},
        "forge_api": f"{forge_api_base()}/{table}/api/v4",
        "row": row,
    }
    return [sys.executable, "-P", "-S", "-c", _LAUNCH, json.dumps(given)]


IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}
CI_FILE = ".gitlab-ci.yml"


@dataclass(frozen=True, slots=True)
class Forge:
    root: Path
    url: str
    ci_config_paths: dict[str, object] = field(default_factory=dict)
    transport_env: dict[str, str] = field(default_factory=dict)

    @property
    def table(self) -> str:
        return self.root.name

    @property
    def project(self) -> str:
        return self.url.removeprefix("https://gitlab.com/").removesuffix(".git")

    @property
    def remote(self) -> Path:
        return self.root / "remote.git"

    @property
    def clone(self) -> Path:
        return self.root / "clone"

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
            "PYTHONPATH": str(SRC),
            **IDENTITY,
            **self.transport_env,
        }

    def deployment(self, *, real_git: str = REAL_GIT) -> GuardDeployment:
        """The in-process guard's deployment: the same home, forge API and ``repos`` row :func:`guard_command` gives."""
        return GuardDeployment(
            home=self.home,
            real_git=real_git,
            helper_settings=self.transport_env,
            forge_api=f"{forge_api_base()}/{self.table}/api/v4",
            declarations=_scene_declarations,
        )

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = subprocess.run(
            [REAL_GIT, *args], cwd=cwd or self.clone, env=self.env, capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def guarded(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
        real_git: str = REAL_GIT,
        helper_settings: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                *guard_command(
                    self.home,
                    real_git=real_git,
                    table=self.table,
                    helper_settings={**self.transport_env, **(helper_settings or {})},
                ),
                *args,
            ],
            cwd=self.clone,
            env={**self.env, **(extra_env or {})},
            capture_output=True,
            text=True,
            check=False,
        )

    def guard_shim(self, directory: Path, *, row: Mapping[str, object] = SCENE_ROW) -> Path:
        """A ``git`` in *directory* running the guard on *row*: first on ``PATH``, it guards every push.

        An address read skips the guard's routing to the fixture remote, so it names the forge as a real checkout does.
        """
        directory.mkdir()
        shim = directory / "git"
        command = guard_command(self.home, table=self.table, row=row, helper_settings=self.transport_env)
        address_read = f'case " $* " in *" get-url "* | *" --get-url "*) exec {shlex.quote(REAL_GIT)} "$@" ;; esac'
        shim.write_text(f'#!/bin/sh\n{address_read}\nexec {shlex.join(command)} "$@"\n')
        shim.chmod(0o755)
        return shim

    def remote_state(self) -> str:
        return self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.remote)

    def commit(self, path: str, text: str, message: str = "change") -> str:
        target = self.clone / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def checkout_new(self, branch: str, start: str = "master") -> None:
        self.git("checkout", "-q", "-b", branch, start)


def report_the_forge_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git names a remote by its configured forge URL, as a real checkout does; transfers still follow ``insteadOf``."""
    real_popen = subprocess.Popen

    def popen(cmd: Sequence[str], *args: Any, env: Mapping[str, str] | None = None, **kwargs: Any) -> Any:
        if not isinstance(cmd, str) and {"get-url", "--get-url"} & set(cmd):
            env = {**(os.environ if env is None else env), "GIT_CONFIG_GLOBAL": os.devnull}
        return real_popen(cmd, *args, env=env, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)


def build_forge(root: Path, url: str = RULED_URL) -> Forge:
    forge = Forge(root, url)
    _CiPathAnswers.tables[forge.table] = forge.ci_config_paths
    home_under(root)
    forge.global_config.write_text(f'[url "{forge.remote}"]\n\tinsteadOf = {url}\n', encoding="utf-8")
    subprocess.run([REAL_GIT, "init", "-q", "-b", "master", "--bare", str(forge.remote)], check=True)
    subprocess.run([REAL_GIT, "init", "-q", "-b", "master", str(forge.clone)], check=True)
    forge.git("remote", "add", "origin", url)
    forge.commit(CI_FILE, "stages: [build]\n", "first")
    forge.commit("src/a.py", "a = 1\n")
    forge.git("push", "-q", "origin", "master")
    forge.git("push", "-q", "origin", "master:refs/heads/factory/9-keep")
    forge.git("tag", "v0")
    forge.git("push", "-q", "origin", "v0")
    return forge
