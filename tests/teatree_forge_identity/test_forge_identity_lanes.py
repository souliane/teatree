import json
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from unittest.mock import patch

import httpx
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.forge_identity import lanes
from teatree.forge_identity.agreements import ExceptionRecord
from teatree.forge_identity.forge_read_login import ProjectLogin
from teatree.forge_identity.probe import identity_exceptions_row
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.ops.models import ForgeWrite
from tests._factory_store_fakes import fake_venue
from tests._forge_identity_kit import CANARY, FACTORY, RULED, IdentityCase
from tests._git_login_kit import (
    credential_fill,
    credential_outcome,
    isolated_git,
    write_gitlab_reset_config,
    write_plain_store_config,
)

PROJECT = "example/product"

_HOOK_HELPER = """
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import django
import httpx

root = Path(__file__).parent
os.environ.update(DJANGO_SETTINGS_MODULE="teatree.settings", XDG_DATA_HOME=str(root / "data"), FACTORY_DEBUG="1")
django.setup()
from django.core.management import call_command
from teatree.seam_default.credentials import BotCredential

record = json.loads(Path(__file__).with_suffix(".json").read_text())

def get(url: str, *, headers: dict[str, str], **kwargs: object) -> httpx.Response:
    if headers["PRIVATE-TOKEN"] == "bot-token":
        return httpx.Response(404, json={}, request=httpx.Request("GET", url))
    data = {"scopes": ["read_repository"], "expires_at": "2099-01-01", "revoked": record.get("revoked", False), "username": "operator", "user_id": 71, "id": 71}
    if "members/all/" in url:
        data["access_level"] = 20
    return httpx.Response(200, json=data, request=httpx.Request("GET", url))

with (
    patch("teatree.forge_identity.agreements.factory_registry_entry", return_value={"forge_identity_exceptions": [record]}),
    patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value="operator"),
    patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("bot-token")),
    patch("teatree.forge_client.pool.api.get", side_effect=get),
    patch("teatree.utils.secrets.read_pass", return_value="hook-read-canary"),
    patch("teatree.forge_writes.log_line.post_text", return_value=True),
):
    call_command("factory_secrets", "git-credential", *sys.argv[1:])
"""


class TestGitIdentityLanes(TestCase):
    def test_a_push_env_login_wins_while_an_ambient_bot_token_never_wins(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            write_gitlab_reset_config(venue.home)
            helper = venue.root / "read-helper"
            helper.write_text("#!/bin/sh\nprintf 'username=oauth2\\npassword=read-only\\n'\n")
            helper.chmod(0o700)
            hook_clone = ExceptionRecord(PROJECT, frozenset({"hook_clone"}), date.max, "operator", "temporary", "ref")
            with patch("teatree.forge_identity.forge_read_login.active_exceptions", return_value=(hook_clone,)):
                ProjectLogin(venue.home, helper=str(helper)).materialise()
            env = os.environ | {
                "HOME": str(venue.home),
                "FACTORY_GITLAB_PUSH_TOKEN": "push-canary",
                "GITLAB_TOKEN": "bot-canary",
            }
            pushed = subprocess.run(
                ["git", "credential", "fill"],
                input=f"protocol=https\nhost=gitlab.com\npath={PROJECT}.git\n\n",
                env=env,
                cwd=venue.home,
                capture_output=True,
                text=True,
                check=False,
            )
            assert pushed.returncode == 0, pushed.stderr
            assert "password=push-canary" in pushed.stdout
            assert "bot-canary" not in pushed.stdout
            env.pop("FACTORY_GITLAB_PUSH_TOKEN")
            for path, token in ((PROJECT, "read-only"), ("example/control", "bot-canary")):
                filled = subprocess.run(
                    ["git", "credential", "fill"],
                    input=f"protocol=https\nhost=gitlab.com\npath={path}.git\n\n",
                    env=env,
                    cwd=venue.home,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert filled.returncode == 0, filled.stderr
                assert f"password={token}" in filled.stdout

    def test_git_is_handed_the_factory_bot_token_for_fetch_and_push(self) -> None:
        printed = StringIO()
        with (
            patch("teatree.forge_identity.lanes.factory_bot_token", return_value="bot-canary"),
            patch("sys.stdout", printed),
        ):
            lanes.git_login(PROJECT, "get")

        assert printed.getvalue() == "username=oauth2\npassword=bot-canary\n"

    def test_exception_paths_are_installed_and_the_probe_reports_their_expiry(self) -> None:
        until = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
        ConfigSetting.objects.set_value(
            "overlays",
            {
                "t3-teatree": {
                    "forge_identity_exceptions": [
                        {
                            "repo": PROJECT,
                            "actions": ["git_push"],
                            "until": until,
                            "granted_by": "operator",
                            "reason": "temporary",
                            "ref": "test authorization",
                        }
                    ]
                }
            },
        )
        with fake_venue() as venue, isolated_git(venue.home):
            ProjectLogin(venue.home).materialise()
            assert PROJECT in ProjectLogin(venue.home).git_include.read_text()
        row = identity_exceptions_row()
        assert (row.check, row.state) == ("identity-exceptions", "warn")
        assert PROJECT in row.detail
        assert until in row.detail
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {}})
        assert identity_exceptions_row().state == "ok"

    def test_malformed_exception_record_warns_with_the_problem(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {"forge_identity_exceptions": [{}]}})

        row = identity_exceptions_row()

        assert (row.check, row.state) == ("identity-exceptions", "warn")
        assert row.detail == "forge_identity_exceptions is malformed; every user fallback is off"


