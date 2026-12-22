import pytest
from django.test import TestCase

from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanner_factories import _pr_sweep_scanner_for
from teatree.loop.scanners import PrSweepScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError, ScannerErrorClass
from tests._followup_forge_kit import (
    BILLINGAPI,
    FORBIDDEN,
    NOT_FOUND,
    SKILLS,
    FakeForge,
    backend_over,
    overlay_following,
    serving,
)

pytestmark = pytest.mark.usefixtures("factory_scene")


def _factory_followup_repos() -> list[str]:
    return get_overlay(FACTORY_OVERLAY).get_followup_repos()


def _sweep_for(overlay: object) -> PrSweepScanner:
    scanner = _pr_sweep_scanner_for(backend_over(overlay), slack_user_id="")
    assert isinstance(scanner, PrSweepScanner)
    return scanner


class TestOverlaySweepScanner(TestCase):
    def test_is_built_over_the_followed_repos(self) -> None:
        scanner = _sweep_for(get_overlay(FACTORY_OVERLAY))
        assert scanner.repos == tuple(_factory_followup_repos())


@pytest.mark.usefixtures("owned_example_group")
class TestOverlaySweepOfAnUnreadableRepository(TestCase):
    def test_a_repository_answering_404_is_named_in_a_warning_and_the_others_are_still_swept(self) -> None:
        forge = FakeForge(projects={SKILLS: NOT_FOUND, BILLINGAPI: []})
        scanner = _sweep_for(overlay_following(SKILLS, BILLINGAPI))
        with serving(forge), self.assertLogs("teatree.loop.scanners.pr_sweep_gitlab", "WARNING") as logged:
            assert scanner.scan() == []
        assert forge.project_lookups == [SKILLS, BILLINGAPI]
        assert any(SKILLS in line for line in logged.output)

    def test_a_repository_answering_403_still_raises_an_auth_error(self) -> None:
        forge = FakeForge(projects={SKILLS: FORBIDDEN, BILLINGAPI: []})
        scanner = _sweep_for(overlay_following(SKILLS, BILLINGAPI))
        with serving(forge), pytest.raises(ScannerError) as raised:
            scanner.scan()
        assert raised.value.error_class is ScannerErrorClass.AUTH
