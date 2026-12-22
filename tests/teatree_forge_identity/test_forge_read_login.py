"""A project path the resolver serves itself reaches git only through its per-path helper; every other path keeps the stored login."""

import json
import os
import subprocess
from datetime import date
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.forge_identity.agreements import ExceptionRecord
from teatree.forge_identity.forge_read_login import (
    DEFAULT_HELPER,
    GitHubLogin,
    ProjectLogin,
    learn_project_ids,
    push_helper,
)
from teatree.forge_identity.lanes import PushLane
from teatree.ops.models import GitLabProject
from teatree.utils.forge import PUSH_TOKEN_ENV
from tests._factory_store_fakes import fake_venue
from tests._forge_rules_git_kit import SRC, guard_command
from tests._git_login_kit import credential_fill, credential_outcome, isolated_git, write_plain_store_config

PRODUCT = "example-group/example-product"
FACTORY = "example-group/tooling/example-factory"
BOT = "bot-token-canary"
READ = "read-token-canary"


def _unreachable(request: httpx.Request) -> httpx.ConnectError:
    return httpx.ConnectError("no route", request=request)


_HELPER = """#!/bin/sh
printf '%s\\n' "$*" >> "$(dirname "$0")/runs.log"
[ "$2" = get ] && printf 'username=oauth2\\npassword=read-for-%s\\n' "$1"
exit 0
"""


def _hook_clones(*paths: str) -> tuple[ExceptionRecord, ...]:
    return tuple(
        ExceptionRecord(path, frozenset({"hook_clone"}), date.max, "operator", "temporary", "ref") for path in paths
    )


