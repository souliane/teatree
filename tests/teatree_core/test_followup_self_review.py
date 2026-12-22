from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.config import UserSettings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.loop.scanner_factories import _self_pr_review_scanner_for
from teatree.loop.scanners import ClaudeSelfPrReviewScanner
from teatree.types import ScannerError
from tests._followup_forge_kit import (
    BILLINGAPI,
    NOT_FOUND,
    TOKEN_HOLDER,
    FakeForge,
    backend_over,
    merge_request,
    overlay_following,
    serving,
)

pytestmark = pytest.mark.usefixtures("factory_scene")

_CLIENT = "example-group/example-client"
_OWNER = "alice"
_BOT = "factory-bot"
_COLLEAGUE = "bob"
_UNAUTHORIZED = 401

_LISTING_LOGGER = "teatree.loop.scanners.self_pr_gitlab"


def _scanner(*repos: str, backend: OverlayBackends | None = None) -> ClaudeSelfPrReviewScanner:
    with patch("teatree.loop.scanner_factories._effective_settings_for_overlay", return_value=UserSettings()):
        scanner = _self_pr_review_scanner_for(backend or backend_over(overlay_following(*repos)))
    assert isinstance(scanner, ClaudeSelfPrReviewScanner)
    return scanner


def _scan(forge: FakeForge, *repos: str) -> list:
    scanner = _scanner(*(repos or (_CLIENT, BILLINGAPI)))
    with serving(forge):
        return scanner.scan()


@pytest.mark.real_review_routes
class TestAFactoryReviewedRepoIsStillSelfReviewed(TestCase):
    def test_an_billingapi_merge_request_is_self_reviewed_while_a_review_request_for_it_is_refused(self) -> None:
        owner_mr = merge_request(7, author=_OWNER)

        signals = _scan(FakeForge(projects={BILLINGAPI: [owner_mr]}), BILLINGAPI)

        assert [signal.payload["pr_url"] for signal in signals] == [owner_mr["web_url"]]
        assert mr_url_is_reviewed_by_factory(
            f"https://gitlab.com/{BILLINGAPI}/-/merge_requests/7", overlay_name="t3-teatree"
        )


class TestOwnerMergeRequestsOnGitLab(TestCase):
    def test_one_review_is_dispatched_for_the_owners_merge_request_only(self) -> None:
        owner_mr = merge_request(7, author=_OWNER)
        forge = FakeForge(
            projects={
                _CLIENT: NOT_FOUND,
                BILLINGAPI: [owner_mr, merge_request(8, author=_BOT), merge_request(9, author=_COLLEAGUE)],
            }
        )
        signals = _scan(forge)
        assert [(signal.kind, signal.payload["pr_url"]) for signal in signals] == [
            ("self_pr_review.dispatch", owner_mr["web_url"])
        ]

    def test_the_token_holders_merge_requests_are_listed_when_no_owner_login_is_configured(self) -> None:
        bot_mr = merge_request(8, author=TOKEN_HOLDER)
        forge = FakeForge(projects={BILLINGAPI: [merge_request(7, author=_OWNER), bot_mr]})
        scanner = _scanner(BILLINGAPI)
        with (
            serving(forge),
            patch(
                "teatree.approvals.self_review_author.get_effective_settings",
                return_value=UserSettings(user_identity_aliases=[]),
            ),
        ):
            signals = scanner.scan()

        assert [signal.payload["pr_url"] for signal in signals] == [bot_mr["web_url"]]

    def test_a_draft_merge_request_is_not_reviewed(self) -> None:
        forge = FakeForge(projects={BILLINGAPI: [merge_request(7, author=_OWNER, draft=True)]})
        assert _scan(forge, BILLINGAPI) == []

    def test_a_head_whose_pipeline_has_not_settled_is_not_reviewed(self) -> None:
        for status in ("running", "failed"):
            with self.subTest(status=status):
                forge = FakeForge(projects={BILLINGAPI: [merge_request(7, author=_OWNER)]}, pipelines={7: status})
                assert _scan(forge, BILLINGAPI) == []

    def test_a_head_whose_pipeline_cannot_be_read_is_still_reviewed(self) -> None:
        forge = FakeForge(
            projects={BILLINGAPI: [merge_request(7, author=_OWNER)]}, pipelines={7: httpx.ConnectError("down")}
        )
        assert [signal.kind for signal in _scan(forge, BILLINGAPI)] == ["self_pr_review.dispatch"]

    def test_the_paths_a_merge_request_changes_pick_the_review_variant(self) -> None:
        forge = FakeForge(
            projects={BILLINGAPI: [merge_request(7, author=_OWNER)]},
            changed_paths={7: ["app/migrations/0002_add_column.py"]},
        )
        assert [signal.payload["variant"] for signal in _scan(forge, BILLINGAPI)] == ["claude:adversarial-review"]


class TestARepositoryTheLoginCannotRead(TestCase):
    def test_it_is_named_in_a_warning_and_the_repositories_after_it_are_still_reviewed(self) -> None:
        owner_mr = merge_request(7, author=_OWNER)
        forge = FakeForge(projects={_CLIENT: NOT_FOUND, BILLINGAPI: [owner_mr]})
        scanner = _scanner(_CLIENT, BILLINGAPI)
        with serving(forge), self.assertLogs(_LISTING_LOGGER, "WARNING") as logged:
            signals = scanner.scan()
        assert [signal.payload["pr_url"] for signal in signals] == [owner_mr["web_url"]]
        assert any(_CLIENT in line for line in logged.output)

    def test_a_refused_lookup_raises_to_the_dispatcher_instead_of_reading_as_no_merge_requests(self) -> None:
        forge = FakeForge(projects={_CLIENT: _UNAUTHORIZED, BILLINGAPI: [merge_request(7, author=_OWNER)]})
        with pytest.raises(ScannerError) as raised:
            _scan(forge)
        assert raised.value.scanner == "self_pr_review"
        assert "401" in raised.value.detail
        assert forge.project_lookups == [_CLIENT]


class TestForgeRouting(TestCase):
    def test_a_repository_no_namespace_declares_is_read_on_gitlab_the_only_forge(self) -> None:
        owner_mr = merge_request(7, author=_OWNER)
        signals = _scan(FakeForge(projects={"nowhere/undeclared": [owner_mr]}), "nowhere/undeclared")
        assert [signal.payload["pr_url"] for signal in signals] == [owner_mr["web_url"]]
