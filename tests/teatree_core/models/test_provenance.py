"""core.provenance: the trust classifier the ingestion chokepoint stamps.

``OWNER`` only for an identity an active admin registered, matched by platform and handle; every other actor —
colleague, stranger, the same handle on another platform, blank — resolves to the fail-closed ``PUBLIC``.
"""

from django.test import TestCase

from teatree.core.models.provenance import Provenance, classify_provenance
from teatree.core.operator_auth.dashboard_roles import DashRole
from tests._registered_person import registered


class TestProvenanceVocabulary:
    def test_only_owner_is_trusted(self) -> None:
        # The floor's UNTRUSTED set is "everything except owner" — pin the members.
        untrusted = {Provenance.PUBLIC, Provenance.WEB, Provenance.TRUSTED_COLLEAGUE}
        assert Provenance.OWNER not in untrusted
        assert set(Provenance) == untrusted | {Provenance.OWNER}


class TestClassifyProvenance(TestCase):
    def test_an_admin_s_registered_slack_account_is_owner(self) -> None:
        registered("gitlab:the.owner", "slack:U0THEOWNER")

        assert classify_provenance("slack", "U0THEOWNER") is Provenance.OWNER

    def test_the_admin_s_forge_handle_posting_as_an_actor_of_another_platform_is_public(self) -> None:
        registered("gitlab:the.owner", "slack:U0THEOWNER")

        assert [classify_provenance(source, "the.owner") for source in ("github", "slack", "")] == [
            Provenance.PUBLIC
        ] * 3

    def test_a_forge_handle_matches_in_any_case_on_its_own_platform(self) -> None:
        registered("gitlab:the.owner")

        assert classify_provenance("gitlab", "The.Owner") is Provenance.OWNER

    def test_a_registered_colleague_an_unknown_and_a_blank_actor_are_public(self) -> None:
        registered("gitlab:a.colleague", role=DashRole.COLLABORATOR)

        assert [classify_provenance("gitlab", actor) for actor in ("a.colleague", "some-stranger", "")] == [
            Provenance.PUBLIC
        ] * 3
