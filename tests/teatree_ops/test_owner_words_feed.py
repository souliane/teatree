"""The owner's words core still holds feed the repository-write check; the store keeps no copy of them."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.publishing.owner_words import owner_words_verdict, recorded_owner_words
from teatree.core.send_proxy import OwnerWordsRefusedError, route_forge_write
from teatree.hooks import verbatim_paste
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.seam_default.overlay import DefaultOverlay
from tests._owner_ask_kit import filed_ask, owner_dm, owner_says, raised_obligation, register_owner

_TYPED = "write every review summary in the author voice and never paste what the requester typed in chat"
_FILED = "the landing branch carries finished changes only and leaves every half started change for later"


class TestTheOwnerAskStoreFeedsTheCheck(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_direct_message_the_owner_sent_is_owner_words(self) -> None:
        owner_dm("1730000000.000100", text=_TYPED)
        assert _TYPED in DefaultOverlay().owner_words()

    def test_an_ask_filed_from_his_direct_message_still_has_his_words_in_the_check_and_none_in_the_store(self) -> None:
        owner_dm("1730000000.000200", text=_FILED)
        OwnerAskMessage.objects.get().file(summary="a summary written by an agent")

        assert DefaultOverlay().owner_words().count(_FILED) == 1

    def test_a_direct_message_from_someone_who_is_not_the_owner_is_not_owner_words(self) -> None:
        owner_dm("1730000000.000300", user="U0STRANGER", text=_TYPED)
        assert DefaultOverlay().owner_words() == []

    def test_a_message_kept_as_digests_feeds_the_check_without_any_text(self) -> None:
        filed_ask(_FILED)
        owner_says(_TYPED)

        words = DefaultOverlay().owner_words()

        assert words
        assert all(isinstance(word, frozenset) for word in words)
        for typed in (_TYPED, _FILED):
            assert owner_words_verdict(f"> {' '.join(typed.split()[:8])}", words).outcome == verbatim_paste.REPRODUCED
        assert owner_words_verdict(f"> {' '.join(_TYPED.split()[:7])}", words).outcome == verbatim_paste.CLEAN

    def test_an_obligation_a_scanner_raised_is_not_owner_words(self) -> None:
        raised_obligation("rebase the stale review branch onto main before the next merge round starts today")
        assert DefaultOverlay().owner_words() == []

    def test_the_registered_overlay_feeds_the_core_reader(self) -> None:
        owner_dm("1730000000.000400", text=_TYPED)
        assert _TYPED in recorded_owner_words()

    def test_a_forge_write_that_reproduces_a_captured_message_is_refused_on_a_private_repo(self) -> None:
        owner_dm("1730000000.000500", text=_TYPED)
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:acme/private-notes"])
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
            pytest.raises(OwnerWordsRefusedError),
        ):
            route_forge_write(forge="gitlab", repo="acme/private-notes", text=f"> {_TYPED}", action="note", target="t")
