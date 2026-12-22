import stat
from pathlib import Path

import pytest

from teatree import django_secret_key, settings
from teatree.django_secret_key import ensure_key_file, stored_key


def test_init_writes_a_key_once_readable_by_the_owner_only(tmp_path: Path) -> None:
    key_file = tmp_path / "data" / "django-secret-key"

    assert ensure_key_file(key_file)
    assert len(stored_key(key_file)) == 96
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600


def test_a_key_once_written_is_never_replaced(tmp_path: Path) -> None:
    key_file = tmp_path / "django-secret-key"
    ensure_key_file(key_file)
    first = stored_key(key_file)

    assert not ensure_key_file(key_file)
    assert stored_key(key_file) == first


def test_an_empty_key_file_is_filled(tmp_path: Path) -> None:
    key_file = tmp_path / "django-secret-key"
    key_file.write_text("\n", encoding="ascii")

    assert ensure_key_file(key_file)
    assert stored_key(key_file)


def test_the_entry_point_needs_the_one_verb(capsys: pytest.CaptureFixture[str]) -> None:
    assert django_secret_key.main([]) == django_secret_key.EX_BAD_CALL
    assert "usage" in capsys.readouterr().err


def test_settings_read_the_variable_and_the_file_from_this_home() -> None:
    assert (settings.DJANGO_KEY_VARIABLE, settings.SECRET_KEY_FILE) == (
        django_secret_key.KEY_VARIABLE,
        django_secret_key.KEY_FILE,
    )
