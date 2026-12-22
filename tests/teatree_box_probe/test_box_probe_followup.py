from contextlib import AbstractContextManager
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.box_probe.box_probe_followup import followup_repos_row
from teatree.box_probe.box_probe_rows import Row, State
from teatree.config import repos_row
from teatree.config.repos_row import RowRead
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._followup_forge_kit import CHARTS, FORBIDDEN, NOT_FOUND, SKILLS, FakeForge

pytestmark = pytest.mark.usefixtures("factory_scene")


def _followed() -> list[str]:
    return get_overlay(FACTORY_OVERLAY).get_followup_repos()


def _every_followed_repo_readable() -> FakeForge:
    return FakeForge(projects={slug: [] for slug in _followed()})


def _row_over(forge: FakeForge | None) -> Row:
    with patch("teatree.box_probe.box_probe_followup.code_host_from_overlay", return_value=forge):
        return followup_repos_row()


class TestFollowupReposRow(TestCase):
    def test_is_ok_when_every_followed_repository_is_readable(self) -> None:
        row = _row_over(_every_followed_repo_readable())
        assert (row.check, row.state) == ("followup-repos", State.OK)
        assert f"all {len(_followed())} followed-up repositories" in row.detail

    def test_warns_with_the_count_and_each_unreadable_repository_and_its_status(self) -> None:
        forge = _every_followed_repo_readable()
        forge.projects |= {SKILLS: NOT_FOUND, CHARTS: FORBIDDEN}
        row = _row_over(forge)
        assert row.state is State.WARN
        assert row.detail.startswith(f"2 of {len(_followed())} followed-up repositories unreadable")
        assert f"{SKILLS} (404)" in row.detail
        assert f"{CHARTS} (HTTP 403)" in row.detail

    def test_names_the_error_type_and_never_its_text(self) -> None:
        forge = _every_followed_repo_readable()
        forge.projects[SKILLS] = httpx.RemoteProtocolError("dropped, with glpat-secret in the request")
        row = _row_over(forge)
        assert f"{SKILLS} (RemoteProtocolError)" in row.detail
        assert "glpat-secret" not in row.detail

    def test_an_unreachable_forge_warns_after_one_request_instead_of_one_per_repository(self) -> None:
        forge = FakeForge(projects={slug: httpx.ConnectError("down") for slug in _followed()})
        row = _row_over(forge)
        assert row.state is State.WARN
        assert "not probed" in row.detail
        assert len(forge.project_lookups) == 1

    def test_a_forge_too_slow_to_answer_warns_after_one_request_instead_of_one_per_repository(self) -> None:
        forge = FakeForge(projects={slug: httpx.ReadTimeout("slow") for slug in _followed()})
        row = _row_over(forge)
        assert row.state is State.WARN
        assert "not probed" in row.detail
        assert len(forge.project_lookups) == 1

    def test_a_venue_with_no_gitlab_backend_warns(self) -> None:
        assert _row_over(None).state is State.WARN

    def test_declarations_that_cannot_be_read_warn_instead_of_stopping_the_probe(self) -> None:
        forge = _every_followed_repo_readable()
        with _stored_row(RowRead(None, readable=False)):
            row = _row_over(forge)

        assert (row.state, "could not be read" in row.detail) == (State.WARN, True)

    def test_no_declared_repository_to_follow_up_warns_instead_of_reading_all_zero_readable(self) -> None:
        with _stored_row(RowRead(None, readable=True)):
            row = _row_over(FakeForge(projects={}))

        assert (row.state, row.detail) == (State.WARN, "no followed-up repository is declared, so none was probed")


def _stored_row(read: RowRead) -> AbstractContextManager[object]:
    return patch.object(repos_row._STATE, "pinned", read)
