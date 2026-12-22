from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.forge_writes import audit_link
from teatree.seam_default.config import DefaultOverlayConfig
from tests._label_events_kit import registry
from tests.teatree_ticket_intake.test_factory_presence import (
    BILLINGAPI,
    OURS,
    OWNER,
    PRODUCT,
    FakeGitLab,
    _config,
    _scan,
    _ticket,
    _url,
)

pytestmark = pytest.mark.usefixtures("factory_scene")


class TestPresenceProjectScope(TestCase):
    def test_presence_is_written_only_where_the_factory_authors_never_on_the_product(self) -> None:
        self.addCleanup(audit_link._pending.reset, audit_link._pending.set(()))
        registry(OWNER)
        forge = FakeGitLab()
        forge.add(BILLINGAPI, 7)
        forge.add(PRODUCT, 8)
        _ticket(_url(BILLINGAPI, 7))
        _ticket(_url(PRODUCT, 8))
        with patch.object(DefaultOverlayConfig, "_read_secret", return_value="bot-token"):
            _scan(forge, _config())
        assert OURS in forge.state(BILLINGAPI, 7)[0]
        assert not any("example-product" in str(request.url) for request in forge.requests)
