"""The environment an agent run starts from is deny-by-default by name."""

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pytest_django import DjangoDbBlocker

from teatree import agent_sandbox
from teatree.agent_sandbox import client
from teatree.agent_sandbox.env_scope import (
    E2E_LOGIN_ENV,
    E2E_LOGIN_SETTING,
    TASK_ENV_SETTING,
    TaskEnvDeclarationError,
    scoped_env,
)
from teatree.config.control_database import URL_SETTING
from teatree.core.models import ConfigSetting
from teatree.core.push.factory_commit_identity import CommitIdentity, FactoryCommitIdentityError
from tests._django_child_env import child_django_env
from tests._private_database_url import private_database_url

FACTORY_SECRETS = {
    "GITLAB_TOKEN": "glpat-factory",
    "GH_TOKEN": "ghp-ambient",
    "NOTION_TOKEN": "secret-notion",
    "FACTORY_SECRET_KEY": "master-key",
    "FACTORY_SECRET_STORE": "file",
    "FACTORY_CONTROL_DB_URL": "postgresql://worker:s3cret@db/control",
    "STAGE_X": "stage-x-value",
}


class TestWhatCrosses:
    def test_no_factory_secret_crosses_by_default(self) -> None:
        assert scoped_env({**FACTORY_SECRETS, "LANG": "C.UTF-8"}) == {"LANG": "C.UTF-8"}

    @pytest.mark.parametrize(
        "name",
        [
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "FACTORY_AGENT_RUN_TOKEN",
            "FACTORY_AGENT_RUN_CONTEXT",
        ],
    )
    def test_the_model_credential_and_the_runs_own_grant_cross(self, name: str) -> None:
        assert scoped_env({name: "value"}) == {name: "value"}

    @pytest.mark.django_db
    def test_the_run_commits_as_the_factory_identity_the_database_stores_and_never_as_a_name_it_was_handed(
        self,
    ) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", "Factory Bot <factory-bot@example.test>")
        handed = {"GIT_AUTHOR_NAME": "A Person", "GIT_COMMITTER_EMAIL": "person@example.test"}

        env = scoped_env({**handed, "LANG": "C.UTF-8"})

        assert env == {"LANG": "C.UTF-8", **CommitIdentity.parse("Factory Bot <factory-bot@example.test>").env()}

    def test_no_setting_turns_into_a_forge_token(self) -> None:
        env = scoped_env({"GITLAB_TOKEN": "factory-wide", "FACTORY_AGENT_FORGE_READ": "factory-wide"})

        assert env == {}

    def test_the_e2e_login_arrives_under_the_name_the_specs_read_and_a_bare_one_does_not(self) -> None:
        env = scoped_env({E2E_LOGIN_ENV: "ambient", E2E_LOGIN_SETTING: "tenant-login"})

        assert env == {E2E_LOGIN_ENV: "tenant-login"}
        assert scoped_env({E2E_LOGIN_ENV: "ambient"}) == {}

    def test_a_name_the_task_declares_crosses_and_no_other_does(self) -> None:
        env = scoped_env({**FACTORY_SECRETS, TASK_ENV_SETTING: "STAGE_X"})

        assert env == {"STAGE_X": "stage-x-value"}

    def test_a_declared_name_the_environment_lacks_is_not_invented(self) -> None:
        assert scoped_env({TASK_ENV_SETTING: "STAGE_X,STAGE_Y", "STAGE_Y": "y"}) == {"STAGE_Y": "y"}

    def test_cdpath_never_crosses_so_a_bare_cd_lands_where_the_shell_screen_reads_it(self) -> None:
        assert scoped_env({"CDPATH": "/srv", "LANG": "C"}) == {"LANG": "C"}
        with pytest.raises(TaskEnvDeclarationError, match="CDPATH"):
            scoped_env({TASK_ENV_SETTING: "CDPATH", "CDPATH": "/srv"})

    @pytest.mark.parametrize("name", ["FACTORY_SECRET_KEY", "FACTORY_SECRET_STORE", "FACTORY_CONTROL_DB_URL"])
    def test_a_task_cannot_declare_a_name_that_holds_the_factory_key_store_or_database(self, name: str) -> None:
        with pytest.raises(TaskEnvDeclarationError, match=name):
            scoped_env({TASK_ENV_SETTING: name, name: "value"})


