"""`t3 teatree factory_secrets` — what the box mounts, the owner's copy into their user secrets, and the token verbs."""

import sys
from importlib import import_module
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
import yaml
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.ops.models import ForgeWrite, GitLabProject, Operator, UserSecret
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError
from tests._factory_store_fakes import CANARY, GITLAB_SECRET, fake_venue

LABELS = ("alice", "bob", "carol")


def _secrets(*args: str, stdin: str = "") -> tuple[str, str]:
    out, err = StringIO(), StringIO()
    with patch("sys.stdin", StringIO(stdin)):
        call_command("factory_secrets", *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


def _refused(*args: str, stdin: str = "") -> str:
    err = StringIO()
    with patch("sys.stdin", StringIO(stdin)), pytest.raises(SystemExit) as exited:
        call_command("factory_secrets", *args, stdout=StringIO(), stderr=err)
    assert exited.value.code == 1
    return err.getvalue()


class TestNothingIsWritten(TestCase):
    def test_set_is_refused_naming_the_secret_manager_secret_to_change(self) -> None:
        with fake_venue():
            err = _refused("set", "gitlab/pat", stdin=f"{CANARY}\n")

        assert GITLAB_SECRET in err
        assert CANARY not in err

    def test_set_names_no_secret_for_a_name_the_registry_gives_none(self) -> None:
        with fake_venue():
            err = _refused("set", "nobody/knows-this")

        assert "no Secret Manager secret" in err


class TestLsAndCount(TestCase):
    def test_ls_prints_the_mounted_secret_ids_and_no_value(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(GITLAB_SECRET, CANARY)
            venue.mount_file("factory-user-claude-ada--max", CANARY)
            out, _err = _secrets("ls")

        assert out.splitlines() == ["factory-gitlab-bot-token", "factory-user-claude-ada--max"]
        assert CANARY not in out

    def test_count_counts_the_mounted_logins_of_a_kind(self) -> None:
        with fake_venue() as venue:
            for label in LABELS:
                venue.mount_file(f"factory-user-claude-ada--{label}", CANARY)
            venue.mount_file("factory-user-anthropic-ada--org", CANARY)

            assert _secrets("count", "--pool", "oauth")[0] == "3\n"
            assert _secrets("count", "--pool", "api_key")[0] == "1\n"

    def test_ls_and_count_refuse_on_a_venue_that_mounts_no_secrets(self) -> None:
        with fake_venue(mounted=False):
            for args in (("ls",), ("count", "--pool", "oauth")):
                assert "FACTORY_SECRET_DIR" in _refused(*args)


def _exit_code(*args: str) -> tuple[int, str]:
    out, err = StringIO(), StringIO()
    with pytest.raises(SystemExit) as exited:
        call_command("factory_secrets", *args, stdout=out, stderr=err)
    return int(exited.value.code or 0), out.getvalue() + err.getvalue()


@pytest.mark.real_secret_store
class TestHas(TestCase):
    def test_answers_by_exit_code_from_the_mount_and_prints_no_value(self) -> None:
        with fake_venue() as venue:
            venue.hold("host-factory/slack-bot", CANARY)

            assert _exit_code("has", "host-factory/slack-bot") == (0, "")
            assert _exit_code("has", "host-factory/slack-app")[0] == 1

    def test_a_first_load_of_the_command_inside_a_patched_reader_binds_no_reader(self) -> None:
        module = "teatree.ops.management.commands.factory_secrets"
        loaded = import_module(module)
        sys.modules.pop(module)
        try:
            with patch("teatree.utils.secrets.read_pass", return_value=CANARY):
                import_module(module)
            with fake_venue(mounted=False):
                assert _exit_code("has", "host-factory/slack-app")[0] == 1
        finally:
            sys.modules[module] = loaded


@pytest.mark.real_secret_store
class TestForgeAuth(TestCase):
    def test_logs_git_and_glab_in_privately_with_the_stored_pat(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat", CANARY)
            out, err = _secrets("forge-auth")

            credentials = venue.home / ".git-credentials"
            glab = venue.home / ".config" / "glab-cli" / "config.yml"
            assert credentials.read_text(encoding="utf-8") == f"https://oauth2:{CANARY}@gitlab.com\n"
            assert yaml.safe_load(glab.read_text(encoding="utf-8"))["hosts"]["gitlab.com"]["token"] == CANARY
            assert credentials.stat().st_mode & 0o777 == glab.stat().st_mode & 0o777 == 0o600
            assert CANARY not in out + err

    def test_keeps_the_rest_of_an_existing_glab_config(self) -> None:
        with fake_venue() as venue:
            glab = venue.home / ".config" / "glab-cli" / "config.yml"
            glab.parent.mkdir(parents=True)
            glab.write_text("editor: vim\nhosts:\n  gitlab.com:\n    git_protocol: ssh\n", encoding="utf-8")
            venue.hold("gitlab/pat", CANARY)
            _secrets("forge-auth")

            config = yaml.safe_load(glab.read_text(encoding="utf-8"))
        assert config["editor"] == "vim"
        assert config["hosts"]["gitlab.com"]["git_protocol"] == "ssh"

    def test_with_no_pat_removes_a_stale_login_and_warns(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat", CANARY)
            _secrets("forge-auth")
            venue.drop("gitlab/pat")
            _out, err = _secrets("forge-auth")

            glab = yaml.safe_load((venue.home / ".config" / "glab-cli" / "config.yml").read_text(encoding="utf-8"))
            assert not (venue.home / ".git-credentials").exists()
        assert "gitlab.com" not in glab["hosts"]
        assert "WARN" in err

    def test_with_no_pat_the_warning_names_the_entry_the_venue_routes_to(self) -> None:
        with fake_venue():
            ConfigSetting.objects.set_value("gitlab_token_pass_key", "venue/gitlab-pat", scope="t3-teatree")
            _out, err = _secrets("forge-auth")

        assert "no venue/gitlab-pat is stored" in err


PRODUCT = "example-group/example-product"
FACTORY = "example-group/tooling/example-factory"
BILLINGAPI = "example-group/tooling/billingapi"
BOT_TOKEN = "bot-token-canary"


def _forge_answers(scopes: dict[str, list[str]], ids: dict[str, int]):
    def get(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        token = headers["PRIVATE-TOKEN"]
        if url.endswith("/personal_access_tokens/self"):
            return httpx.Response(200, json={"scopes": scopes[token]}, request=request)
        if url.endswith("/user"):
            return httpx.Response(200, json={"id": 71, "username": "factory-bot"}, request=request)
        project, _, member = url.rsplit("/projects/", 1)[1].partition("/members/all/")
        path = project.replace("%2F", "/")
        if path in ids:
            return httpx.Response(200, json={"access_level": 30} if member else {"id": ids[path]}, request=request)
        return httpx.Response(404, json={}, request=request)

    return get


@pytest.mark.real_secret_store
class TestGitCredential(TestCase):
    def test_get_answers_in_the_credential_protocol_with_the_factory_token(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat-factory-bot", BOT_TOKEN)
            out, _err = _secrets("git-credential", PRODUCT, "get")

        assert out == f"username=oauth2\npassword={BOT_TOKEN}\n"

    def test_the_action_defaults_to_get(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat-factory-bot", BOT_TOKEN)
            out, _err = _secrets("git-credential", PRODUCT)

        assert BOT_TOKEN in out

    def test_store_and_erase_are_ignored(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat-factory-bot", BOT_TOKEN)
            stored = _secrets("git-credential", PRODUCT, "store")
            erased = _secrets("git-credential", PRODUCT, "erase")

        assert stored == erased == ("", "")


@pytest.mark.real_secret_store
class TestLearnProjects(TestCase):
    def test_the_factory_projects_are_learnt_with_the_bot(self) -> None:
        answers = _forge_answers({BOT_TOKEN: ["api"]}, {FACTORY: 10002, BILLINGAPI: 10003})
        with fake_venue() as venue, patch("teatree.forge_identity.forge_read_login.pooled_http.get", answers):
            venue.hold("gitlab/pat-factory-bot", BOT_TOKEN)
            _out, err = _secrets("learn-projects")

        assert err == ""
        assert GitLabProject.objects.path_for("10002") == FACTORY
        assert GitLabProject.objects.path_for("10003") == BILLINGAPI
        granted = ForgeWrite.objects.filter(kind="capability_grant").values_list("project_path", flat=True)
        assert set(granted) == {FACTORY, BILLINGAPI}

    def test_a_project_the_forge_does_not_answer_for_is_a_warning_not_a_failure(self) -> None:
        answers = _forge_answers({BOT_TOKEN: ["api"]}, {FACTORY: 10002})
        with fake_venue() as venue, patch("teatree.forge_identity.forge_read_login.pooled_http.get", answers):
            venue.hold("gitlab/pat-factory-bot", BOT_TOKEN)
            _out, err = _secrets("learn-projects")

        assert "WARN" in err
        assert BILLINGAPI in err
        assert "capability_missing" in err
        assert ForgeWrite.objects.filter(kind="capability_missing", project_path=BILLINGAPI).count() == 1
        assert GitLabProject.objects.path_for("10002") == FACTORY


class _Terminal(StringIO):
    def isatty(self) -> bool:
        return True


class TestPlug(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        self.amy = Operator.objects.create(gitlab_handle="ada.byron", slack_id="U0AMY")

    def test_the_value_on_stdin_is_plugged_for_the_named_operator_and_never_printed(self) -> None:
        with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "3")) as put:
            out, err = _secrets("plug", "claude", "max", "--handle", "Ada.Byron", stdin=f"{CANARY}\n")

        assert put.call_args.args == ("claude", "ada.byron", "max", CANARY)
        row = UserSecret.objects.get()
        assert (row.operator, row.container_id, row.version) == (self.amy, "factory-user-claude-ada-byron--max", "3")
        assert "factory-user-claude-ada-byron--max" in out
        assert CANARY not in out + err

    def test_a_gitlab_secret_needs_no_label(self) -> None:
        with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "1")):
            _secrets("plug", "gitlab", "--handle", "ada.byron", stdin=f"{CANARY}\n")

        assert UserSecret.objects.get().container_id == "factory-user-gitlab-ada-byron"

    def test_a_terminal_is_refused_because_the_value_comes_on_stdin_only(self) -> None:
        err = StringIO()
        with (
            patch.object(SecretWriterClient, "put") as put,
            patch("sys.stdin", _Terminal(CANARY)),
            pytest.raises(SystemExit),
        ):
            call_command("factory_secrets", "plug", "claude", "max", "--handle", "ada.byron", stderr=err)

        assert "stdin" in err.getvalue()
        assert put.call_count == 0

    def test_an_empty_or_multi_line_value_is_refused_without_a_writer_call(self) -> None:
        with patch.object(SecretWriterClient, "put") as put:
            for value in ("\n", f"{CANARY}\nmore\n"):
                err = _refused("plug", "claude", "max", "--handle", "ada.byron", stdin=value)
                assert CANARY not in err

        assert put.call_count == 0

    def test_a_handle_with_no_active_operator_is_refused(self) -> None:
        Operator.objects.create(gitlab_handle="gone", slack_id="U0GONE", active=False)
        with patch.object(SecretWriterClient, "put") as put:
            for handle in ("gone", "nobody"):
                assert handle in _refused("plug", "claude", "max", "--handle", handle, stdin=f"{CANARY}\n")

        assert put.call_count == 0

    def test_a_writer_refusal_is_reported_and_writes_no_row(self) -> None:
        with patch.object(SecretWriterClient, "put", side_effect=SecretWriterError("name refused", status=403)):
            err = _refused("plug", "claude", "max", "--handle", "ada.byron", stdin=f"{CANARY}\n")

        assert "name refused" in err
        assert CANARY not in err
        assert not UserSecret.objects.exists()