class TestTheGitLoginForAProjectPath(TestCase):
    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.enterContext(isolated_git(self.venue.home))
        helper = self.venue.root / "read-helper"
        helper.write_text(_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        write_plain_store_config(self.venue.home)
        (self.venue.home / ".git-credentials").write_text(f"https://oauth2:{BOT}@gitlab.com\n", encoding="utf-8")
        self.login = ProjectLogin(self.venue.home, helper=str(helper))

    def _install(self, *paths: str) -> None:
        with patch("teatree.forge_identity.forge_read_login.active_exceptions", return_value=_hook_clones(*paths)):
            self.login.materialise()

    def _helper_serves(self, path: str) -> bool:
        return f"password=read-for-{path}" in credential_fill(self.venue.home, f"{path}.git").stdout

    def test_git_asks_the_projects_own_helper_with_or_without_dot_git(self) -> None:
        self._install(PRODUCT)

        plain = credential_fill(self.venue.home, PRODUCT)
        dotted = credential_fill(self.venue.home, f"{PRODUCT}.git")

        assert f"password=read-for-{PRODUCT}" in plain.stdout
        assert f"password=read-for-{PRODUCT}" in dotted.stdout
        assert BOT not in plain.stdout + dotted.stdout

    def test_git_starts_the_helper_for_the_token_only_and_not_for_the_store_and_erase_that_follow(self) -> None:
        self._install(PRODUCT)

        credential_fill(self.venue.home, f"{PRODUCT}.git")
        credential_outcome(self.venue.home, f"{PRODUCT}.git", "approve")
        credential_outcome(self.venue.home, f"{PRODUCT}.git", "reject")

        runs = (self.venue.root / "runs.log").read_text(encoding="utf-8").splitlines()
        assert runs == [f"{PRODUCT} get"]

    def test_every_other_project_keeps_the_stored_login(self) -> None:
        self._install(PRODUCT)

        other = credential_fill(self.venue.home, f"{FACTORY}.git")
        bare = credential_fill(self.venue.home)

        assert f"password={BOT}" in other.stdout
        assert f"password={BOT}" in bare.stdout

    def test_a_second_run_after_the_store_helper_is_added_again_still_hides_the_bot_from_a_product_path(self) -> None:
        self._install(PRODUCT)
        subprocess.run(
            ["git", "config", "--global", "--add", "credential.https://gitlab.com.helper", "store"], check=True
        )
        self._install(PRODUCT)

        filled = credential_fill(self.venue.home, f"{PRODUCT}.git")
        registered = subprocess.run(
            ["git", "config", "--global", "--get-all", "include.path"], capture_output=True, text=True, check=True
        ).stdout.split()

        assert BOT not in filled.stdout
        assert registered == [str(self.login.git_include)]

    def test_no_path_removes_what_an_earlier_run_installed(self) -> None:
        self._install(PRODUCT)
        self._install()

        assert BOT in credential_fill(self.venue.home, f"{PRODUCT}.git").stdout
        assert not self.login.git_include.exists()

    def test_the_include_file_is_private(self) -> None:
        self._install(PRODUCT)

        assert self.login.git_include.stat().st_mode & 0o777 == 0o600


def _projects_answer(ids: dict[str, int]):
    def get(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        encoded = url.rsplit("/projects/", 1)[1]
        for path, project_id in ids.items():
            if path.replace("/", "%2F") == encoded and headers["PRIVATE-TOKEN"] in {BOT, READ}:
                return httpx.Response(200, json={"id": project_id}, request=request)
        return httpx.Response(404, json={"message": "404 Project Not Found"}, request=request)

    return get


class TestTheGitHubLogin(TestCase):
    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.enterContext(isolated_git(self.venue.home))
        write_plain_store_config(self.venue.home)
        stored = self.venue.home / ".git-credentials"
        stored.write_text(f"https://x-access-token:{BOT}@github.com\n", encoding="utf-8")
        self.helper = self.venue.root / "read-helper"
        self.helper.write_text(_HELPER, encoding="utf-8")
        self.helper.chmod(0o755)

    def _fill(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\npath=acme/widget.git\n\n",
            env={"PATH": os.environ["PATH"], "HOME": str(self.venue.home), "GIT_TERMINAL_PROMPT": "0"} | env,
            cwd=self.venue.home,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_github_remote_logs_in_with_its_push_lane_token_else_its_read_login_and_never_the_stored_one(
        self,
    ) -> None:
        GitHubLogin(self.venue.home, helper=str(self.helper)).materialise()
        GitHubLogin(self.venue.home, helper=str(self.helper)).materialise()

        laned = self._fill(FACTORY_GITHUB_PUSH_TOKEN=READ)
        bare = self._fill()

        assert f"username=x-access-token\npassword={READ}" in laned.stdout
        assert "password=read-for-https://github.com/acme/widget.git" in bare.stdout
        assert BOT not in laned.stdout + bare.stdout
        runs = (self.venue.root / "runs.log").read_text(encoding="utf-8").splitlines()
        assert runs == ["https://github.com/acme/widget.git get"]


@pytest.mark.parametrize(("forge", "other"), [("gitlab", "github"), ("github", "gitlab")])
def test_each_forge_s_push_token_has_its_own_variable_and_its_helper_reads_no_other(forge: str, other: str) -> None:
    def helper_prints(variable: str) -> str:
        script = push_helper(forge).removeprefix("!") + " get"
        env = {"PATH": os.environ["PATH"], variable: "a-push-token"}
        return subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, check=False).stdout

    assert PushLane("a-push-token", "lane", forge=forge).env == {PUSH_TOKEN_ENV[forge]: "a-push-token"}
    assert "password=a-push-token" in helper_prints(PUSH_TOKEN_ENV[forge])
    assert helper_prints(PUSH_TOKEN_ENV[other]) == ""


class TestLearningProjectIds(TestCase):
    def test_each_project_is_learnt_under_its_own_token(self) -> None:
        with patch(
            "teatree.forge_identity.forge_read_login.pooled_http.get",
            _projects_answer({PRODUCT: 1001, FACTORY: 10002}),
        ):
            failures = learn_project_ids({PRODUCT: READ, FACTORY: BOT})

        assert failures == []
        assert GitLabProject.objects.path_for("1001") == PRODUCT
        assert GitLabProject.objects.path_for("10002") == FACTORY

    def test_a_project_the_forge_does_not_answer_for_is_reported_and_the_rest_are_still_learnt(self) -> None:
        with patch("teatree.forge_identity.forge_read_login.pooled_http.get", _projects_answer({FACTORY: 10002})):
            failures = learn_project_ids({PRODUCT: READ, FACTORY: BOT})

        assert GitLabProject.objects.path_for("10002") == FACTORY
        assert len(failures) == 1
        assert PRODUCT in failures[0]
        assert READ not in failures[0]

    def test_an_unreachable_forge_is_reported_not_raised(self) -> None:
        def unreachable(url: str, **_: object) -> httpx.Response:
            raise _unreachable(httpx.Request("GET", url))

        with patch("teatree.forge_identity.forge_read_login.pooled_http.get", unreachable):
            failures = learn_project_ids({PRODUCT: READ})

        assert len(failures) == 1
        assert json.dumps(failures).count(READ) == 0


class TestTheLoginThroughThePrivilegedGit(TestCase):
    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.enterContext(isolated_git(self.venue.home))
        helper = self.venue.root / "read-helper"
        helper.write_text(_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        with patch("teatree.forge_identity.forge_read_login.active_exceptions", return_value=_hook_clones(PRODUCT)):
            ProjectLogin(self.venue.home, helper=str(helper)).materialise()

    def _guarded_fill(self, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*guard_command(self.venue.home), "credential", "fill"],
            input=f"protocol=https\nhost=gitlab.com\npath={PRODUCT}.git\n\n",
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(SRC),
                "GIT_TERMINAL_PROMPT": "0",
                **extra,
            },
            cwd=self.venue.home,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_push_credential_the_identity_chose_reaches_git_through_the_guard(self) -> None:
        filled = self._guarded_fill({"FACTORY_GITLAB_PUSH_TOKEN": "the-push-token"})

        assert filled.returncode == 0, filled.stderr
        assert "password=the-push-token" in filled.stdout

    def test_without_a_push_credential_the_path_helper_answers_through_the_guard(self) -> None:
        filled = self._guarded_fill({})

        assert filled.returncode == 0, filled.stderr
        assert f"password=read-for-{PRODUCT}" in filled.stdout


def test_the_default_helper_is_named_by_an_absolute_path() -> None:
    assert DEFAULT_HELPER.split()[0].startswith("/")
    assert DEFAULT_HELPER.split()[0].endswith("/t3")
