"""An instance whose code host is GitHub asks for no GitLab token it never stored a route for."""

import pytest

from teatree.seam_default.credentials import factory_config


@pytest.mark.django_db
class TestTheShippedRouteOfTheGitlabToken:
    @pytest.mark.parametrize(("code_host", "routed"), [("github", False), ("gitlab", True), ("", True)])
    def test_it_is_used_only_where_gitlab_is_read(
        self, monkeypatch: pytest.MonkeyPatch, code_host: str, *, routed: bool
    ) -> None:
        config = factory_config()
        monkeypatch.setattr(config, "code_host", code_host)

        assert bool(config.secret_pass_key("gitlab_token")) is routed
        assert config.secret_pass_key("github_token")