def test_removed_provider_environment_cannot_turn_an_api_key_run_into_another_route() -> None:
    source = {
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH": "1",
        "ANTHROPIC_VERTEX_PROJECT_ID": "synthetic-project",
        "FACTORY_VERTEX_LEASE": "synthetic-lease",
        "ANTHROPIC_VERTEX_BASE_URL": "http://elsewhere.invalid",
        "ANTHROPIC_API_KEY": "synthetic-api-key",
        "LANG": "C",
    }
    assert scoped_env(source) == {"ANTHROPIC_API_KEY": "synthetic-api-key", "LANG": "C"}


def test_the_factory_token_is_read_in_the_sandbox_package_only_by_the_workers_forge_reader() -> None:
    package = Path(agent_sandbox.__file__).parent
    reading = sorted(
        path.name
        for path in package.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Name | ast.alias)
        and "factory_bot_token" in {getattr(node, "id", ""), getattr(node, "name", "")}
    )

    assert set(reading) == {"bot_forge_read.py"}


ROOT = Path(__file__).resolve().parents[2]
STORED_IDENTITY = "Factory Bot <factory-bot@example.test>"
SEED_THE_DATABASE = f"""
import django
django.setup()
from teatree.core.models import ConfigSetting
ConfigSetting.objects.set_value("factory_commit_identity", {STORED_IDENTITY!r})
"""
BUILD_THE_ENV = """
import json
from django.apps import apps
ready_before = apps.ready
from teatree.agent_sandbox.env_scope import scoped_env
print(json.dumps({"ready_before": ready_before, "env": scoped_env({"LANG": "C.UTF-8"})}))
"""


class TestTheLauncherBuildsItsEnvInAProcessWithoutDjango:
    @staticmethod
    def _python(database_url: str, home: Path, code: str) -> subprocess.CompletedProcess[str]:
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GIT_") and name not in {"T3_DATA_DIR", URL_SETTING}
        }
        env |= child_django_env(database_url)
        env |= {"HOME": str(home), "XDG_DATA_HOME": str(home / "data")}
        return subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=300
        )

    @pytest.mark.usefixtures("worker_template_built")
    def test_the_child_env_carries_the_identity_the_database_stores_never_an_empty_one(
        self, tmp_path: Path, django_db_blocker: DjangoDbBlocker
    ) -> None:
        with django_db_blocker.unblock(), private_database_url() as database_url:
            assert self._python(database_url, tmp_path, SEED_THE_DATABASE).returncode == 0

            built = self._python(database_url, tmp_path, BUILD_THE_ENV)

        assert built.returncode == 0, built.stderr
        answer = json.loads(built.stdout.splitlines()[-1])
        assert answer["ready_before"] is False, "the process had not set Django up"
        assert answer["env"] == {"LANG": "C.UTF-8", **CommitIdentity.parse(STORED_IDENTITY).env()}


class TestAnIdentityThatCannotBeReadIsARefusalTheLauncherNames:
    def test_an_unreadable_database_raises_instead_of_building_an_env_without_an_identity(self) -> None:
        with (
            patch("teatree.core.push.factory_commit_identity.django_is_ready", return_value=False),
            patch("teatree.core.push.factory_commit_identity.load_global_rows", return_value=({}, True)),
            pytest.raises(FactoryCommitIdentityError, match="factory_commit_identity setting could not be read"),
        ):
            scoped_env({"LANG": "C.UTF-8"})

    def test_the_launcher_refuses_the_run_naming_the_setting_and_places_nothing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        placed = MagicMock()
        with (
            patch.object(client, "JobPlacement", placed),
            patch("teatree.core.push.factory_commit_identity.django_is_ready", return_value=False),
            patch("teatree.core.push.factory_commit_identity.load_global_rows", return_value=({}, True)),
        ):
            status = client.main(["claude", "--print"])

        assert status == client.EX_USAGE
        assert "the sandbox refused the run" in capsys.readouterr().err
        placed.from_env.return_value.run.assert_not_called()
