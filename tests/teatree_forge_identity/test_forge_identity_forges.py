"""The ladder asks each forge alike: the bot when it can, else the person's own token, all a personal instance has."""

import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from teatree.core.models import OperatorIdentity
from teatree.forge_identity import Action, Kind, Refusal, lanes, resolve
from teatree.forge_identity.lanes import direct_token, push_lane
from teatree.ops.models import ForgeWrite
from teatree.seam_default.credentials import APP_READ_ACCOUNT, BotCredential
from teatree.utils.forge import PUSH_TOKEN_ENV
from teatree.utils.git_read_login import read_login_env
from teatree.utils.secrets import SecretStoreError
from tests._forge_identity_kit import CANARY, IdentityCase

REPO = "example-owner/example-repo"
FORGES = ("gitlab", "github")
GIT_LOGIN = {"gitlab": "username=oauth2\n", "github": "username=x-access-token\n"}
PERSON = {"gitlab": "operator", "github": "example-person"}


def _bot_token(forge: str) -> str:
    return f"{forge}-bot-token"


def _gitlab(url: str, token: str) -> object:
    person = token == CANARY
    answers = {
        "/projects/example-owner%2Fexample-repo": {"id": 900},
        "/user": {"id": 71, "username": "operator"} if person else {"id": 5, "username": "example-bot"},
        "/personal_access_tokens/self": {
            "scopes": ["write_repository"],
            "user_id": 71,
            "expires_at": "2099-01-01",
            "revoked": False,
        },
        "/projects/example-owner%2Fexample-repo/members/all/71": {"access_level": 30},
        "/projects/example-owner%2Fexample-repo/members/all/5": {"access_level": 30},
    }
    return next((body for tail, body in answers.items() if url.endswith(tail)), None)


def _github(url: str, token: str) -> object:
    person = token == CANARY
    answers = {
        f"/repos/{REPO}": {"permissions": {"push": True, "pull": True}},
        "/user": {"id": 71, "login": "example-person"} if person else {"id": 5, "login": "example-bot"},
    }
    return next((body for tail, body in answers.items() if url.endswith(tail)), None)


def _app_for(owner: str) -> Callable[..., BotCredential]:
    def bot(forge: str, repo: str = "", *, reading: bool = False) -> BotCredential:
        if forge == "github" and reading and repo.startswith(f"{owner}/"):
            return BotCredential("ghs-read", APP_READ_ACCOUNT, 20, reads_only=True)
        return BotCredential("")

    return bot


def _no_bot(*_args: object, **_kw: object) -> BotCredential:
    return BotCredential("")


def _service_account(forge: str, *_args: object, **_kw: object) -> BotCredential:
    return BotCredential(_bot_token(forge))


