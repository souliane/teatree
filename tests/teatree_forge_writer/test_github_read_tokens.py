import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase

from teatree.backends.github.app_auth import AppAuthError, InstallationTokens
from teatree.backends.github.read_token import READ_TOKEN_FILE_SETTING, read_token_for
from teatree.core.models import GitHubAppInstallation
from teatree.forge_writer.github_read_tokens import ReadTokenPublisher
from tests._github_api_fake import FakeGitHub

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
MINTED = {"token": "ghs_invented_read", "expires_at": (NOW + timedelta(hours=1)).isoformat()}


class TestTheWriterPublishesReadTokens(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.pem = (
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
            .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            .decode()
        )
        owned = GitHubAppInstallation.objects.observed(app_id=4242, installation_id=77, account_login="Example-Owner")
        owned.add_pending([9001, 9002])
        owned.confirm([9001], reported_by_github=[9001, 9002])
        pending = GitHubAppInstallation.objects.observed(app_id=4242, installation_id=78, account_login="other-owner")
        pending.add_pending([9100])

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "read-token.json"
        environment = patch.dict(os.environ, {READ_TOKEN_FILE_SETTING: str(self.path)})
        key = patch("teatree.forge_writer.github_read_tokens.mounted_payload", return_value=self.pem)
        for started in (environment, key):
            started.start()
            self.addCleanup(started.stop)
        self.fake = FakeGitHub(bearer=None)
        self.publisher = ReadTokenPublisher(tokens=InstallationTokens(clock=lambda: NOW), clock=lambda: NOW)

    def test_one_read_token_per_installation_over_its_confirmed_repositories(self) -> None:
        self.fake.answer("POST", "/app/installations/77/access_tokens", {**MINTED, "permissions": {"contents": "read"}})

        with self.fake.serving():
            due = self.publisher.publish()

        assert self.fake.targets == ["POST /app/installations/77/access_tokens"]
        body = json.loads(self.fake.requests[0].content)
        assert body["repository_ids"] == [9001]
        assert set(body["permissions"].values()) == {"read"}
        assert read_token_for("example-owner", now=NOW).token == "ghs_invented_read"
        assert due == NOW + timedelta(minutes=55)

    def test_an_answer_granting_more_than_read_is_never_published(self) -> None:
        self.fake.answer(
            "POST", "/app/installations/77/access_tokens", {**MINTED, "permissions": {"contents": "write"}}
        )

        with self.fake.serving(), pytest.raises(AppAuthError):
            self.publisher.publish()

        assert not self.path.exists()

    def test_without_the_app_key_nothing_is_minted(self) -> None:
        with patch("teatree.forge_writer.github_read_tokens.mounted_payload", return_value=None), self.fake.serving():
            assert self.publisher.publish() is None

        assert self.fake.requests == []
