from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend
from teatree.loop.scanners.self_pr_gitlab import ForgeSelfPrApi, GitLabSelfPrApi
from teatree.types import ScannerError

SLUG = "acme/team/project"
HEAD = "a" * 40


def _mr(iid: int, author: str, *, draft: bool = False) -> dict[str, object]:
    return {
        "iid": iid,
        "sha": HEAD,
        "draft": draft,
        "web_url": f"https://gitlab.com/{SLUG}/-/merge_requests/{iid}",
        "title": "Change",
        "author": {"username": author},
    }


def test_gitlab_adapter_reads_only_own_mrs_with_paths_and_head_checks() -> None:
    host = MagicMock(spec=CodeHostBackend)
    host.get_repo.return_value = {"id": 77}
    host.current_user.return_value = "Operator"
    host.list_prs.return_value = [_mr(7, "operator"), _mr(8, "colleague"), _mr(9, "OPERATOR", draft=True)]
    host.get_pr_diff.return_value = [{"new_path": "src/auth/session.py"}]
    host.fetch_required_checks_rollup.return_value = [{"sha": HEAD, "status": "running"}]
    host.fetch_live_head_sha.return_value = HEAD

    with patch.object(GitLabSelfPrApi, "_backend", return_value=host):
        listed = GitLabSelfPrApi(token="test-token").list_open_self_prs(slug=SLUG)

    assert [pr.number for pr in listed] == [7, 9]
    assert listed[0].author == "operator"
    assert listed[0].changed_files == ("src/auth/session.py",)
    assert listed[0].checks_unsettled is True
    assert listed[1].is_draft is True
    assert listed[1].checks_unsettled is False
    host.list_prs.assert_called_once_with(repo=SLUG, state="open", author="Operator")
    assert host.get_pr_diff.call_count == 2
    host.fetch_required_checks_rollup.assert_called_once()


@pytest.mark.parametrize(("forge", "reader"), [("", "gitlab"), ("gitlab", "gitlab"), ("github", "github")])
def test_forge_adapter_reads_through_the_adapter_of_the_slug_s_forge(forge: str, reader: str) -> None:
    adapters = {"gitlab": MagicMock(), "github": MagicMock()}
    for adapter in adapters.values():
        adapter.list_open_self_prs.return_value = []
    with patch("teatree.loop.scanners.self_pr_gitlab.forge_for_repo_slug", return_value=forge):
        assert ForgeSelfPrApi(**adapters).list_open_self_prs(slug=SLUG) == []
    adapters[reader].list_open_self_prs.assert_called_once_with(slug=SLUG)
    assert [name for name, adapter in adapters.items() if adapter.list_open_self_prs.called] == [reader]


def test_forge_adapter_refuses_a_github_slug_with_no_github_adapter_instead_of_listing_nothing() -> None:
    gitlab = MagicMock()
    with (
        patch("teatree.loop.scanners.self_pr_gitlab.forge_for_repo_slug", return_value="github"),
        pytest.raises(BackendResolutionError, match="not a supported forge"),
    ):
        ForgeSelfPrApi(gitlab=gitlab).list_open_self_prs(slug="example-owner/example-repo")
    gitlab.list_open_self_prs.assert_not_called()


def test_gitlab_adapter_refuses_an_entry_without_an_iid() -> None:
    host = MagicMock(spec=CodeHostBackend)
    host.get_repo.return_value = {"id": 77}
    host.current_user.return_value = "operator"
    host.list_prs.return_value = [{**_mr(7, "operator"), "iid": None}]

    with patch.object(GitLabSelfPrApi, "_backend", return_value=host), pytest.raises(ScannerError, match="incomplete"):
        GitLabSelfPrApi().list_open_self_prs(slug=SLUG)


def test_gitlab_adapter_keeps_other_mrs_when_one_has_empty_diff() -> None:
    host = MagicMock(spec=CodeHostBackend)
    host.get_repo.return_value = {"id": 77}
    host.current_user.return_value = "operator"
    host.list_prs.return_value = [_mr(7, "operator"), _mr(9, "operator", draft=True)]
    host.get_pr_diff.side_effect = [[], [{"new_path": "src/changed.py"}]]

    with patch.object(GitLabSelfPrApi, "_backend", return_value=host):
        listed = GitLabSelfPrApi().list_open_self_prs(slug=SLUG)

    assert [pr.number for pr in listed] == [9]
