from collections.abc import Iterator
from unittest.mock import patch

import pytest

from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base, trusted_forge_link
from teatree.seam_default.credentials import FACTORY_OVERLAY

_MR_PATH = "example-group/example-product/-/merge_requests/12"


@pytest.mark.parametrize("url", [f"https://gitlab.com/{_MR_PATH}", f"https://GitLab.COM:443/{_MR_PATH}"])
def test_the_configured_forge_gets_the_configured_base(url: str) -> None:
    assert trusted_forge_base(url) == "https://gitlab.com/api/v4"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (
            f"https://gitlab.com.other-host.example/{_MR_PATH}",
            "host 'gitlab.com.other-host.example' is not 'gitlab.com'",
        ),
        (f"https://other-gitlab.com/{_MR_PATH}", "host 'other-gitlab.com' is not 'gitlab.com'"),
        (f"https://gitlab.com./{_MR_PATH}", "host 'gitlab.com.' is not 'gitlab.com'"),
        (f"https:///{_MR_PATH}", "host None is not 'gitlab.com'"),
        (f"https://user@gitlab.com/{_MR_PATH}", "it carries user info"),
        (f"https://gitlab.com@other-host.example/{_MR_PATH}", "it carries user info"),
        (f"https://@gitlab.com/{_MR_PATH}", "it carries user info"),
        (f"https://gitlab.com\\@other-host.example/{_MR_PATH}", "it carries user info"),
        (f"http://gitlab.com/{_MR_PATH}", "scheme 'http' is not https"),
        (f"//gitlab.com/{_MR_PATH}", "scheme '' is not https"),
        (f"https://gitlab.com:8443/{_MR_PATH}", "port 8443 is not the default"),
        (f"https://gitlab.com:not-a-port/{_MR_PATH}", "it is not a parsable URL"),
        (f"https://[gitlab.com/{_MR_PATH}", "it is not a parsable URL"),
    ],
)
def test_any_other_url_is_refused_with_its_reason(url: str, reason: str) -> None:
    with pytest.raises(UntrustedForgeHostError) as refused:
        trusted_forge_base(url)

    assert refused.value.reason == reason


def test_the_base_follows_the_live_forge_setting() -> None:
    config = get_overlay(FACTORY_OVERLAY).config

    with patch.object(config, "gitlab_url", "https://git.example.org/api/v4/"):
        assert trusted_forge_base("https://git.example.org/team/app/-/merge_requests/3") == (
            "https://git.example.org/api/v4"
        )
        with pytest.raises(UntrustedForgeHostError):
            trusted_forge_base(f"https://gitlab.com/{_MR_PATH}")


def test_a_host_the_owned_repositories_declare_is_not_a_token_destination() -> None:
    config = get_overlay(FACTORY_OVERLAY).config
    declared = {"gitlab.com": ["example-group"], "git.example.org": ["team"], "github.com": ["team"]}

    with patch.object(config, "owned_repos", declared):
        for url in (
            "https://git.example.org/team/app/-/merge_requests/3",
            "https://github.com/team/app/-/merge_requests/3",
        ):
            with pytest.raises(UntrustedForgeHostError, match=r"is not 'gitlab\.com'"):
                trusted_forge_base(url)


class TestALinkIntakeScans:
    @pytest.fixture(autouse=True)
    def _declared(self) -> Iterator[None]:
        config = get_overlay(FACTORY_OVERLAY).config
        with patch.object(config, "owned_repos", {"gitlab.com": ["example-group"], "github.com": ["team"]}):
            yield

    def test_a_link_on_the_configured_gitlab_is_gitlab(self) -> None:
        assert trusted_forge_link(f"https://gitlab.com/{_MR_PATH}") == "gitlab"

    def test_a_github_link_into_a_repository_declared_there_is_github(self) -> None:
        assert trusted_forge_link("https://github.com/team/app/issues/3") == "github"

    @pytest.mark.parametrize(
        ("url", "reason"),
        [
            ("https://github.com/someone-else/app/issues/3", "its repository is not declared on github.com"),
            ("http://github.com/team/app/issues/3", "scheme 'http' is not https"),
            ("https://x@github.com/team/app/issues/3", "it carries user info"),
            ("https://github.com:8443/team/app/issues/3", "port 8443 is not the default"),
            ("https://gitlab.example.org/team/app/-/issues/3", "host 'gitlab.example.org' is not 'gitlab.com'"),
        ],
    )
    def test_any_other_link_is_refused_with_its_reason(self, url: str, reason: str) -> None:
        with pytest.raises(UntrustedForgeHostError) as refused:
            trusted_forge_link(url)

        assert refused.value.reason == reason

    def test_a_github_link_is_still_no_destination_for_the_gitlab_token(self) -> None:
        with pytest.raises(UntrustedForgeHostError, match=r"is not 'gitlab\.com'"):
            trusted_forge_base("https://github.com/team/app/issues/3")
