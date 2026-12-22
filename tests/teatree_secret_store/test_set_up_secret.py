"""What the dashboard's own set-up obtained is stored through the secret writer and readable at once."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.secret_store import set_up_secret
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError
from teatree.utils.secrets import SecretStoreError, read_pass, secret_writable, write_pass
from tests._factory_store_fakes import CANARY, fake_venue

_NAME = "github/oauth-app"
_CONTAINER = "factory-github-oauth-client-secret"
_CLOCK = "teatree.secret_store.set_up_secret.time.monotonic"


@pytest.mark.real_secret_store
class TestTheSignInAppSSecret(TestCase):
    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.addCleanup(set_up_secret.forget_stored)

    def test_it_reads_back_before_the_mounted_file_shows_it_and_from_that_file_afterwards(self) -> None:
        self.venue.mount_file(_CONTAINER, "put in by hand")
        with (
            patch.object(SecretWriterClient, "put_set_up", return_value=PutResult(_CONTAINER, "2")) as put,
            patch(_CLOCK, return_value=100.0),
        ):
            assert write_pass(_NAME, CANARY)
            assert read_pass(_NAME) == CANARY
        put.assert_called_once_with(_CONTAINER, CANARY)

        self.venue.mount_file(_CONTAINER, "what the mount shows now")
        with patch(_CLOCK, return_value=100.0 + 601.0):
            assert read_pass(_NAME) == "what the mount shows now"

    def test_a_refusal_keeps_nothing_and_never_repeats_the_value(self) -> None:
        refusal = SecretWriterError("the cluster refused to store the secret in factory-sign-in", status=502)
        with (
            patch.object(SecretWriterClient, "put_set_up", side_effect=refusal),
            pytest.raises(SecretStoreError, match="factory-sign-in") as refused,
        ):
            write_pass(_NAME, CANARY)

        assert CANARY not in str(refused.value)
        assert read_pass(_NAME) == ""

    def test_it_is_writable_exactly_while_the_writer_answers(self) -> None:
        for answers in (True, False):
            with self.subTest(answers=answers), patch.object(SecretWriterClient, "healthy", return_value=answers):
                assert secret_writable(_NAME) is answers
