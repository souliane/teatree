"""The measurement prints readability, counts and fingerprints, leaves the live home as it found it, and never a value."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.forge_writer.fingerprint import fingerprint
from teatree.secret_store.secret_registry import SecretStore, secret_manager_references
from tests._factory_store_fakes import CANARY, GITLAB_SECRET, fake_venue
from tests._git_login_kit import isolated_git

EARLIER = "the-login-the-old-generator-wrote"
WITHHELD = "factory-slack-bot-token"


@pytest.mark.real_secret_store
class TestTheMeasurement(TestCase):
    def _measure(self) -> tuple[str, str]:
        with fake_venue() as venue, isolated_git(venue.home):
            for secret in set(secret_manager_references(SecretStore.CLUSTER).values()) - {WITHHELD}:
                venue.mount_file(secret, CANARY)
            live = venue.home / ".git-credentials"
            live.write_text(f"https://oauth2:{EARLIER}@gitlab.com\n", encoding="utf-8")
            out = StringIO()

            call_command("measure_identity_read", stdout=out)

            assert live.read_text(encoding="utf-8") == f"https://oauth2:{EARLIER}@gitlab.com\n"
            assert sorted(path.name for path in venue.home.iterdir() if path.name != ".local") == [".git-credentials"]
        return out.getvalue(), EARLIER

    def test_each_covered_entry_is_reported_readable_or_not_by_fingerprint(self) -> None:
        text, _ = self._measure()

        assert f"{GITLAB_SECRET}: readable fp:{fingerprint(CANARY)}" in text
        assert f"{WITHHELD}: unreadable" in text

    def test_the_new_generator_output_sits_next_to_the_live_home_and_names_the_difference(self) -> None:
        text, earlier = self._measure()

        assert f"git store login: live fp:{fingerprint(earlier)}, new fp:{fingerprint(CANARY)}, differs" in text
        assert "projects with their own login: live 0, new 0, same" in text

    def test_no_value_is_printed(self) -> None:
        text, earlier = self._measure()

        assert CANARY not in text
        assert earlier not in text
