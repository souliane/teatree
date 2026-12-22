"""The owner's recorded words that no repository write may reproduce: grant quotes and overlay stores."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.overlay import OverlayBase
from teatree.core.publishing.owner_words import owner_words_verdict, recorded_owner_words
from teatree.hooks import verbatim_paste

_SAID = "every summary written about a request must use the author's own words and never copy the message"


class _StoreOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree: object) -> list:
        return []

    def owner_words(self) -> list[str]:
        return ["words the overlay store kept"]


class TestRecordedOwnerWords(TestCase):
    def test_every_recorded_grant_quote_is_owner_words_whether_or_not_its_source_was_found(self) -> None:
        OwnerGrant.objects.create(quote="found in its source", source="slack:C1:1.1", recorded_by="t", quote_found=True)
        OwnerGrant.objects.create(quote="not found in its source", source="note", recorded_by="t", quote_found=False)

        with patch("teatree.core.publishing.owner_words.get_all_overlays", return_value={}):
            assert sorted(recorded_owner_words()) == ["found in its source", "not found in its source"]

    def test_every_registered_overlay_adds_the_words_it_stores(self) -> None:
        with patch("teatree.core.publishing.owner_words.get_all_overlays", return_value={"x": _StoreOverlay()}):
            assert recorded_owner_words() == ["words the overlay store kept"]

    def test_an_overlay_keeps_no_owner_words_by_default(self) -> None:
        assert OverlayBase.owner_words(_StoreOverlay()) == []


class TestTheServerSideCheck(TestCase):
    def test_a_reproduction_is_reported(self) -> None:
        assert owner_words_verdict(f"> {_SAID}", [_SAID]).outcome == verbatim_paste.REPRODUCED
