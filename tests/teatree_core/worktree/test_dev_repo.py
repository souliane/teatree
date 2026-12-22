"""The project an issue URL names."""

from teatree.core.worktree.dev_repo import issue_url_slug


class TestIssueUrlSlug:
    def test_parses_github_issue_url(self) -> None:
        assert issue_url_slug("https://github.com/souliane/teatree/issues/727") == "souliane/teatree"

    def test_parses_github_pull_url(self) -> None:
        assert issue_url_slug("https://github.com/souliane/teatree/pull/42") == "souliane/teatree"

    def test_parses_gitlab_issue_url(self) -> None:
        assert issue_url_slug("https://gitlab.com/grp/sub/proj/-/issues/9") == "grp/sub/proj"

    def test_parses_gitlab_work_item_url(self) -> None:
        assert issue_url_slug("https://gitlab.com/grp/proj/-/work_items/9") == "grp/proj"

    def test_strips_trailing_slash(self) -> None:
        assert issue_url_slug("https://github.com/owner/repo/issues/1/") == "owner/repo"

    def test_returns_empty_for_unrecognised_url(self) -> None:
        assert issue_url_slug("https://example.com/issues/42") == ""

    def test_returns_empty_for_blank(self) -> None:
        assert issue_url_slug("") == ""