class TestEachForgeClimbsTheSameLadder(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.asked: list[str] = []

    def _forge(self, url: str, **kwargs: object) -> httpx.Response:
        self.asked.append(url)
        headers = kwargs.get("headers") or {}
        assert isinstance(headers, dict)
        if url.startswith("https://api.github.com/"):
            body = _github(url, str(headers.get("Authorization", "")).removeprefix("Bearer "))
        else:
            body = _gitlab(url, str(headers.get("PRIVATE-TOKEN", "")))
        return httpx.Response(404 if body is None else 200, json=body or {}, request=httpx.Request("GET", url))

    @contextmanager
    def _resolving(self, bot: Callable[..., BotCredential]) -> Iterator[None]:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=self._forge),
            patch("teatree.forge_identity.ladder.bot_credential", side_effect=bot),
        ):
            yield

    def test_a_capable_bot_acts_in_its_own_name_with_its_forge_s_git_login(self) -> None:
        for forge in FORGES:
            with self.subTest(forge=forge):
                with self._resolving(lambda forge, _repo="", **_kw: BotCredential(_bot_token(forge))):
                    identity = resolve(REPO, Action.GIT_PUSH, forge=forge)

                assert (identity.kind, identity.account, identity.forge) == (Kind.BOT_ACCOUNT, "example-bot", forge)
                assert identity.credential().git_login().startswith(GIT_LOGIN[forge])

    def test_with_no_bot_credential_the_person_s_own_token_acts(self) -> None:
        for forge in FORGES:
            with self.subTest(forge=forge):
                with (
                    self._resolving(lambda *_args, **_kw: BotCredential("")),
                    patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
                ):
                    identity = resolve(REPO, Action.GIT_PUSH, forge=forge)

                assert (identity.kind, identity.rung, identity.via) == (Kind.USER_FALLBACK, 4, "direct")
                assert (identity.account, identity.forge) == (PERSON[forge], forge)
                assert identity.token.env() == {PUSH_TOKEN_ENV[forge]: CANARY}
                assert identity.credential().git_login().startswith(GIT_LOGIN[forge])
                read.assert_called_once_with(f"{forge}/user/operator/token")

    def test_git_reads_github_with_a_write_token_only_on_a_personal_instance(self) -> None:
        said: dict[str, str] = {}
        for mode in ("personal", "company"):
            with (
                self._resolving(lambda forge, _repo="", **_kw: BotCredential(_bot_token(forge))),
                patch.dict("os.environ", {"FACTORY_DEPLOYMENT_MODE": mode}),
                redirect_stdout(StringIO()) as pipe,
            ):
                lanes.git_login(f"https://github.com/{REPO}", "get")
            said[mode] = pipe.getvalue()

        assert said["personal"].startswith(GIT_LOGIN["github"])
        assert said["company"] == ""

    def test_a_process_puts_the_login_its_helper_would_answer_into_git_s_environment(self) -> None:
        found: dict[str, dict[str, str]] = {}
        for mode in ("personal", "company"):
            with (
                self._resolving(lambda forge, _repo="", **_kw: BotCredential(_bot_token(forge))),
                patch.dict("os.environ", {"FACTORY_DEPLOYMENT_MODE": mode}),
            ):
                found[mode] = read_login_env(f"https://github.com/{REPO}.git")
                elsewhere = read_login_env(f"https://gitlab.com/{REPO}.git") | read_login_env("/srv/clones/repo")

        assert found == {"personal": {PUSH_TOKEN_ENV["github"]: _bot_token("github")}, "company": {}}
        assert elsewhere == {}

    def test_approve_and_merge_go_to_the_writer_in_a_person_s_name_on_either_forge(self) -> None:
        for forge in FORGES:
            for action in (Action.APPROVE, Action.MERGE):
                with self.subTest(forge=forge, action=action):
                    identity = resolve(REPO, action, forge=forge)

                    assert (identity.kind, identity.via, identity.forge) == (Kind.USER_FALLBACK, "writer", forge)
                    assert identity.token is None

    def test_the_app_read_token_reads_and_a_write_falls_to_the_person(self) -> None:
        def app_reads_only(forge: str, _repo: str = "", *, reading: bool = False) -> BotCredential:
            app = forge == "github" and reading
            return BotCredential("ghs-read", APP_READ_ACCOUNT, 20) if app else BotCredential("")

        with self._resolving(app_reads_only), patch("teatree.utils.secrets.read_pass", return_value=CANARY):
            read = resolve(REPO, Action.READ, forge="github")
            asked_for_read = list(self.asked)
            push = resolve(REPO, Action.GIT_PUSH, forge="github")

        assert (read.kind, read.account) == (Kind.BOT_ACCOUNT, APP_READ_ACCOUNT)
        assert asked_for_read == [f"https://api.github.com/repos/{REPO}"]
        assert (push.kind, push.account) == (Kind.USER_FALLBACK, "example-person")

    def test_a_github_token_of_another_login_than_the_registered_one_is_refused(self) -> None:
        user = get_user_model().objects.create(username="operator-user")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="operator")
        OperatorIdentity.objects.create(user=user, platform="github", handle="someone-else")

        with (
            self._resolving(lambda *_args, **_kw: BotCredential("")),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            pytest.raises(Refusal, match="wrong account"),
        ):
            resolve(REPO, Action.GIT_PUSH, forge="github")

    def test_a_github_url_names_its_forge(self) -> None:
        with self._resolving(lambda forge, _repo="", **_kw: BotCredential(_bot_token(forge))):
            identity = resolve(f"https://github.com/{REPO}.git", Action.GIT_PUSH)

        assert (identity.forge, identity.repo) == ("github", REPO)

    def test_with_no_bot_credential_a_github_push_and_its_pull_request_carry_the_person_s_own_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            subprocess.run(
                ["git", "-C", directory, "remote", "add", "origin", f"https://github.com/{REPO}.git"], check=True
            )
            with (
                patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
                self._resolving(lambda *_args, **_kw: BotCredential("")),
                patch("teatree.utils.secrets.read_pass", return_value=CANARY),
                patch("teatree.forge_writes.log_line.post_text", return_value=True),
            ):
                lane = push_lane(directory, "github")
                picked = direct_token(f"https://github.com/{REPO}", "github", Action.MR_WRITE)

        assert (lane.token, lane.push_options) == (CANARY, ())
        assert lane.env == {"FACTORY_GITHUB_PUSH_TOKEN": CANARY}
        assert picked == CANARY

    def _fill(self, remote: str, bot: Callable[..., BotCredential], person: str | None, **env: str) -> str:
        out = StringIO()
        stored = {"return_value": person} if person else {"side_effect": SecretStoreError("no entry")}
        with (
            self._resolving(bot),
            patch("teatree.utils.secrets.read_pass", **stored) as read,
            patch("teatree.forge_identity.lanes.factory_bot_token", return_value=_bot_token("gitlab")),
            patch.dict("os.environ", env),
        ):
            call_command("factory_secrets", "git-credential", remote, "get", stdout=out, stderr=StringIO())
        self.person_read = read.called
        return out.getvalue()

    def test_the_read_helper_serves_a_github_credential_only_when_it_is_proven_read_only(self) -> None:
        other = "other-owner/other-repo"
        stray = {"FACTORY_GITHUB_READ_LANE": "1", PUSH_TOKEN_ENV["github"]: "a-push-token"}
        rows = (
            ("the App's read token", REPO, _app_for("example-owner"), CANARY, {}, "ghs-read", APP_READ_ACCOUNT),
            ("a service account's token", REPO, _service_account, None, {}, "", ""),
            ("a person's own token", REPO, _no_bot, CANARY, {}, "", ""),
            ("a person's own token, caller variables set", REPO, _no_bot, CANARY, stray, "", ""),
            ("no credential", REPO, _no_bot, None, {}, "", ""),
            ("another owner's repository", other, _app_for("example-owner"), CANARY, {}, "", ""),
        )
        for case, repo, bot, person, env, served, account in rows:
            with self.subTest(case):
                ForgeWrite.objects.filter(method="GRANT").delete()

                out = self._fill(f"https://github.com/{repo}.git", bot, person, **env)

                assert out == (f"username=x-access-token\npassword={served}\n" if served else "")
                assert not self.person_read
                granted = ForgeWrite.objects.filter(method="GRANT", project_path=repo)
                assert list(granted.values_list("account", flat=True)) == ([account] if account else [])

    def test_only_a_forge_s_own_https_address_is_answered(self) -> None:
        remotes = (
            f"http://github.com/{REPO}.git",
            f"https://github.com.example.org/{REPO}.git",
            f"https://gitlab.example.org/{REPO}.git",
            f"https://someone@github.com/{REPO}.git",
            "https://github.com/example-owner",
        )
        for remote in remotes:
            with self.subTest(remote):
                self.asked.clear()

                assert self._fill(remote, _app_for("example-owner"), CANARY) == ""
                assert not self.asked
