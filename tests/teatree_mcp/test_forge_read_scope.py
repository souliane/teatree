"""A forge read tool reads only a declared repository its caller may read, at an address built from checked parts."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.github.client import GitHubCodeHost
from teatree.backends.types import Service
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp.access import LOCAL_ADMIN, Caller, CallerKind, acting_as
from teatree.mcp.forge_read_scope import UncheckedArgumentError, checked_read
from teatree.mcp.run_scope import RunOwn
from teatree.mcp.server import build_server
from teatree.mcp.service_resolver import FORGE_CLIENTS, ServiceClient
from teatree.types import AskerLevel
from tests._declared_repos import declare, entry
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests.teatree_mcp._call_tool_result import structured

SHOP = "acme/shop"
RUN = Caller("task:1", AskerLevel.COLLEAGUE, CallerKind.RUN, "run grant", RunOwn(1, 1, frozenset({"1"})))
COLLEAGUE = Caller("clerk", AskerLevel.COLLEAGUE, CallerKind.PERSON, "test")


class _Overlay(StubOverlay):
    def __init__(self) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset({Service.GITHUB}))
        bind_hooks(self, ConnectorHooks())


class _Forge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.listed: list[dict[str, Any]] = []

    def get_repo(self, *, repo: str) -> dict[str, Any]:
        self.calls.append(("get_repo", {"repo": repo}))
        return {"full_name": repo}

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, Any]]:
        self.calls.append(("list_pr_comments", {"repo": repo, "pr_iid": pr_iid}))
        return []

    def get_pr_author(self, *, pr_url: str) -> str:
        self.calls.append(("get_pr_author", {"pr_url": pr_url}))
        return "pr-author"

    def get_issue(self, issue_url: str) -> dict[str, Any]:
        self.calls.append(("get_issue", {"issue_url": issue_url}))
        return {"title": "Basket total"}

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list_my_prs", {"author": author}))
        return self.listed


@pytest.fixture
def shop_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(
        monkeypatch,
        [
            entry("shop", SHOP, forge="github", product_workflow=True),
            entry("ledger", "acme/ledger", forge="github"),
            entry("archive", "acme/archive", forge="github", actions=["review"]),
        ],
    )


def _call(tool: str, args: dict[str, Any], forge: _Forge, caller: Caller = RUN) -> Any:
    with (
        acting_as(caller),
        patch("teatree.mcp.server.get_all_overlays", return_value={"a": _Overlay()}),
        patch("teatree.mcp.services_forge._forge_client", return_value=forge),
    ):
        return structured(async_to_sync(build_server().call_tool)(tool, args))


@pytest.mark.django_db
@pytest.mark.usefixtures("shop_declared")
class TestForgeReadTools:
    @pytest.mark.parametrize(
        "repo",
        [
            f"{SHOP}/contents/settings.py",
            "a/b/../../../user",
            "a/b/../../acme/archive",
            f"{SHOP}?per_page=1",
            f"{SHOP}#x",
            "acme/elsewhere",
            "acme/archive",
            "",
        ],
    )
    def test_a_repository_argument_that_is_not_a_declared_readable_project_reads_nothing(self, repo: str) -> None:
        forge = _Forge()

        with pytest.raises(ToolError, match="forge read refused"):
            _call("github_repo_get", {"repo": repo}, forge)

        assert forge.calls == []

    def test_a_declared_repository_is_read_under_its_canonical_path(self) -> None:
        forge = _Forge()

        _call("github_pr_comments", {"repo": "Acme/Shop", "pr_iid": 4}, forge)

        assert forge.calls == [("list_pr_comments", {"repo": SHOP, "pr_iid": 4})]

    def test_a_colleague_reads_only_the_repositories_on_the_product_workflow(self) -> None:
        forge = _Forge()

        with pytest.raises(ToolError, match="read by admins only"):
            _call("github_repo_get", {"repo": "acme/ledger"}, forge, COLLEAGUE)
        _call("github_repo_get", {"repo": SHOP}, forge, COLLEAGUE)
        _call("github_repo_get", {"repo": "acme/ledger"}, forge, LOCAL_ADMIN)

        assert forge.calls == [("get_repo", {"repo": SHOP}), ("get_repo", {"repo": "acme/ledger"})]

    @pytest.mark.parametrize(
        ("tool", "url"),
        [
            ("github_pr_author", "https://shop.example/acme/shop/pull/4"),
            ("github_pr_author", "http://github.com/acme/shop/pull/4"),
            ("github_pr_author", "https://github.com/acme/shop/pull/4?x=1"),
            ("github_pr_author", "https://github.com/acme/elsewhere/pull/4"),
            ("github_issue", "https://github.com/acme/shop/issues/4/../../../../user"),
            ("github_issue", "https://github.com/acme/elsewhere/issues/4"),
        ],
    )
    def test_an_item_address_off_the_forge_or_its_declared_repositories_reads_nothing(
        self, tool: str, url: str
    ) -> None:
        forge = _Forge()
        argument = "pr_url" if tool == "github_pr_author" else "issue_url"

        with pytest.raises(ToolError, match="forge read refused"):
            _call(tool, {argument: url}, forge)

        assert forge.calls == []

    def test_an_item_address_reaches_the_client_rebuilt_from_its_checked_parts(self) -> None:
        forge = _Forge()

        _call("github_pr_author", {"pr_url": "https://github.com/Acme/Shop/pull/4/"}, forge)
        _call("github_issue", {"issue_url": "https://github.com/acme/shop/issues/9"}, forge)

        assert forge.calls == [
            ("get_pr_author", {"pr_url": "https://github.com/acme/shop/pull/4"}),
            ("get_issue", {"issue_url": "https://github.com/acme/shop/issues/9"}),
        ]

    def test_a_listing_across_repositories_keeps_only_the_readable_ones(self) -> None:
        forge = _Forge()
        kept = {"number": 1, "html_url": "https://github.com/acme/shop/pull/1"}
        forge.listed = [
            kept,
            {"number": 2, "html_url": "https://github.com/acme/elsewhere/pull/2"},
            {"number": 3, "html_url": "https://github.com/acme/archive/pull/3"},
            {"number": 4},
        ]

        assert _call("github_my_prs", {"author": "factory-bot"}, forge) == [kept]
        with pytest.raises(ToolError, match="not an account name"):
            _call("github_my_prs", {"author": "x repo:acme/elsewhere"}, forge)


@pytest.mark.django_db
class TestAGitLabOfTheInstancesOwn:
    OWN = "https://code.acme.example"

    @pytest.fixture
    def forge(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Forge]:
        declare(monkeypatch, [entry("shop", SHOP, forge="gitlab"), entry("till", "acme/till", forge="gitlab")])
        forge, overlay = _Forge(), _Overlay()
        overlay.config = OverlayConfig(
            required_third_party_services=frozenset({Service.GITLAB}), gitlab_url=f"{self.OWN}/api/v4"
        )
        with (
            acting_as(RUN),
            patch("teatree.mcp.server.get_all_overlays", return_value={"a": overlay}),
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value={"a": overlay}),
            patch.dict(FORGE_CLIENTS, {Service.GITLAB: ServiceClient(Service.GITLAB, lambda _name: forge, "gitlab")}),
        ):
            yield forge

    def test_an_item_on_it_is_read_at_its_own_address(self, forge: _Forge) -> None:
        async_to_sync(build_server().call_tool)("gitlab_issue", {"issue_url": f"{self.OWN}/Acme/Shop/-/issues/9"})
        async_to_sync(build_server().call_tool)(
            "gitlab_pr_author", {"pr_url": f"{self.OWN}/acme/shop/-/merge_requests/4"}
        )

        assert forge.calls == [
            ("get_issue", {"issue_url": f"{self.OWN}/acme/shop/-/issues/9"}),
            ("get_pr_author", {"pr_url": f"{self.OWN}/acme/shop/-/merge_requests/4"}),
        ]

    def test_the_same_path_on_the_public_gitlab_is_another_project_and_reads_nothing(self, forge: _Forge) -> None:
        with pytest.raises(ToolError, match="forge read refused"):
            async_to_sync(build_server().call_tool)(
                "gitlab_issue", {"issue_url": "https://gitlab.com/acme/shop/-/issues/9"}
            )

        assert forge.calls == []

    def test_a_listing_keeps_the_items_on_it_alone(self, forge: _Forge) -> None:
        kept = {"iid": 1, "web_url": f"{self.OWN}/acme/till/-/merge_requests/1"}
        forge.listed = [kept, {"iid": 2, "web_url": "https://gitlab.com/acme/till/-/merge_requests/2"}]

        assert structured(async_to_sync(build_server().call_tool)("gitlab_my_prs", {"author": "factory-bot"})) == [kept]


@pytest.mark.django_db
class TestGitHubTransport:
    def test_a_get_whose_path_resolves_elsewhere_is_never_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        declare(monkeypatch, [entry("shop", SHOP, forge="github")])
        fake = FakeGitHub()

        with fake.serving():
            answer = GitHubCodeHost(token=TOKEN).get_repo(repo=f"{SHOP}/../../../user")

        assert "error" in answer
        assert fake.requests == []


def test_a_forge_read_taking_an_argument_no_check_covers_is_never_registered() -> None:
    def read(repo: str, path: str) -> str:
        return f"{repo}/{path}"

    with pytest.raises(UncheckedArgumentError, match="path"):
        checked_read("github", read)


def test_every_forge_read_the_server_registers_passes_the_checks() -> None:
    with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _Overlay()}):
        server = build_server()
    forge_reads = [
        tool
        for tool in server._tool_manager.list_tools()
        if tool.name.startswith(("github_", "gitlab_")) and tool.annotations and tool.annotations.read_only_hint
    ]

    assert forge_reads
    assert [tool.name for tool in forge_reads if not _checked(tool.fn)] == []


def _checked(fn: Any) -> bool:
    while fn is not None:
        if getattr(fn, "forge_read_checked", False):
            return True
        fn = getattr(fn, "__wrapped__", None)
    return False
