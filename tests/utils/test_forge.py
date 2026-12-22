from teatree.utils.forge import forge_from_remote, normalize_forge, note_url


class TestNormalizeForge:
    def test_known_forges_normalize_case_and_whitespace(self) -> None:
        assert normalize_forge("  GitLab ") == "gitlab"
        assert normalize_forge("GITHUB") == "github"

    def test_unknown_token_is_empty(self) -> None:
        assert normalize_forge("bitbucket") == ""

    def test_empty_is_empty(self) -> None:
        assert normalize_forge("") == ""


class TestForgeFromRemote:
    def test_github_ssh(self) -> None:
        assert forge_from_remote("git@github.com:acme/widgets.git") == "github"

    def test_github_https_issue_url(self) -> None:
        assert forge_from_remote("https://github.com/acme/widgets/issues/1") == "github"

    def test_gitlab_dotcom(self) -> None:
        assert forge_from_remote("git@gitlab.com:acme/widgets.git") == "gitlab"

    def test_self_hosted_gitlab(self) -> None:
        assert forge_from_remote("git@gitlab.example.com:acme/widgets.git") == "gitlab"

    def test_unrecognised_host_is_empty(self) -> None:
        assert forge_from_remote("git@git.example.org:acme/widgets.git") == ""

    def test_empty_is_empty(self) -> None:
        assert forge_from_remote("") == ""


class TestNoteUrl:
    def test_each_forge_serves_a_comment_at_its_own_anchor(self) -> None:
        pull, merge = "https://github.com/acme/shop/pull/7", "https://git.example.com/acme/shop/-/merge_requests/7"
        assert note_url(pull, 42) == f"{pull}#issuecomment-42"
        assert note_url(merge, 42) == f"{merge}#note_42"
