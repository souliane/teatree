"""An overlay's resolved code host reaches the loop through ``OverlayBackends.hosts``.

The factory exposes ``OverlayBackends.hosts`` — one entry per host whose token
resolved — and the loop builds one scanner job per host. ``host`` remains as a
back-compat alias pointing at the first entry.
"""

from dataclasses import replace
from unittest.mock import patch

from django.test import TestCase

import teatree.core.overlay_loader as overlay_loader_mod
from teatree.backends.gitlab import GitLabCodeHost
from teatree.config import get_effective_settings
from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.backend_factory import iter_overlay_backends, reset_backend_caches
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from tests._owner_aliases import register_owner_aliases


class _GitLabTokenConfig(OverlayConfig):
    def get_gitlab_token(self) -> str:
        return "gl-test-token"

    def resolve_pass_key(self, name: str) -> PassKeyResolution:
        entry = {"gitlab_token": "test/gitlab"}.get(name, "")
        source = PassKeySource.DECLARED_DEFAULT if entry else PassKeySource.UNSET
        return PassKeyResolution(f"{name}_pass_key", entry, source)


class _GitLabTokenOverlay(OverlayBase):
    config = _GitLabTokenConfig()

    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree):
        _ = worktree
        return []


def setup_function() -> None:
    reset_backend_caches()


def teardown_function() -> None:
    reset_backend_caches()


def test_overlay_with_a_gitlab_token_exposes_its_host() -> None:
    with (
        patch.object(overlay_loader_mod, "_discover_overlays", return_value={"dual": _GitLabTokenOverlay()}),
        patch(
            "teatree.core.overlays.forge_credential_provider.read_pass",
            side_effect=lambda entry: {"test/gitlab": "gl-test-token"}.get(entry, ""),
        ),
    ):
        backends = iter_overlay_backends()

    [dual] = [b for b in backends if b.name == "dual"]
    hosts = list(dual.hosts)
    assert [type(h).__name__ for h in hosts] == [GitLabCodeHost.__name__]


def test_hosts_is_back_compatible_with_single_host_field() -> None:
    """``host`` keeps returning the first ``hosts`` entry — legacy callers stay green."""
    with (
        patch.object(overlay_loader_mod, "_discover_overlays", return_value={"dual": _GitLabTokenOverlay()}),
        patch(
            "teatree.core.overlays.forge_credential_provider.read_pass",
            side_effect=lambda entry: {"test/gitlab": "gl-test-token"}.get(entry, ""),
        ),
    ):
        backends = iter_overlay_backends()

    [dual] = [b for b in backends if b.name == "dual"]
    assert dual.host is dual.hosts[0]


class TestIdentityAliasesThreaded(TestCase):
    """The DB-home `user_identity_aliases` lands on every overlay's `identities`."""

    def setUp(self) -> None:
        reset_backend_caches()
        self.addCleanup(reset_backend_caches)

    def test_each_backend_carries_the_owner_alias_from_its_own_overlay(self) -> None:
        settings = get_effective_settings()
        with (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"dual": _GitLabTokenOverlay()}),
            patch(
                "teatree.config.get_effective_settings",
                side_effect=lambda name=None: replace(settings, user_identity_aliases=[name or "ambient"]),
            ),
        ):
            [backend] = iter_overlay_backends()
        assert backend.identities == ("dual",)

    def test_identity_aliases_threaded_from_user_settings(self) -> None:
        register_owner_aliases(*["user-main", "user-alt"])

        with patch.object(
            overlay_loader_mod,
            "_discover_overlays",
            return_value={"dual": _GitLabTokenOverlay(), CORE_OVERLAY_NAME: _GitLabTokenOverlay()},
        ):
            backends = iter_overlay_backends()

        [dual] = [b for b in backends if b.name == "dual"]
        assert dual.identities == ("user-main", "user-alt"), f"aliases must reach the backend; got {dual.identities!r}"
