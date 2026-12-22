"""The forge confirms a carried branch only for an open request of it; an answer short of that refuses with its reason.

A forge that cannot be read, its project included, raises instead, so the caller waits a round rather than refuse.
"""

from collections.abc import Iterator
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.backends.github import GitHubCodeHost
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.carried_branch_read import CarriedBranchUnreadError, carried_refusal
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._carried_forge_kit import (
    CARRIED,
    OTHER_HOST,
    PROJECT_ID,
    REQUEST,
    SLUG,
    ForgeAnswers,
    ForgeFake,
    overlay_not_installed,
)

_PUSHED_TO = f"https://gitlab.com/{SLUG}.git"
_HOST_LOOKUP = "teatree.core.backend_factory.code_host_for_repo_from_overlay"


def _confirmed(address: str = _PUSHED_TO) -> bool:
    return not carried_refusal("checkout", address=address, branch=CARRIED, request_url=REQUEST)


@pytest.mark.django_db
class TestTheForgesWordOnACarriedBranch:
    @pytest.fixture(autouse=True)
    def _forge(self) -> Iterator[None]:
        with ForgeFake().served() as fake:
            self.fake = fake
            yield

    def test_an_open_request_of_the_branch_written_by_the_owner_is_confirmed(self) -> None:
        assert _confirmed()

    def test_state_source_and_author_come_from_one_request_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        endpoint = f"/api/v4/projects/{PROJECT_ID}/merge_requests/68"
        respond = ForgeAnswers.respond

        def request_closes_after_first_read(answers: ForgeAnswers, request: httpx.Request) -> httpx.Response:
            if request.url.path == endpoint and self.fake.asked.count(endpoint) > 1:
                answers = ForgeAnswers(state="closed")
            return respond(answers, request)

        monkeypatch.setattr(ForgeAnswers, "respond", request_closes_after_first_read)

        assert _confirmed()
        assert self.fake.asked.count(endpoint) == 1

    @pytest.mark.parametrize("username", [None, 42, False, "  "])
    def test_a_declared_author_still_needs_a_named_reading_account(
        self, monkeypatch: pytest.MonkeyPatch, username: str | int | None
    ) -> None:
        monkeypatch.setattr(
            "teatree.core.self_forge_identities.declared_identities_for_url", lambda _url: ("the-owner",)
        )
        self.fake.answers = ForgeAnswers(bodies={"user": {"username": username}})

        with pytest.raises(CarriedBranchUnreadError, match="did not name the account"):
            _confirmed()

    @pytest.mark.parametrize(
        ("answers", "reason"),
        [
            pytest.param(ForgeAnswers(listed_default=True), "is the default branch", id="a branch listed as default"),
            pytest.param(ForgeAnswers(target_project_id=PROJECT_ID + 1), "does not come from", id="another target"),
            pytest.param(ForgeAnswers(author="a-colleague"), "a-colleague", id="a request someone else wrote"),
        ],
    )
    def test_an_answer_short_of_a_confirmed_request_refuses_with_its_reason(
        self, answers: ForgeAnswers, reason: str
    ) -> None:
        self.fake.answers = answers

        with pytest.raises(CarriedBranchUnreadError, match=reason):
            _confirmed()

    @pytest.mark.parametrize("answers", [ForgeAnswers(request_status=404), ForgeAnswers(branch_status=404)])
    def test_only_a_confirmed_missing_request_or_branch_is_absent(self, answers: ForgeAnswers) -> None:
        self.fake.answers = answers

        assert not _confirmed()

    @pytest.mark.parametrize("endpoint", ["merge_requests/68", f"repository/branches/{CARRIED}"])
    @pytest.mark.parametrize("body", [None, [], {}, {"state": None}, {"default": False, "protected": None}])
    def test_an_incomplete_successful_read_waits(self, endpoint: str, body: object) -> None:
        self.fake.answers = ForgeAnswers(bodies={f"projects/{PROJECT_ID}/{endpoint}": body})

        with pytest.raises(CarriedBranchUnreadError, match=endpoint.split("/", maxsplit=1)[0]):
            _confirmed()

    @pytest.mark.parametrize(
        ("endpoint", "field", "value"),
        [
            ("merge_requests/68", "state", None),
            ("merge_requests/68", "source_branch", ""),
            ("merge_requests/68", "source_project_id", True),
            ("merge_requests/68", "target_project_id", "41"),
            (f"repository/branches/{CARRIED}", "name", "another-branch"),
            (f"repository/branches/{CARRIED}", "protected", None),
            (f"repository/branches/{CARRIED}", "default", 0),
        ],
    )
    def test_every_decision_field_must_be_readable(self, endpoint: str, field: str, value: object) -> None:
        path = f"projects/{PROJECT_ID}/{endpoint}"
        body = ForgeAnswers()._answer(path)
        assert isinstance(body, dict)
        self.fake.answers = ForgeAnswers(bodies={path: {**body, field: value}})

        with pytest.raises(CarriedBranchUnreadError, match=field):
            _confirmed()

    def test_a_hostless_forge_configuration_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "gitlab_url", "/api/v4")
        self.fake.client_host = ""

        with pytest.raises(CarriedBranchUnreadError, match="host"):
            _confirmed()

    @pytest.mark.parametrize(
        "address",
        [
            f"ssh://git@gitlab.com/{SLUG}.git",
            f"ssh://git@gitlab.com:22/{SLUG}.git",
            f"git@gitlab.com:{SLUG}.git",
            f"https://gitlab.com:443/{SLUG}.git",
        ],
    )
    def test_every_spelling_of_the_pushed_host_is_confirmed(self, address: str) -> None:
        assert _confirmed(address)

    def test_a_request_of_another_project_than_the_pushed_one_confirms_nothing(self) -> None:
        with pytest.raises(CarriedBranchUnreadError, match="not the project"):
            _confirmed("https://gitlab.com/example-group/another-product.git")

    def test_a_forge_whose_merge_requests_cannot_be_read_confirms_nothing(self) -> None:
        with (
            patch(_HOST_LOOKUP, return_value=GitHubCodeHost()),
            pytest.raises(CarriedBranchUnreadError, match="not one whose merge requests can be read"),
        ):
            _confirmed()

    def test_an_address_off_the_configured_forge_confirms_nothing(self) -> None:
        self.fake.client_host = OTHER_HOST

        with pytest.raises(CarriedBranchUnreadError, match="is not on the configured forge"):
            _confirmed(f"https://{OTHER_HOST}/{SLUG}.git")

    @pytest.mark.parametrize("error", [TypeError("another shape"), KeyError("id")])
    def test_a_read_that_raises_says_the_forge_could_not_be_read(self, error: Exception) -> None:
        with patch(_HOST_LOOKUP, side_effect=error), pytest.raises(CarriedBranchUnreadError, match=CARRIED):
            _confirmed()

    def test_a_project_the_forge_does_not_show_says_the_forge_could_not_be_read(self) -> None:
        self.fake.answers = ForgeAnswers(project_found=False)

        with pytest.raises(CarriedBranchUnreadError, match=SLUG):
            _confirmed()

    def test_a_checkout_whose_overlay_is_not_installed_says_the_forge_could_not_be_read(self) -> None:
        with overlay_not_installed(), pytest.raises(CarriedBranchUnreadError, match=CARRIED):
            _confirmed()

    def test_a_factory_overlay_that_is_not_installed_says_the_forge_could_not_be_read(self) -> None:
        missing = ImproperlyConfigured("Overlay 'factory' not found")

        with (
            patch("teatree.forge_client.trusted_forge.get_overlay", side_effect=missing),
            pytest.raises(CarriedBranchUnreadError, match=CARRIED),
        ):
            _confirmed()

    def test_a_forge_client_naming_no_host_says_the_forge_could_not_be_read(self) -> None:
        self.fake.client_host = ""

        with pytest.raises(CarriedBranchUnreadError, match=CARRIED):
            _confirmed()
