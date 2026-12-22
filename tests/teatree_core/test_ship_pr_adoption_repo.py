"""A branch name shared by two repos cannot identify the PR a ship may reuse."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_protocols import PrOpenState
from teatree.core.forge_push_refs import BranchRef
from teatree.core.merge.pr_url_record import record_pr_url, record_unverified_pr_url
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.runners import ShipExecutor
from teatree.core.runners.base import RunnerResult
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core.conftest import CommandOverlay

_BRANCH = "shared-configuration-change"
_NEW_URL = "https://gitlab.example/acme/backend/-/merge_requests/8"
_SERVICE_URL = "https://gitlab.example/acme/service/-/merge_requests/7"


def _checked(checkout: Path) -> BranchRef:
    return BranchRef(_BRANCH).pinned(run_git(checkout, "rev-parse", _BRANCH))


def _checkout(tmp_path: Path, name: str) -> Path:
    upstream = make_git_repo(tmp_path / f"{name}-upstream")
    checkout = tmp_path / name
    run_git(tmp_path, "clone", "--quiet", str(upstream), str(checkout))
    origin = f"https://gitlab.example/acme/{name}.git"
    run_git(checkout, "remote", "set-url", "origin", origin)
    run_git(checkout, "config", f"url.{upstream}.insteadOf", origin)
    run_git(checkout, "checkout", "-q", "-b", _BRANCH)
    (checkout / "settings.toml").write_text("configured = true\n")
    run_git(checkout, "add", "settings.toml")
    run_git(checkout, "commit", "-q", "-m", "fix(ship): select repository", "-m", "A configuration change.")
    return checkout


@pytest.fixture
def shared_branch_ticket(tmp_path: Path) -> tuple[Ticket, dict[str, Path]]:
    checkouts = {name: _checkout(tmp_path, name) for name in ("service", "backend")}
    ticket = Ticket.objects.create(overlay="test")
    for name, checkout in checkouts.items():
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=f"acme/{name}",
            branch=_BRANCH,
            extra={"worktree_path": str(checkout)},
        )
    return ticket, checkouts


def _ship(ticket: Ticket, checkout: Path, host: MagicMock) -> tuple[RunnerResult, MagicMock]:
    ticket.merge_extra(set_keys={"ship_invoking_path": str(checkout), "ship_invoking_branch": _BRANCH})
    with (
        patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}),
        patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=host),
        patch("teatree.core.runners.ship.push_branch") as push,
    ):
        result = ShipExecutor(ticket).run()
    return result, push


def _host() -> MagicMock:
    host = MagicMock()
    host.current_user.return_value = "tester"
    host.create_pr.return_value = {"web_url": _NEW_URL}
    host.get_pr_open_state.return_value = PrOpenState.OPEN
    return host


@pytest.mark.django_db
class TestShipRepositoryAdoption:
    @pytest.mark.parametrize("store", ["pr_url_by_branch", "unverified_pr_by_branch"])
    @pytest.mark.parametrize("previous_state", [PrOpenState.MERGED, PrOpenState.CLOSED])
    def test_a_new_commit_after_a_settled_request_opens_a_new_request(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], store: str, previous_state: PrOpenState
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        checkout = checkouts["backend"]
        previous = _NEW_URL.replace("/8", "/7")
        run_git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
        (checkout / "settings.toml").write_text("configured = false\n")
        run_git(checkout, "commit", "-qam", "fix: adjust configuration after landing")
        ticket.merge_extra(set_keys={store: {_BRANCH: previous}})
        if store == "pr_url_by_branch":
            ticket.merge_extra(append_to_lists={"pr_urls": [previous]})
        host = _host()
        host.get_pr_open_state.side_effect = lambda *, pr_url: (
            previous_state if pr_url == previous else PrOpenState.OPEN
        )

        result, push = _ship(ticket, checkout, host)

        assert result.ok and result.detail == _NEW_URL
        push.assert_called_once()
        host.create_pr.assert_called_once()
        ticket.refresh_from_db()
        assert ticket.extra["pr_url_by_branch"][_BRANCH] == _NEW_URL
        if store == "pr_url_by_branch":
            assert previous in ticket.extra["pr_urls"]

    def test_a_settled_index_does_not_hide_an_open_retry_marker(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]]
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        previous = _NEW_URL.replace("/8", "/7")
        record_pr_url(ticket, previous, _BRANCH)
        record_unverified_pr_url(ticket, _NEW_URL, _BRANCH)
        host = _host()
        host.get_pr_open_state.side_effect = lambda *, pr_url: (
            PrOpenState.MERGED if pr_url == previous else PrOpenState.OPEN
        )

        result, push = _ship(ticket, checkouts["backend"], host)

        assert result.ok and result.detail == _NEW_URL
        push.assert_not_called()
        host.create_pr.assert_not_called()
        ticket.refresh_from_db()
        assert "unverified_pr_by_branch" not in ticket.extra
        assert set(ticket.extra["pr_urls"]) == {previous, _NEW_URL}

    def test_an_unreadable_recorded_request_waits_for_a_readable_retry(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]]
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        record_pr_url(ticket, _NEW_URL, _BRANCH)
        host = _host()
        host.get_pr_open_state.return_value = PrOpenState.UNKNOWN

        result, push = _ship(ticket, checkouts["backend"], host)

        assert not result.ok and result.retryable
        assert _NEW_URL in result.detail
        push.assert_not_called()
        host.create_pr.assert_not_called()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        result, push = _ship(ticket, checkouts["backend"], host)
        assert result.ok and result.detail == _NEW_URL
        push.assert_not_called()

    @pytest.mark.parametrize("state", [PrOpenState.CLOSED, PrOpenState.MERGED])
    def test_create_returning_a_settled_url_cannot_record_an_open_request(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], state: PrOpenState
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        host = _host()
        host.get_pr_open_state.return_value = state

        result, _ = _ship(ticket, checkouts["backend"], host)

        assert not result.ok and state.value in result.detail
        assert not PullRequest.objects.filter(url=_NEW_URL).exists()
        ticket.refresh_from_db()
        assert _NEW_URL not in ticket.extra.get("pr_urls", [])

    @pytest.mark.parametrize("store", ["pr_url_by_branch", "unverified_pr_by_branch"])
    @pytest.mark.parametrize(
        ("recorded_url", "reuse"),
        [
            (_SERVICE_URL, False),
            ("https://gitlab.other/acme/backend/-/merge_requests/7", False),
            ("https://gitlab.example/ACME/Backend/-/merge_requests/7", True),
            ("https://gitlab.example/ACME/Backend/pull/7", True),
        ],
    )
    def test_ship_reuses_only_its_repositorys_recorded_pr(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], store: str, recorded_url: str, *, reuse: bool
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        ticket.merge_extra(set_keys={store: {_BRANCH: recorded_url}})
        if store == "pr_url_by_branch":
            ticket.merge_extra(append_to_lists={"pr_urls": [recorded_url]})
        host = _host()

        result, push = _ship(ticket, checkouts["backend"], host)

        assert result.ok
        assert result.detail == (recorded_url if reuse else _NEW_URL)
        if reuse:
            push.assert_not_called()
            host.create_pr.assert_not_called()
            if store == "pr_url_by_branch":
                host.get_pr_open_state.assert_called_once_with(pr_url=recorded_url)
            else:
                assert PullRequest.objects.get(url=recorded_url).ticket_id == ticket.pk
        else:
            push.assert_called_once_with(
                repo=str(checkouts["backend"]),
                remote="origin",
                branch=_checked(checkouts["backend"]),
                ship_opens_pr=True,
            )
            host.create_pr.assert_called_once()
            (spec,) = host.create_pr.call_args.args
            assert (spec.repo, spec.branch) == (str(checkouts["backend"]), _BRANCH)
            assert PullRequest.objects.get(url=_NEW_URL).ticket_id == ticket.pk
            ticket.refresh_from_db()
            if store == "pr_url_by_branch":
                assert recorded_url in ticket.extra["pr_urls"]

    @pytest.mark.parametrize("store", ["pr_url_by_branch", "unverified_pr_by_branch"])
    @pytest.mark.parametrize(
        "recorded_url",
        [
            pytest.param("https://gitlab.example/acme/backend", id="not-a-pr"),
            pytest.param("https://[broken/acme/backend/-/merge_requests/7", id="malformed"),
        ],
    )
    def test_ship_ignores_a_cache_entry_that_cannot_identify_the_checkout_pr(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], store: str, recorded_url: str
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        ticket.merge_extra(set_keys={store: {_BRANCH: recorded_url}})
        host = _host()

        result, push = _ship(ticket, checkouts["backend"], host)

        assert result.ok
        assert result.detail == _NEW_URL
        push.assert_called_once_with(
            repo=str(checkouts["backend"]), remote="origin", branch=_checked(checkouts["backend"]), ship_opens_pr=True
        )
        host.create_pr.assert_called_once()
        host.get_pr_open_state.assert_called_once_with(pr_url=_NEW_URL)
        assert not PullRequest.objects.filter(url=recorded_url).exists()
        assert PullRequest.objects.get(url=_NEW_URL).ticket_id == ticket.pk

    @pytest.mark.parametrize("store", ["pr_url_by_branch", "unverified_pr_by_branch"])
    @pytest.mark.parametrize(
        "origin",
        [
            pytest.param(None, id="missing"),
            pytest.param("", id="blank"),
            pytest.param("file:///local/backend", id="local"),
        ],
    )
    def test_ship_ignores_recorded_pr_when_checkout_repository_is_unknown(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], store: str, origin: str | None
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        checkout = checkouts["backend"]
        ticket.merge_extra(set_keys={store: {_BRANCH: _SERVICE_URL}})
        if origin is None:
            run_git(checkout, "config", "--unset", "remote.origin.url")
        else:
            run_git(checkout, "config", "remote.origin.url", origin)
        host = _host()
        normal_ship = RunnerResult(ok=False, detail="normal shipping route reached")

        with patch.object(ShipExecutor, "_push_and_open", return_value=normal_ship) as push_and_open:
            result, _ = _ship(ticket, checkout, host)

        assert result is normal_ship
        push_and_open.assert_called_once()
        host.get_pr_open_state.assert_not_called()
        assert not PullRequest.objects.filter(url=_SERVICE_URL).exists()
        ticket.refresh_from_db()
        assert ticket.extra[store][_BRANCH] == _SERVICE_URL

    @pytest.mark.parametrize("verified", [True, False])
    @pytest.mark.parametrize("selected_repo", ["service", "backend"])
    def test_shared_branch_recording_retains_each_repositories_retry(
        self, shared_branch_ticket: tuple[Ticket, dict[str, Path]], selected_repo: str, *, verified: bool
    ) -> None:
        ticket, checkouts = shared_branch_ticket
        record = record_pr_url if verified else record_unverified_pr_url
        store = "pr_url_by_branch" if verified else "unverified_pr_by_branch"
        ticket.merge_extra(set_keys={store: {_BRANCH: _SERVICE_URL}})
        if verified:
            ticket.merge_extra(append_to_lists={"pr_urls": [_SERVICE_URL]})
        record(ticket, _NEW_URL, _BRANCH)
        expected = _SERVICE_URL if selected_repo == "service" else _NEW_URL
        host = _host()

        result, push = _ship(ticket, checkouts[selected_repo], host)

        assert result.ok
        assert result.detail == expected
        push.assert_not_called()
        host.create_pr.assert_not_called()
        if verified:
            host.get_pr_open_state.assert_called_once_with(pr_url=expected)
            ticket.refresh_from_db()
            assert {_SERVICE_URL, _NEW_URL} <= set(ticket.extra["pr_urls"])
