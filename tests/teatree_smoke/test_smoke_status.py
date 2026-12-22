"""Whether a smoke start may run now: one answer for `t3 teatree smoke start` and the dashboard button."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError

from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import smoke_status
from tests._declared_repos import declare, entry
from tests._smoke_host_kit import ISSUE_URL, FakeHost, open_smoke_issue

pytestmark = pytest.mark.usefixtures("factory_scene")


@pytest.fixture(autouse=True)
def _declared_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    project = "example-group/tooling/example-factory"
    declare(monkeypatch, [entry("example-factory", project)], factory_repo="example-factory")


def _refusal_with(host: FakeHost | None) -> str:
    with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
        return smoke_status.start_refusal()


class TestStartRefusal:
    def test_an_open_run_refuses_the_start_and_names_its_issue(self) -> None:
        assert _refusal_with(FakeHost(open_issues=[open_smoke_issue()])) == (
            f"a smoke run is already open: {ISSUE_URL}"
        )

    def test_no_open_run_lets_the_start_go(self) -> None:
        assert _refusal_with(FakeHost()) == ""

    def test_no_code_host_is_an_error_not_a_green_light(self) -> None:
        with pytest.raises(CommandError, match="no code host"):
            _refusal_with(None)

    def test_an_instance_that_names_no_teatree_repository_is_told_which_setting_does(self) -> None:
        with (
            patch.object(smoke_status, "declared_repos", return_value=SimpleNamespace(factory_project="")),
            pytest.raises(CommandError, match=r"instance\.factory_repo"),
        ):
            _refusal_with(FakeHost())


class TestSmokeStatus:
    @pytest.mark.django_db
    def test_the_overlay_offers_the_refusal_to_the_dashboard(self) -> None:
        host = FakeHost(open_issues=[open_smoke_issue()])

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            refusal = get_overlay(FACTORY_OVERLAY).smoke_start_refusal()

        assert refusal == f"a smoke run is already open: {ISSUE_URL}"
