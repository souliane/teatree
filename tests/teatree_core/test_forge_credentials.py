# test-path: cross-cutting

from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree import forge_credentials
from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.models import ConfigSetting
from teatree.core.overlays.forge_credential_provider import build_and_register
from teatree.forge_credentials import (
    ForgeTokenState,
    forge_token_env,
    resolve_named_overlay_token,
    resolve_overlay_token,
    resolve_repo_token,
    resolve_slug_token,
    scrub_active_tokens,
)
from teatree.llm.credentials import Credential
from teatree.utils.secrets import write_pass


@pytest.mark.parametrize("value", ["", "x", "short"])
def test_short_active_token_values_do_not_scrub_unrelated_text(value: str) -> None:
    assert scrub_active_tokens("short example", {"GH_TOKEN": value}) == "short example"


def test_long_active_token_sentinel_is_scrubbed() -> None:
    assert scrub_active_tokens("sentinel-long", {"GH_TOKEN": "sentinel-long"}) == "<redacted>"


@pytest.mark.parametrize(
    ("forge", "token", "env"),
    [
        ("gitlab", "routed", {"GITLAB_TOKEN": "routed"}),
        ("github", "routed", {"FACTORY_GITHUB_PUSH_TOKEN": "routed"}),
        ("gitlab", "", {}),
        ("github", "", {}),
        ("bitbucket", "routed", {}),
    ],
)
def test_a_routed_token_reaches_git_only_under_its_forge_s_helper_variable(
    forge: str, token: str, env: dict[str, str]
) -> None:
    assert forge_token_env(forge, token) == env


def _overlay(*, route: str, source: PassKeySource = PassKeySource.OVERLAY_DB) -> MagicMock:
    overlay = MagicMock()
    overlay.config.resolve_pass_key.return_value = PassKeyResolution("gitlab_token_pass_key", route, source)
    return overlay


@pytest.fixture(autouse=True)
def _registered_provider_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test registers a stub provider; every later test, in any file, resolves through the one it found."""
    monkeypatch.setattr(forge_credentials, "_provider", forge_credentials._provider)


def _register(
    overlay: MagicMock,
    *,
    infer: Callable[[str], str | None] = lambda _target: "owner",
    owned_repos: Callable[[str], dict[str, list[str]]] = lambda _name: {},
) -> None:
    build_and_register(
        get_overlay=lambda _name=None: overlay,
        get_overlay_for_repo=lambda _repo: overlay,
        infer_overlay_for_url=infer,
        all_overlay_names=lambda: ["owner"],
        owned_repos=owned_repos,
    )


def test_overlay_token_preserves_token_unset_and_unreadable() -> None:
    overlay = _overlay(route="owner/gitlab")
    _register(overlay)
    with patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="routed-token"):
        token = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")

    overlay.config.resolve_pass_key.return_value = PassKeyResolution("gitlab_token_pass_key", "", PassKeySource.UNSET)
    unset = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")
    overlay.config.resolve_pass_key.return_value = PassKeyResolution(
        "gitlab_token_pass_key", "", PassKeySource.UNREADABLE
    )
    unreadable = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")

    assert (token.state, token.token, token.overlay_name) == (ForgeTokenState.TOKEN, "routed-token", "owner")
    assert unset.state is ForgeTokenState.UNSET
    assert unreadable.state is ForgeTokenState.UNREADABLE


def test_repo_token_uses_owning_overlay_and_ignores_hostile_ambient(monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "hostile-gh")
    monkeypatch.setenv("GITHUB_TOKEN", "hostile-github")
    monkeypatch.setenv("FACTORY_GH_TOKEN", "bootstrap-only")
    overlay = _overlay(route="owner/gitlab")
    infer = MagicMock(return_value="owner")
    _register(overlay, infer=infer)
    with (
        patch(
            "teatree.core.overlays.forge_credential_provider.git.remote_url",
            return_value="git@gitlab.com:owner/repo.git",
        ),
        patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="db-routed"),
    ):
        resolution = resolve_repo_token("/repo", credential="gitlab_token")

    infer.assert_called_once_with("git@gitlab.com:owner/repo.git")
    assert resolution.state is ForgeTokenState.TOKEN
    assert resolution.token == "db-routed"


def test_an_ambient_dispatch_token_never_stands_in_for_an_empty_store_entry(monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "dispatch-token")
    monkeypatch.setenv("T3_ROUTED_GH_TOKEN_KEY", "owner/gitlab")
    overlay = _overlay(route="owner/gitlab")
    _register(overlay)
    with patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value=""):
        resolution = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")

    assert resolution.state is ForgeTokenState.UNSET
    assert resolution.token == ""


def test_routed_missing_secret_is_unset_and_store_failure_is_unreadable() -> None:
    overlay = _overlay(route="owner/gitlab")
    _register(overlay)
    with patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value=""):
        missing = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")
    with patch(
        "teatree.core.overlays.forge_credential_provider.read_pass",
        side_effect=RuntimeError("gpg failed"),
    ):
        failed = resolve_overlay_token(overlay, credential="gitlab_token", overlay_name="owner")

    assert missing.state is ForgeTokenState.UNSET
    assert failed.state is ForgeTokenState.UNREADABLE
    assert "gpg failed" in failed.detail


def test_slug_token_uses_unique_owner_and_preserves_unreadable_route(monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "hostile-gh")
    overlay = _overlay(route="", source=PassKeySource.UNREADABLE)
    _register(
        overlay,
        infer=lambda _target: None,
        owned_repos=lambda _name: {"gitlab.com": ["acme"]},
    )

    resolution = resolve_slug_token("acme/widget", forge="gitlab", credential="gitlab_token")

    assert resolution.overlay_name == "owner"
    assert resolution.state is ForgeTokenState.UNREADABLE
    assert resolution.token == ""


class TestTheRoutedForgeTokenIsRecorded(TestCase):
    def test_a_token_read_from_the_routed_entry_joins_the_resolved_credentials(self) -> None:
        ConfigSetting.objects.set_value("gitlab_token_pass_key", "t3-teatree/gitlab", scope="t3-teatree")
        write_pass("t3-teatree/gitlab", "glpat-routed-forge-token")

        resolution = resolve_named_overlay_token("t3-teatree", credential="gitlab_token")

        assert (resolution.state, resolution.token) == (ForgeTokenState.TOKEN, "glpat-routed-forge-token")
        assert Credential.resolved_values() == {"glpat-routed-forge-token"}
