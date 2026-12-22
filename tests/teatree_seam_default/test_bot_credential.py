from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.backends.github.read_token import READ_TOKEN_FILE_SETTING, PublishedToken, publish
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.seam_default.credentials import APP_READ_ACCOUNT, BotCredential, factory_bot_credential


@pytest.fixture
def entries() -> Iterator[dict[str, str]]:
    stored = {"gitlab_factory_bot_token": "gitlab-bot-entry", "github_token": "github-bot-entry"}

    def resolved(_overlay: str, *, credential: str) -> ForgeTokenResolution:
        token = stored.get(credential, "")
        return ForgeTokenResolution(
            credential, "t3-teatree", ForgeTokenState.TOKEN if token else ForgeTokenState.UNSET, token
        )

    with patch("teatree.seam_default.credentials.resolve_named_overlay_token", side_effect=resolved):
        yield stored


@pytest.fixture
def published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "read-token.json"
    monkeypatch.setenv(READ_TOKEN_FILE_SETTING, str(path))
    expires = datetime.now(UTC) + timedelta(hours=1)
    publish([PublishedToken("example-owner", "ghs-invented-read", expires, {"contents": "read"})], path)


@pytest.mark.usefixtures("entries", "published")
@pytest.mark.parametrize(
    ("forge", "reading", "expected"),
    [
        ("github", True, BotCredential("ghs-invented-read", APP_READ_ACCOUNT, 20, reads_only=True)),
        ("github", False, BotCredential("github-bot-entry")),
        ("gitlab", True, BotCredential("gitlab-bot-entry")),
    ],
)
def test_a_github_read_takes_the_app_read_token_and_anything_else_the_bot_entry(
    forge: str, *, reading: bool, expected: BotCredential
) -> None:
    assert factory_bot_credential(forge, "example-owner/example-repo", reading=reading) == expected


def test_a_personal_instance_with_no_bot_entry_and_no_app_has_no_bot_credential(
    entries: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entries.clear()
    monkeypatch.delenv(READ_TOKEN_FILE_SETTING, raising=False)

    assert factory_bot_credential("github", "example-owner/example-repo", reading=True).token == ""
    assert factory_bot_credential("gitlab", "example-owner/example-repo").token == ""
