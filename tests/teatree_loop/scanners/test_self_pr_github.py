from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_protocols import CodeHostBackend
from teatree.loop.scanners.self_pr_github import GitHubSelfPrApi
from teatree.types import ScannerError

SLUG = "example-owner/example-repo"
HEAD = "c" * 40


def _pull(number: int, author: str, *, draft: bool = False) -> dict[str, object]:
    return {
        "number": number,
        "draft": draft,
        "html_url": f"https://github.com/{SLUG}/pull/{number}",
        "title": "Change",
        "user": {"login": author, "type": "User"},
    }


def _host(*pulls: dict[str, object]) -> MagicMock:
    host = MagicMock(spec=CodeHostBackend)
    host.current_user.return_value = "Operator"
    host.list_prs.return_value = list(pulls)
    host.fetch_live_head_sha.return_value = HEAD
    host.get_pr_diff.return_value = [{"filename": "src/new.py", "previous_filename": "src/old.py"}]
    return host


def test_github_adapter_reads_only_own_pull_requests_with_their_live_head_and_renamed_paths() -> None:
    host = _host(_pull(7, "operator"), _pull(8, "colleague"), _pull(9, "OPERATOR", draft=True))
    checks = MagicMock()
    checks.return_value.required_checks_status.return_value = "pending"

    with (
        patch.object(GitHubSelfPrApi, "_backend", return_value=host),
        patch("teatree.loop.scanners.self_pr_github.CodeHostQuery", checks),
    ):
        listed = GitHubSelfPrApi(bot_token="test-token").list_open_self_prs(slug=SLUG)

    assert [(pr.number, pr.head_sha, pr.is_draft, pr.checks_unsettled) for pr in listed] == [
        (7, HEAD, False, True),
        (9, HEAD, True, False),
    ]
    assert listed[0].changed_files == ("src/new.py", "src/old.py")
    host.list_prs.assert_called_once_with(repo=SLUG, state="open", author="Operator")


@pytest.mark.parametrize(
    ("pull", "match"),
    [
        ({**_pull(7, "operator"), "number": None}, "incomplete"),
        ({**_pull(7, "operator"), "user": None}, "without an author"),
    ],
)
def test_github_adapter_refuses_an_unreadable_entry(pull: dict[str, object], match: str) -> None:
    with (
        patch.object(GitHubSelfPrApi, "_backend", return_value=_host(pull)),
        pytest.raises(ScannerError, match=match),
    ):
        GitHubSelfPrApi().list_open_self_prs(slug=SLUG)


def test_github_adapter_with_no_read_token_refuses_the_pass() -> None:
    with (
        patch("teatree.backends.github.replay_reads.read_token", return_value=""),
        pytest.raises(ScannerError, match="no GitHub read token"),
    ):
        GitHubSelfPrApi().list_open_self_prs(slug=SLUG)
