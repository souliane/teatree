# test-path: cross-cutting — which token each forge call carries, across the seam's packages.
"""A GitLab read carries the client's own token; a push asks ``connectors.push_lane`` which token it carries, without it core's goes."""

import os
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.config.control_database import URL_SETTING
from teatree.core.forge_push import PushOutcome, push_branch
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.overlay_loader import _discover_overlays, get_overlay
from teatree.deploy_roles import ROLE_SETTING
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.forge_identity.lanes import PushLane
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._declared_repos import declaring, entry
from tests._hermetic_push_kit import hermetic_push_environment

PRODUCT = "example-group/example-product"
PUSHED = "example/pushed"
CLIENT_TOKEN = "client-token"
PRODUCT_MERGE_REQUEST = "projects/example-group%2Fexample-product/merge_requests/7"


def token_of_get(endpoint: str) -> str:
    seen: list[dict[str, str]] = []

    def get(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        seen.append(headers)
        return httpx.Response(200, json={}, request=httpx.Request("GET", url))

    with patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(get)):
        GitLabHTTPClient(token=CLIENT_TOKEN)._get(endpoint)
    return seen[0]["PRIVATE-TOKEN"]


class TestAGitLabRead(TestCase):
    def test_a_read_of_a_product_project_carries_the_clients_token(self) -> None:
        assert token_of_get(PRODUCT_MERGE_REQUEST) == CLIENT_TOKEN


CORE_TOKEN = "core-token"
LANE_TOKEN = "lane-token"


def push_with(
    lane_hook: Callable[..., PushLane | None] | None, around: AbstractContextManager[object] | None = None
) -> tuple[PushOutcome, Mock]:
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feature", str(repo)], check=True)
        for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "fixture"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", f"https://gitlab.com/{PUSHED}.git"], check=True
        )
        routed = ForgeTokenResolution("gitlab_token", FACTORY_OVERLAY, ForgeTokenState.TOKEN, token=CORE_TOKEN)
        tip = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        remote_holds_the_tip = subprocess.CompletedProcess([], 0, f"{tip}\trefs/heads/feature\n", "")
        with (
            hermetic_push_environment(Path(directory)),
            declaring([entry("pushed", PUSHED)]),
            patch.object(get_overlay(FACTORY_OVERLAY), "push_lane", lane_hook),
            patch("teatree.core.forge_push.resolve_repo_token", return_value=routed),
            patch(
                "teatree.utils.git_forge.run_bounded_group",
                side_effect=lambda cmd, **_: (
                    remote_holds_the_tip if "ls-remote" in cmd else subprocess.CompletedProcess([], 0, "", "")
                ),
            ) as sent,
            patch("teatree.core.push.new_commit_gate.remote_holdings", return_value=RemoteHoldings((), listed=True)),
            around or nullcontext(),
        ):
            return push_branch(repo=repo), sent


class TestAPushAsksTheOverlayForItsLane(TestCase):
    def test_the_lane_token_replaces_the_core_credential_and_its_env_rides_the_push(self) -> None:
        outcome, sent = push_with(lambda *_: PushLane(LANE_TOKEN, "lane detail"))

        assert outcome.ok
        env = sent.call_args.kwargs["env"]
        assert env["FACTORY_GITLAB_PUSH_TOKEN"] == LANE_TOKEN
        assert env["GITLAB_TOKEN"] == LANE_TOKEN

    def test_a_lane_without_a_token_refuses_the_push_and_names_its_detail(self) -> None:
        outcome, sent = push_with(lambda *_: PushLane("", "no exception covers this repository"))

        assert not outcome.ok
        assert "no exception covers this repository" in outcome.detail
        sent.assert_not_called()

    def test_a_lane_the_overlay_does_not_offer_leaves_the_core_credential(self) -> None:
        _, sent = push_with(lambda *_: None)

        env = sent.call_args.kwargs["env"]
        assert env["GITLAB_TOKEN"] == CORE_TOKEN
        assert "FACTORY_GITLAB_PUSH_TOKEN" not in env


class TestWithoutTheLaneHookTheCoreCredentialPushes(TestCase):
    def test_the_push_carries_the_core_credential_and_no_push_only_variable(self) -> None:
        _, sent = push_with(None)

        env = sent.call_args.kwargs["env"]
        assert env["GITLAB_TOKEN"] == CORE_TOKEN
        assert "FACTORY_GITLAB_PUSH_TOKEN" not in env


class TestAPushWithAnUnreadableOverlayRegistry(TestCase):
    def test_the_push_is_refused_as_a_credential_failure_and_nothing_is_sent(self) -> None:
        broken = patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken"))

        outcome, sent = push_with(lambda *_: PushLane(LANE_TOKEN, "lane detail"), broken)

        assert not outcome.ok
        assert outcome.failure is PushFailure.CREDENTIAL
        assert "overlay registry is unreadable" in outcome.detail
        sent.assert_not_called()


class TestAPushDoesNotDependOnWhatRanBefore(TestCase):
    """The same push, whatever an earlier test in the worker left in the process."""

    def _sent_under(self, ambient: dict[str, str]) -> Mock:
        with patch.dict(os.environ, ambient):
            _, sent = push_with(None)
        return sent

    def test_the_overlay_registry_is_left_empty_for_the_next_test(self) -> None:
        self._sent_under({})

        assert _discover_overlays.cache_info().currsize == 0

    def test_an_unreachable_control_database_does_not_change_it(self) -> None:
        sent = self._sent_under({URL_SETTING: UNREACHABLE_CONTROL_DB_URL})

        assert sent.call_args is not None
        assert sent.call_args.kwargs["env"]["GITLAB_TOKEN"] == CORE_TOKEN

    def test_the_global_git_config_does_not_change_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "gitconfig"
            config.write_text(
                '[url "ssh://git@elsewhere.invalid/"]\n\tinsteadOf = https://gitlab.com/\n', encoding="utf-8"
            )

            sent = self._sent_under({"GIT_CONFIG_GLOBAL": str(config)})

        assert sent.call_args is not None
        assert sent.call_args.kwargs["env"]["GITLAB_TOKEN"] == CORE_TOKEN

    def test_an_ambient_role_does_not_change_it(self) -> None:
        sent = self._sent_under({ROLE_SETTING: "worker", "GITLAB_TOKEN": "ambient-token"})

        assert sent.call_args is not None
        assert sent.call_args.kwargs["env"]["GITLAB_TOKEN"] == CORE_TOKEN
