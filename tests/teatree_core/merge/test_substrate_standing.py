"""The standing substrate grant — what a question gate may treat as already held."""

import pytest

from teatree.core.merge.substrate_standing import SubstrateStandingAuthorization, configured_substrate_grant
from tests._substrate_grant import record_substrate_auto_merge_grant

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

OVERLAY = "t3-teatree"
OWNER = "owner:standing"


class TestConfiguredSubstrateGrant:
    def test_the_recorded_grant_names_its_owner(self) -> None:
        record_substrate_auto_merge_grant(OVERLAY, OWNER)

        assert configured_substrate_grant(overlay_name=OVERLAY) == SubstrateStandingAuthorization(delegated_by=OWNER)

    def test_no_grant_is_no_authorization(self) -> None:
        assert not configured_substrate_grant(overlay_name=OVERLAY)

    def test_a_grant_for_another_overlay_is_no_authorization(self) -> None:
        record_substrate_auto_merge_grant("another-overlay", OWNER)

        assert not configured_substrate_grant(overlay_name=OVERLAY)

    def test_a_grant_whose_quote_is_not_in_its_source_is_no_authorization(self) -> None:
        grant = record_substrate_auto_merge_grant(OVERLAY, OWNER)
        grant.quote_found = False
        grant.save(update_fields=["quote_found"])

        assert not configured_substrate_grant(overlay_name=OVERLAY)

    def test_an_unresolved_overlay_is_no_authorization(self) -> None:
        record_substrate_auto_merge_grant(OVERLAY, OWNER)

        assert not configured_substrate_grant(overlay_name="  ")
