"""The worker derives its own forge logins from its tokens and stores them for the hooks."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.operator_auth.forge_identity_derivation import (
    NoForgeIdentityError,
    derive_forge_identities,
    settle_forge_identities,
)
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY

_OVERLAY = SimpleNamespace(config=SimpleNamespace(gitlab_url="https://gitlab.example.com/api/v4"))


class _Host:
    def __init__(self, forge: str, login: str | Exception) -> None:
        self.forge = forge
        self._login = login

    def current_user(self) -> str:
        if isinstance(self._login, Exception):
            raise self._login
        return self._login


def _forges(*hosts: _Host):
    provider = SimpleNamespace(get_code_hosts=lambda _overlay: list(hosts))
    return (
        patch("teatree.core.operator_auth.forge_identity_derivation.get_all_overlays", return_value={"stub": _OVERLAY}),
        patch("teatree.core.operator_auth.forge_identity_derivation.get_backend_provider", return_value=provider),
    )


class TestDeriveForgeIdentities(TestCase):
    def test_each_host_maps_to_the_login_its_token_authenticates_as(self) -> None:
        listing, provider = _forges(_Host("gitlab", "factory-bot"), _Host("github", "factory-gh"))
        with listing, provider:
            assert derive_forge_identities() == {"gitlab.example.com": ["factory-bot"], "github.com": ["factory-gh"]}

    def test_a_host_that_cannot_name_itself_adds_nothing_and_the_others_still_derive(self) -> None:
        listing, provider = _forges(_Host("gitlab", RuntimeError("down")), _Host("github", "factory-gh"))
        with listing, provider:
            assert derive_forge_identities() == {"github.com": ["factory-gh"]}


class TestSettleForgeIdentities(TestCase):
    def test_the_derived_map_is_stored_where_the_hooks_read_it(self) -> None:
        listing, provider = _forges(_Host("gitlab", "factory-bot"))
        with listing, provider:
            line = settle_forge_identities()

        assert ConfigSetting.objects.get_effective(DERIVED_IDENTITIES_KEY) == {"gitlab.example.com": ["factory-bot"]}
        assert "gitlab.example.com=['factory-bot']" in line

    def test_no_login_raises_and_leaves_the_stored_map_untouched(self) -> None:
        ConfigSetting.objects.set_value(DERIVED_IDENTITIES_KEY, {"gitlab.example.com": ["earlier-bot"]})
        listing, provider = _forges(_Host("gitlab", ""))
        with listing, provider, pytest.raises(NoForgeIdentityError):
            settle_forge_identities()

        assert ConfigSetting.objects.get_effective(DERIVED_IDENTITIES_KEY) == {"gitlab.example.com": ["earlier-bot"]}
