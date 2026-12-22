from unittest.mock import patch

from django.test import TestCase

from teatree.core.models.send_audit import SendAudit
from teatree.forge_writes import audit_link


def audit(channel: str, destination: str) -> SendAudit:
    return SendAudit.objects.create(channel=channel, destination=destination, allowlist_verdict="allowed")


class AuditLinkTests(TestCase):
    def setUp(self) -> None:
        audit_link._pending.set(())

    def test_a_gitlab_audit_row_is_claimed_once_for_its_destination(self) -> None:
        row = audit("gitlab", "gitlab:Group/Proj")
        audit_link.remember(row)

        assert audit_link.claim("gitlab:group/proj") == row.pk
        assert audit_link.claim("gitlab:group/proj") is None

    def test_an_audit_row_for_another_destination_is_not_claimed(self) -> None:
        audit_link.remember(audit("gitlab", "gitlab:group/proj"))

        assert audit_link.claim("gitlab:other/repo") is None

    def test_a_row_that_is_not_gitlab_is_never_remembered(self) -> None:
        audit_link.remember(audit("slack", "slack:C1"))

        assert audit_link.claim("slack:c1") is None

    def test_a_row_expires_after_sixty_seconds(self) -> None:
        with patch("teatree.forge_writes.audit_link.time") as clock:
            clock.monotonic.side_effect = [0.0, 61.0]
            audit_link.remember(audit("gitlab", "gitlab:group/proj"))

            assert audit_link.claim("gitlab:group/proj") is None

    def test_the_latest_matching_row_wins(self) -> None:
        first, second = audit("gitlab", "gitlab:group/proj"), audit("gitlab", "gitlab:group/proj")
        audit_link.remember(first)
        audit_link.remember(second)

        assert audit_link.claim("gitlab:group/proj") == second.pk