class TestTheIdentityCommands(IdentityCase):
    def test_real_git_invokes_the_hook_credential_command_and_rechecks_revocation(self) -> None:
        self.grant(actions=["hook_clone"])
        with fake_venue() as venue, isolated_git(venue.home):
            write_plain_store_config(venue.home)
            (venue.home / ".git-credentials").write_text("https://oauth2:stored-bot@gitlab.com\n")
            helper = venue.root / "hook-helper"
            helper.write_text(f"#!{sys.executable}\n" + _HOOK_HELPER)
            helper.chmod(0o700)
            record = ConfigSetting.objects.get_effective("overlays")["t3-teatree"]["forge_identity_exceptions"][0]
            helper.with_suffix(".json").write_text(json.dumps(record))
            ProjectLogin(venue.home, helper=str(helper)).materialise()
            for suffix in ("", ".git"):
                filled = credential_fill(venue.home, PROJECT + suffix)
                assert filled.returncode == 0, filled.stderr
                assert "password=hook-read-canary" in filled.stdout
                assert "stored-bot" not in filled.stdout
            helper.with_suffix(".json").write_text(json.dumps(record | {"revoked": True}))
            revoked = credential_fill(venue.home, PROJECT)
            assert revoked.returncode != 0
            assert "hook-read-canary" not in revoked.stdout + revoked.stderr
            assert "stored-bot" not in revoked.stdout

    def test_push_only_exception_preserves_stored_fetch_login_but_push_env_wins(self) -> None:
        self.grant(actions=["git_push"])
        with fake_venue() as venue, isolated_git(venue.home):
            write_plain_store_config(venue.home)
            (venue.home / ".git-credentials").write_text("https://oauth2:stored-bot@gitlab.com\n")
            helper = venue.root / "credential-helper"
            helper.write_text("#!/bin/sh\nexit 0\n")
            helper.chmod(0o700)
            ProjectLogin(venue.home, helper=str(helper)).materialise()
            for suffix in ("", ".git"):
                fetched = credential_fill(venue.home, PROJECT + suffix)
                assert fetched.returncode == 0, fetched.stderr
                assert "password=stored-bot" in fetched.stdout
                pushed = subprocess.run(
                    ["git", "credential", "fill"],
                    input=f"protocol=https\nhost=gitlab.com\npath={PROJECT}{suffix}\n\n",
                    env=os.environ | {"FACTORY_GITLAB_PUSH_TOKEN": "push-canary"},
                    cwd=venue.home,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert pushed.returncode == 0, pushed.stderr
                assert "password=push-canary" in pushed.stdout
                assert "stored-bot" not in pushed.stdout
            credential_outcome(venue.home, PROJECT, "approve")
            credential_outcome(venue.home, PROJECT, "reject")
            assert (venue.home / ".git-credentials").read_text() == "https://oauth2:stored-bot@gitlab.com\n"

    def test_explain_holds_owner_mr_text_and_reports_bot_health_and_recorded_push_identity(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            out, err = StringIO(), StringIO()
            with (
                patch.object(ForgeWriterRelay, "health") as probe,
                patch.object(ForgeWriterRelay, "_post") as writer,
            ):
                call_command("factory_secrets", "explain", RULED, "mr_write", stdout=out, stderr=err)
            opening, edit = (
                next(line for line in out.getvalue().splitlines() if line.startswith(prefix))
                for prefix in ("opening a merge request over the API:", "edit of an open merge request:")
            )
            assert "refused" in opening
            assert "held: the ship push of the branch opens" in opening
            assert "via writer" in edit
            assert "held" not in edit
            row = ForgeWrite.objects.get(kind="capability_missing")
            assert row.status == "refused"
            assert "held: the ship push of the branch opens" in row.reason
            assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
            probe.assert_not_called()
            writer.assert_not_called()
            self.grant(repo=FACTORY)
            for health in ({"user_fallback": {"problem": "missing"}}, None, httpx.ReadTimeout("offline")):
                out = StringIO()
                relay = ForgeWriterRelay("/tmp/fixture-writer") if health is not None else None
                with (
                    patch.object(ForgeWriterRelay, "for_venue", return_value=relay),
                    patch.object(
                        ForgeWriterRelay,
                        "health",
                        side_effect=health if isinstance(health, Exception) else None,
                        return_value=health,
                    ),
                ):
                    call_command("factory_secrets", "explain", FACTORY, "mr_write", stdout=out)
                text = out.getvalue()
                assert f"exception {FACTORY}" in text
                assert "rung 1" in text
                assert "bot_account" in text
                assert "via direct" in text
                if health is None:
                    assert "no socket configured" in text
                elif isinstance(health, Exception):
                    assert "writer health could not be read" in text
                else:
                    assert "writer user lane: {'problem': 'missing'}" in text
                assert CANARY not in text
            self.grant()
            with patch("teatree.utils.secrets.read_pass", return_value=CANARY):
                out = StringIO()
                call_command("factory_secrets", "explain", PROJECT, "git_push", stdout=out)
                assert "via direct" in out.getvalue()
                assert "age" in out.getvalue()
                assert "fp:" in out.getvalue()
                assert f"as operator (user_fallback fp:{fingerprint(CANARY)}, until {self.until})" in out.getvalue()
                assert re.search(r"\(user_fallback fp:[0-9a-f]{8}, until", out.getvalue())
                assert CANARY not in out.getvalue()
            self.grant(until="2000-01-01")
            out = StringIO()
            call_command("factory_secrets", "explain", RULED, "mr_write", stdout=out, stderr=StringIO())
            assert "opening a merge request over the API: refused" in out.getvalue()

    def test_hook_credential_uses_the_one_user_token_and_rechecks_revocation_on_every_call(self) -> None:
        for scopes in (["read_repository"], ["read_repository", "write_repository"]):
            self.grant()

            def answer(url: str, *, allowed: list[str] = scopes, **kwargs: object) -> httpx.Response:
                response = self.forge("GET", url, **kwargs)
                if "personal_access_tokens" in url:
                    return httpx.Response(200, json=response.json() | {"scopes": allowed}, request=response.request)
                return response

            with (
                patch("teatree.forge_client.pool.api.get", side_effect=answer),
                patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
            ):
                out = StringIO()
                call_command("factory_secrets", "git-credential", PROJECT + ".git", "get", stdout=out)
                assert CANARY in out.getvalue()
                assert all(call.args == ("gitlab/user/operator/token",) for call in read.call_args_list)
                first_reads = 1
                assert read.call_count == first_reads
                self.grant(until="2000-01-01")
                out = StringIO()
                call_command("factory_secrets", "git-credential", PROJECT, "get", stdout=out)
                assert CANARY in out.getvalue()
                assert read.call_count == first_reads + 1
                with patch("teatree.forge_identity.introspect.token_facts", side_effect=ValueError):
                    out = StringIO()
                    call_command("factory_secrets", "git-credential", PROJECT, "get", stdout=out)
                assert out.getvalue() == ""

    def test_a_hook_uses_the_bot_when_live_membership_allows_it(self) -> None:
        def answer(url: str, **_kwargs: object) -> httpx.Response:
            data = {"id": 71, "username": "factory-bot", "access_level": 30}
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))

        with fake_venue(), patch("teatree.forge_client.pool.api.get", side_effect=answer):
            out = StringIO()
            call_command("factory_secrets", "git-credential", PROJECT, "get", stdout=out)
        assert "password=bot-token" in out.getvalue()
