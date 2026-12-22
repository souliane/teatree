"""The forge login git and glab read: written privately, verified by re-reading, never a stale token."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.models import ConfigSetting
from teatree.forge_identity.forge_auth import ForgeAuthError, ForgeLogin
from teatree.seam_default import credentials
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.secrets import SecretStoreError
from tests._factory_store_fakes import CANARY, fake_venue
from tests._git_login_kit import (
    credential_fill,
    isolated_git,
    scoped_helpers,
    write_gitlab_reset_config,
    write_gitlab_store_listed_before_reset_config,
)
from tests._memory_secret_store import store_holding


@pytest.mark.real_secret_store
class TestAWriteThatDidNotLand(TestCase):
    def test_a_stale_login_left_in_place_fails_naming_the_file_and_not_the_token(self) -> None:
        with fake_venue() as venue:
            venue.hold("gitlab/pat", CANARY)
            login = ForgeLogin(venue.home)
            login.git_credentials.write_text("https://oauth2:stale@gitlab.com\n", encoding="utf-8")
            with patch.object(Path, "replace", lambda staged, _target: staged), pytest.raises(ForgeAuthError) as raised:
                login.materialise()

        assert str(login.git_credentials) in str(raised.value)
        assert CANARY not in str(raised.value)


class TestNoLoginToForget(TestCase):
    def test_with_no_pat_and_no_earlier_login_nothing_is_written(self) -> None:
        with fake_venue() as venue:
            login = ForgeLogin(venue.home)

            assert login.materialise() is False
            assert not login.git_credentials.exists()
            assert not login.glab_config.exists()


@pytest.mark.real_secret_store
class TestTheStoredLoginBeneathAGitlabHelperReset(TestCase):
    """A gitlab.com-scoped helper list that resets the global one hid the stored login from every headless push."""

    def test_git_can_use_the_stored_login_once_it_is_materialised(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            venue.hold("gitlab/pat", CANARY)
            write_gitlab_reset_config(venue.home)
            login = ForgeLogin(venue.home)
            login.git_credentials.write_text(f"https://oauth2:{CANARY}@gitlab.com\n", encoding="utf-8")
            hidden = credential_fill(venue.home)

            assert login.materialise() is True
            usable = credential_fill(venue.home)

        assert hidden.returncode != 0
        assert usable.returncode == 0
        assert f"password={CANARY}" in usable.stdout

    def test_a_second_materialise_adds_nothing_and_the_env_helper_keeps_its_place(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            venue.hold("gitlab/pat", CANARY)
            write_gitlab_reset_config(venue.home)
            login = ForgeLogin(venue.home)

            login.materialise()
            login.materialise()
            helpers = scoped_helpers(venue.home)

        assert helpers[0] == ""
        assert "GITLAB_TOKEN" in helpers[1]
        assert helpers[2:] == ["store"]

    def test_a_store_helper_listed_ahead_of_the_reset_is_added_again_after_it(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            venue.hold("gitlab/pat", CANARY)
            write_gitlab_store_listed_before_reset_config(venue.home)
            login = ForgeLogin(venue.home)
            login.git_credentials.write_text(f"https://oauth2:{CANARY}@gitlab.com\n", encoding="utf-8")

            login.materialise()
            helpers = scoped_helpers(venue.home)
            usable = credential_fill(venue.home)

        assert helpers[:2] == ["store", ""]
        assert "GITLAB_TOKEN" in helpers[2]
        assert helpers[3:] == ["store"]
        assert usable.returncode == 0

    def test_a_gitconfig_with_no_gitlab_scoped_list_is_not_given_one(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            venue.hold("gitlab/pat", CANARY)
            (venue.home / ".gitconfig").write_text("", encoding="utf-8")
            login = ForgeLogin(venue.home)

            login.materialise()
            helpers = scoped_helpers(venue.home)
            usable = credential_fill(venue.home)

        assert helpers == []
        assert usable.returncode == 0


class TestTheRoutedEntry(TestCase):
    def test_a_venue_that_routes_the_gitlab_token_elsewhere_logs_in_with_that_entry(self) -> None:
        held = {"venue/gitlab-pat": CANARY, "gitlab/pat": "glpat-the-default-entry"}
        with fake_venue(mounted=False) as venue, isolated_git(venue.home), store_holding(held):
            ConfigSetting.objects.set_value("gitlab_token_pass_key", "venue/gitlab-pat", scope=FACTORY_OVERLAY)
            login = ForgeLogin(venue.home)

            assert login.materialise() is True
            written = login.git_credentials.read_text(encoding="utf-8")

        assert written == f"https://oauth2:{CANARY}@gitlab.com\n"

    def test_an_unreadable_route_fails_and_keeps_the_login_in_place(self) -> None:
        unreadable = PassKeyResolution("gitlab_token_pass_key", "", PassKeySource.UNREADABLE)
        with (
            fake_venue() as venue,
            patch.object(credentials.OverlayConfig, "resolve_pass_key", lambda _self, _name: unreadable),
        ):
            login = ForgeLogin(venue.home)
            login.git_credentials.write_text(f"https://oauth2:{CANARY}@gitlab.com\n", encoding="utf-8")
            with pytest.raises(SecretStoreError, match="gitlab_token_pass_key"):
                login.materialise()
            kept = login.git_credentials.read_text(encoding="utf-8")

        assert kept == f"https://oauth2:{CANARY}@gitlab.com\n"
