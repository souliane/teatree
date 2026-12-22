from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from teatree.backends.github.app_auth import AppAuthError
from teatree.backends.github.read_token import READ_TOKEN_FILE_SETTING, PublishedToken, publish, read_token_for

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
READ = {"contents": "read", "metadata": "read"}


@pytest.fixture
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "read-token.json"
    monkeypatch.setenv(READ_TOKEN_FILE_SETTING, str(path))
    return path


def _token(owner: str, *, minutes: int = 60, permissions: dict[str, str] = READ) -> PublishedToken:
    return PublishedToken(owner, f"ghs_invented_{owner}", NOW + timedelta(minutes=minutes), permissions)


@pytest.mark.parametrize(
    ("owner", "published", "served"),
    [
        ("Example-Owner", [_token("example-owner")], "ghs_invented_example-owner"),
        ("example-owner", [_token("other-owner")], None),
        ("example-owner", [_token("example-owner", minutes=4)], None),
        ("example-owner", [], None),
    ],
)
def test_the_worker_reads_only_a_fresh_read_token_of_its_owner(
    token_file: Path, owner: str, published: list[PublishedToken], served: str | None
) -> None:
    publish(published, token_file)

    found = read_token_for(owner, now=NOW)

    assert (found.token if found else None) == served


def test_a_token_that_may_write_is_refused_and_nothing_is_written(token_file: Path) -> None:
    with pytest.raises(AppAuthError, match="more than read"):
        publish([_token("example-owner"), _token("other-owner", permissions={"contents": "write"})], token_file)

    assert not token_file.exists()


def test_a_widened_entry_in_the_file_is_not_served(token_file: Path) -> None:
    token_file.write_text(
        '{"tokens": [{"owner": "example-owner", "token": "ghs_invented", "expires_at": "2026-12-04T10:00:00+00:00", '
        '"permissions": {"contents": "write"}}]}',
        encoding="utf-8",
    )

    assert read_token_for("example-owner", now=NOW) is None


def test_no_configured_file_serves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(READ_TOKEN_FILE_SETTING, raising=False)

    assert read_token_for("example-owner", now=NOW) is None
