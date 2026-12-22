"""The secret facade over an installed store: reading, required reads, safe overwrites and its texts."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from teatree.utils import secrets
from teatree.utils.secrets import SecretNotFoundError, SecretStoreError, use_store
from tests.secret_memory_store import MemoryStore


@pytest.fixture
def store(_clear_backend_caches: None) -> Iterator[MemoryStore]:
    memory = MemoryStore()
    with use_store(memory):
        yield memory


class TestPassEntryExists:
    def test_returns_true_when_pass_resolves_value(self) -> None:
        with patch("teatree.utils.secrets.read_pass", return_value="value"):
            assert secrets.pass_entry_exists("acme/token") is True

    def test_returns_false_when_pass_returns_empty(self) -> None:
        with patch("teatree.utils.secrets.read_pass", return_value=""):
            assert secrets.pass_entry_exists("acme/token") is False


class TestReadPassRequired:
    """The fail-loud reader: raise, naming the key, on an absent or empty entry."""

    def test_returns_the_first_line(self, store: MemoryStore) -> None:
        store.write("acme/token", "s3cret\nother\n")
        assert secrets.read_pass_required("acme/token") == "s3cret"

    def test_raises_and_names_key_and_remedy_when_entry_absent(self, store: MemoryStore) -> None:
        with pytest.raises(secrets.SecretNotFoundError, match=r"acme/token.*memory set acme/token"):
            secrets.read_pass_required("acme/token")

    def test_raises_when_entry_is_empty(self, store: MemoryStore) -> None:
        store.write("acme/token", "\n")
        with pytest.raises(secrets.SecretNotFoundError, match="empty"):
            secrets.read_pass_required("acme/token")


class TestWritePassWithBackup:
    """The shared safe-overwrite primitive: back up the prior value, or refuse to clobber."""

    def test_writes_straight_through_when_no_prior_value_exists(self) -> None:
        written: list[tuple[str, str]] = []
        with (
            patch("teatree.utils.secrets.read_pass", return_value=""),
            patch("teatree.utils.secrets.write_pass", side_effect=lambda k, v: written.append((k, v)) or True),
        ):
            backup = secrets.write_pass_with_backup("acme/token", "abc", echo=lambda _: None)

        assert backup == ""
        assert written == [("acme/token", "abc")]

    def test_copies_the_prior_value_to_a_stamped_backup_before_overwriting(self) -> None:
        written: list[tuple[str, str]] = []
        with (
            patch("teatree.utils.secrets.read_pass", return_value="previous"),
            patch("teatree.utils.secrets.write_pass", side_effect=lambda k, v: written.append((k, v)) or True),
        ):
            backup = secrets.write_pass_with_backup("acme/token", "abc", echo=lambda _: None)

        assert backup.startswith("acme/token.bak-")
        assert written == [(backup, "previous"), ("acme/token", "abc")], "the backup must precede the overwrite"

    def test_announces_the_backup_key_it_wrote(self) -> None:
        said: list[str] = []
        with (
            patch("teatree.utils.secrets.read_pass", return_value="previous"),
            patch("teatree.utils.secrets.write_pass", return_value=True),
        ):
            backup = secrets.write_pass_with_backup("acme/token", "abc", echo=said.append)

        assert any(backup in line for line in said)

    def test_a_failed_backup_raises_and_never_overwrites_the_original(self) -> None:
        written: list[tuple[str, str]] = []

        def refuse_backup(key: str, value: str) -> bool:
            written.append((key, value))
            return ".bak-" not in key

        with (
            patch("teatree.utils.secrets.read_pass", return_value="previous"),
            patch("teatree.utils.secrets.write_pass", side_effect=refuse_backup),
            pytest.raises(secrets.SecretStoreError, match="acme/token"),
        ):
            secrets.write_pass_with_backup("acme/token", "abc", echo=lambda _: None)

        assert all(".bak-" in key for key, _ in written), "the original must stay untouched when the backup fails"

    def test_a_failed_insert_raises_rather_than_reporting_a_write_that_did_not_happen(self) -> None:
        with (
            patch("teatree.utils.secrets.read_pass", return_value=""),
            patch("teatree.utils.secrets.write_pass", return_value=False),
            pytest.raises(secrets.SecretStoreError, match="acme/token"),
        ):
            secrets.write_pass_with_backup("acme/token", "abc", echo=lambda _: None)

    def test_an_empty_value_is_refused_before_any_write(self) -> None:
        with (
            patch("teatree.utils.secrets.read_pass", return_value="previous"),
            patch("teatree.utils.secrets.write_pass", return_value=True) as write,
            pytest.raises(secrets.SecretStoreError, match="empty"),
        ):
            secrets.write_pass_with_backup("acme/token", "   ", echo=lambda _: None)

        assert write.call_count == 0


class TestPassEntryNames:
    def test_lists_the_names_directly_under_the_prefix(self, store: MemoryStore) -> None:
        store.write("team/a", "1")
        store.write("team/b", "2")
        store.write("team/deeper/c", "3")
        assert secrets.pass_entry_names("team") == frozenset({"a", "b"})


class TestMessages:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (
                SecretStoreError.refused_empty("team/token", MemoryStore()),
                "refusing to write an empty value to 'team/token' in the memory store",
            ),
            (
                SecretStoreError.not_backed_up("team/token", "team/token.bak-20260101T000000Z"),
                (
                    "could not back up the existing value of 'team/token' to 'team/token.bak-20260101T000000Z' — "
                    "refusing to overwrite an entry whose prior value would be unrecoverable"
                ),
            ),
            (
                SecretStoreError.not_written("team/token"),
                "writing 'team/token' to the secret store failed — nothing was stored",
            ),
            (
                SecretNotFoundError.absent("team/token", MemoryStore()),
                "secret 'team/token' has no entry in the memory store — set it with `memory set team/token`",
            ),
            (
                SecretNotFoundError.empty("team/token", MemoryStore()),
                "secret 'team/token' is empty in the memory store — set it with `memory set team/token`",
            ),
        ],
    )
    def test_error_text(self, message: Exception, expected: str) -> None:
        assert str(message) == expected

    def test_backup_announcement_text(self, store: MemoryStore) -> None:
        said: list[str] = []
        secrets.write_pass("team/token", "previous")
        backup = secrets.write_pass_with_backup("team/token", "replacement", echo=said.append)
        assert said == [f"OK    Backed up the previous value to `{backup}` before overwriting."]
        assert store.read("team/token") == "replacement"


class TestSecretStoreReady:
    """Whether a read can be answered now: an empty answer means absent only when it can."""

    def test_an_installed_store_with_the_overlay_registry_ready_can_answer(self, store: MemoryStore) -> None:
        assert secrets.secret_store_ready() is True

    def test_the_store_before_the_app_registry_is_ready_cannot_answer(self) -> None:
        with use_store(secrets.NotReadyStore()):
            assert secrets.secret_store_ready() is False

    def test_a_store_while_the_overlays_are_being_discovered_cannot_answer(self, store: MemoryStore) -> None:
        with patch("teatree.utils.secrets.overlay_resolver", return_value=secrets.NOT_READY):
            assert secrets.secret_store_ready() is False
