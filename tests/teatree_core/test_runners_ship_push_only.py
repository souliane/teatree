"""A merge request only the ship push opens is read back off the forge after the push, never posted over the API."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.runners import ShipExecutor
from teatree.core.runners.base import RunnerResult
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core.conftest import CommandOverlay

_BRANCH = "ac/42-feat-the-change"
_URL = "https://gitlab.example/acme/product/-/merge_requests/9"
_CI_WAIT = f"{HELD_MERGE_REQUEST}an admin's approval of the branch's CI definition change"


@pytest.fixture
def ticket(tmp_path: Path) -> Ticket:
    upstream = make_git_repo(tmp_path / "upstream")
    checkout = tmp_path / "product"
    run_git(tmp_path, "clone", "--quiet", str(upstream), str(checkout))
    origin = "https://gitlab.example/acme/product.git"
    run_git(checkout, "remote", "set-url", "origin", origin)
    run_git(checkout, "config", f"url.{upstream}.insteadOf", origin)
    run_git(checkout, "checkout", "-q", "-b", _BRANCH)
    (checkout / "settings.toml").write_text("configured = true\n")
    run_git(checkout, "add", "settings.toml")
    run_git(checkout, "commit", "-q", "-m", "feat: the change", "-m", "A configuration change.")
    owner = Ticket.objects.create(overlay="test")
    Worktree.objects.create(
        ticket=owner, overlay="test", repo_path="acme/product", branch=_BRANCH, extra={"worktree_path": str(checkout)}
    )
    owner.merge_extra(set_keys={"ship_invoking_path": str(checkout), "ship_invoking_branch": _BRANCH})
    return owner


def _ship(ticket: Ticket, host: MagicMock, *, push_only_hold: str | None) -> RunnerResult:
    with (
        patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}),
        patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=host),
        patch("teatree.core.runners.ship.push_branch") as push,
    ):
        push.return_value.push_only_hold = push_only_hold
        return ShipExecutor(ticket).run()


def _host(*, listed: str | None) -> MagicMock:
    host = MagicMock()
    host.current_user.return_value = "tester"
    host.create_pr.side_effect = AssertionError("posted over the API")
    host.fetch_open_pr_url_for_branch.return_value = listed
    host.get_pr_open_state.return_value = PrOpenState.OPEN
    return host


@pytest.mark.django_db
class TestAPushOnlyMergeRequestIsReadBack:
    def test_the_request_the_push_opened_is_read_back_and_recorded(self, ticket: Ticket) -> None:
        host = _host(listed=_URL)

        result = _ship(ticket, host, push_only_hold="")

        assert (result.ok, result.detail) == (True, _URL)
        checkout = ticket.worktrees.get().checkout_path
        host.fetch_open_pr_url_for_branch.assert_called_once_with(repo=checkout, branch=_BRANCH)
        assert PullRequest.objects.get(ticket=ticket).url == _URL

    def test_a_withheld_opening_reports_the_checks_reason_and_posts_nothing(self, ticket: Ticket) -> None:
        result = _ship(ticket, _host(listed=""), push_only_hold=_CI_WAIT)

        assert (result.ok, result.detail, result.retryable) == (False, _CI_WAIT, False)
        assert not PullRequest.objects.filter(ticket=ticket).exists()

    def test_a_request_the_forge_does_not_list_yet_is_retried(self, ticket: Ticket) -> None:
        result = _ship(ticket, _host(listed=""), push_only_hold="")

        assert (result.ok, result.retryable) == (False, True)
        assert result.detail.startswith(HELD_MERGE_REQUEST)
