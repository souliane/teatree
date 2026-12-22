"""`t3 teatree smoke start` files one smoke issue on the factory repo, refuses a second, and `--dry-run` writes nothing."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models.ticket_start_record import StartSource
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.smoke_ticket import MARKER, SMOKE_LABEL
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT
from tests._smoke_host_kit import ISSUE_URL, FakeHost, open_smoke_issue

pytestmark = pytest.mark.usefixtures("factory_scene")

STARTED: list[tuple[str, StartSource]] = []


def _smoke(host: FakeHost, *args: str) -> str:
    out = StringIO()
    STARTED.clear()
    with (
        patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host),
        patch(
            "teatree.smoke.smoke_trigger.start_issue",
            side_effect=lambda url, *, approved_by, source: STARTED.append((url, source)),
        ),
    ):
        call_command("smoke", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
@pytest.mark.usefixtures("private_forge_projects", "smoke_filing_allowed")
class TestStart:
    def test_it_files_one_issue_on_the_factory_repo_with_the_box_and_smoke_labels(self) -> None:
        host = FakeHost()

        shown = _smoke(host, "start", "--target", "box-a")

        (created,) = host.created
        assert created["repo"] == FACTORY_PROJECT
        assert created["labels"] == ["factory::box-a", SMOKE_LABEL]
        assert MARKER in str(created["body"])
        assert ISSUE_URL in shown
        assert STARTED == [(ISSUE_URL, StartSource.SMOKE_RUN)], "the manual start starts the run with no card"

    def test_a_dry_run_prints_the_issue_and_writes_nothing(self) -> None:
        host = FakeHost()

        shown = _smoke(host, "start", "--target", "box-a", "--dry-run")

        assert host.created == []
        assert all(word in shown for word in ("Factory smoke test", "factory::box-a", SMOKE_LABEL, MARKER))

    def test_a_second_start_refuses_and_names_the_open_issue(self) -> None:
        host = FakeHost(open_issues=[open_smoke_issue()])

        with pytest.raises(CommandError, match=ISSUE_URL):
            _smoke(host, "start", "--target", "box-a")

        assert host.created == []
        assert host.searched == [(FACTORY_PROJECT, MARKER)]

    def test_an_open_issue_without_the_smoke_label_does_not_block_a_start(self) -> None:
        host = FakeHost(open_issues=[{"web_url": "https://example.test/other", "labels": ["backend"]}])

        _smoke(host, "start", "--target", "box-a")

        assert len(host.created) == 1

    @pytest.mark.parametrize("target", ["Box A", "-x", "a" * 41])
    def test_a_target_that_is_not_a_box_name_is_refused(self, target: str) -> None:
        host = FakeHost()

        with pytest.raises(CommandError, match="not a box name"):
            _smoke(host, "start", "--target", target)

        assert host.created == []

    def test_no_target_on_a_box_with_no_name_is_refused(self) -> None:
        host = FakeHost()

        with (
            patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", ""),
            pytest.raises(CommandError, match="not a box name"),
        ):
            _smoke(host, "start")

        assert host.created == []

    def test_a_forge_that_refuses_the_issue_fails_the_command(self) -> None:
        host = FakeHost()
        host.create_issue = lambda **_: (_ for _ in ()).throw(RuntimeError("403 forbidden"))  # type: ignore[method-assign]

        with pytest.raises(CommandError, match="403 forbidden"):
            _smoke(host, "start", "--target", "box-a")

    def test_no_code_host_fails_the_command(self) -> None:
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=None),
            pytest.raises(CommandError, match="no code host"),
        ):
            call_command("smoke", "start", "--target", "box-a", stdout=StringIO())


@pytest.mark.django_db
class TestStatus:
    def test_it_names_the_open_run_and_writes_nothing(self) -> None:
        host = FakeHost(open_issues=[open_smoke_issue()])

        shown = _smoke(host, "status")

        assert ISSUE_URL in shown
        assert host.created == []

    def test_it_says_so_when_no_run_is_open(self) -> None:
        assert "no smoke run is open" in _smoke(FakeHost(), "status")
