"""The one code host of a forge: a write's login, and the host serving a slug by its scope or a link by its host."""

from collections.abc import Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from teatree.core import forge_host_factory
from teatree.core.backend_protocols import DraftState
from teatree.core.forge_host_factory import code_host_for_writing, code_host_serving, host_serving, ref_forge
from teatree.core.gates.review_request_draft_gate import draft_state
from teatree.loop.scanners.review_ask_gate import bound_head
from tests._github_factory_kit import two_forges

URL = "https://github.com/example-owner/example-repo/pull/3"


@pytest.mark.parametrize(
    ("bot_token", "picked", "built_with"),
    [("bot-token", "", "per-url"), ("", "person-token", "person-token"), ("", "", None)],
    ids=["bot-writes", "the-ladder-s-pick-writes", "nobody-can-write"],
)
def test_a_github_write_takes_the_bot_else_the_ladder_s_pick(
    bot_token: str, picked: str, built_with: str | None
) -> None:
    overlay = SimpleNamespace(config=SimpleNamespace(get_github_token=lambda: bot_token))
    asked: list[tuple[str, str, str]] = []

    def remote_token(remote: str, forge: str, action: str) -> str:
        asked.append((remote, forge, action))
        return picked

    provider = MagicMock()
    provider.get_code_host_for_url.return_value = "per-url"
    provider.build_github_host.side_effect = lambda *, token, board=None: token
    with (
        patch("teatree.core.forge_host_factory.get_overlay_for_url", return_value=overlay),
        patch(
            "teatree.core.forge_host_factory.get_all_overlays",
            return_value={"x": SimpleNamespace(remote_token=remote_token)},
        ),
        patch("teatree.core.forge_host_factory.get_backend_provider", return_value=provider),
    ):
        host = code_host_for_writing(URL)

    assert host == built_with
    assert asked == ([] if bot_token else [(URL, "github", "mr_write")])


@dataclass(frozen=True)
class _Host:
    forge: str


GITLAB, GITHUB = _Host("gitlab"), _Host("github")


@pytest.fixture(autouse=True)
def _declared_scope() -> Iterator[None]:
    owned = {"github.com": ["acme-gh", "both"], "gitlab.com": ["example-group", "both"]}
    overlays = {"acme": SimpleNamespace(config=SimpleNamespace(owned_repos=owned))}
    with patch("teatree.core.merge.host_kind.get_all_overlays", return_value=overlays):
        yield


@pytest.mark.parametrize(
    ("ref", "forge"),
    [
        ("acme-gh/factory", "github"),
        ("example-group/app", "gitlab"),
        ("unknown/app", ""),
        ("both/app", ""),
        ("https://github.com/unknown/app/pull/3", "github"),
        ("https://gitlab.com/unknown/app/-/merge_requests/3", "gitlab"),
        ("https://example.test/acme-gh/factory/issues/3", ""),
    ],
)
def test_a_slug_takes_its_declared_forge_and_a_link_its_own_host(ref: str, forge: str) -> None:
    assert ref_forge(ref) == forge


class TestTheOverlaysHostServingARepository:
    def test_a_repository_declared_on_github_is_served_by_the_overlays_github_host(self) -> None:
        with two_forges(GITLAB, GITHUB):
            assert code_host_serving("acme-gh/factory") is GITHUB
            assert code_host_serving("https://github.com/acme-gh/factory/pull/7", "t3-teatree") is GITHUB

    @pytest.mark.parametrize("ref", ["example-group/app", "unknown/app", "both/app", "https://example.test/x/y"])
    def test_any_other_keeps_the_default_host(self, ref: str) -> None:
        with two_forges(GITLAB, GITHUB):
            assert code_host_serving(ref) is GITLAB

    def test_a_repository_on_no_known_forge_builds_no_other_host(self) -> None:
        with two_forges(GITLAB, GITHUB), patch.object(forge_host_factory, "get_overlay") as overlay:
            assert code_host_serving("unknown/app") is GITLAB
        overlay.assert_not_called()

    def test_the_cached_default_serves_its_own_forge_even_where_it_names_no_forge(self) -> None:
        default = object()
        with (
            two_forges(GITLAB, GITHUB),
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=default),
        ):
            assert code_host_serving("https://gitlab.com/example-group/app/-/merge_requests/3") is default
            assert code_host_serving("acme-gh/factory") is GITHUB

    def test_no_host_on_the_declared_forge_is_no_host_never_the_other_forges(self) -> None:
        with two_forges(GITLAB, None):
            assert code_host_serving("acme-gh/factory") is None

    def test_an_overlay_holding_only_a_github_token_serves_everything_from_github(self) -> None:
        with two_forges(None, GITHUB):
            assert code_host_serving("unknown/app") is GITHUB
            assert code_host_serving("acme-gh/factory") is GITHUB

    def test_an_overlay_with_no_host_serves_nothing(self) -> None:
        with two_forges(None, None):
            assert code_host_serving("acme-gh/factory") is None

    def test_the_hosts_of_a_tick_are_picked_the_same_way(self) -> None:
        assert host_serving("acme-gh/factory", (GITLAB, GITHUB)) is GITHUB
        assert host_serving("example-group/app", (GITLAB, GITHUB)) is GITLAB
        assert host_serving("acme-gh/factory", (GITLAB,)) is None
        assert host_serving("acme-gh/factory", ()) is None


@dataclass(frozen=True)
class _ReadingHost:
    forge: str
    head: str
    draft: DraftState

    def fetch_live_head_sha(self, **_: object) -> str:
        return self.head

    def fetch_pr_draft_state(self, **_: object) -> DraftState:
        return self.draft


def test_a_review_request_of_a_github_pull_request_reads_its_head_and_draft_state_on_github() -> None:
    gitlab = _ReadingHost("gitlab", "1" * 40, DraftState.DRAFT)
    github = _ReadingHost("github", "2" * 40, DraftState.NOT_DRAFT)
    url = "https://github.com/acme-gh/factory/pull/7"

    with two_forges(gitlab, github):
        assert (bound_head(url, overlay_name=""), draft_state(url)) == (github.head, DraftState.NOT_DRAFT)
