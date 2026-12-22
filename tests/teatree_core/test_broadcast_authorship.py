from unittest.mock import patch

import pytest
from django.test import TestCase

from tests._broadcast_scan_kit import GitlabForge, answer, api_url, mr_url, scan_message
from tests._registered_person import registered

pytestmark = pytest.mark.usefixtures("factory_scene")

_BILLINGAPI = mr_url("tooling/billingapi", 7)
_BILLINGAPI_API = api_url("tooling/billingapi", 7)
_OWNER = "the-owner"
_BOT = "a-declared-bot"
_COLLEAGUE = "a-colleague"


class TestTheOwnAuthorSkipReadsIdentitiesNotRepositoryTrust(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value="PRIVATE"))
        self.enterContext(patch("teatree.hooks.foreign_mr_cli.declared_self_identities_raw", return_value=(_BOT,)))
        self.enterContext(
            patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="not-a-real-credential")
        )

    def _scan(self, author: str) -> list[dict[str, object]]:
        forge = GitlabForge({_BILLINGAPI_API: answer(author=author)})
        with patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)):
            signals = scan_message(f"please review {_BILLINGAPI}", owner_identities=(_OWNER,))
        return [{"kind": signal.kind, **signal.payload} for signal in signals]

    def test_a_colleagues_open_merge_request_on_a_private_repository_is_reviewed_without_the_adversarial_flag(
        self,
    ) -> None:
        [signal] = self._scan(_COLLEAGUE)

        assert (signal["kind"], signal["mr_url"]) == ("slack.review_intent", _BILLINGAPI)
        assert "adversarial" not in signal

    def test_the_owner_registered_as_a_person_and_the_bot_are_skipped_and_a_colleague_is_reviewed(self) -> None:
        registered(f"gitlab:{_OWNER}")

        assert [signal["kind"] for signal in self._scan(_COLLEAGUE)] == ["slack.review_intent"]
        assert self._scan(_OWNER) == []
        assert self._scan(_BOT) == []

    def test_the_owners_own_merge_request_is_not_reviewed(self) -> None:
        assert self._scan(_OWNER) == []

    def test_a_merge_request_by_the_hosts_declared_bot_is_not_reviewed(self) -> None:
        assert self._scan(_BOT) == []
