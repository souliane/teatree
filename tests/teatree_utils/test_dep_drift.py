"""Tests for ``teatree.utils.dep_drift`` — name normalisation and the editable source path."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.utils.dep_drift import editable_source_path, normalize


class TestNormalize:
    """PEP 503 distribution-name normalization."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Django", "django"),
            ("django_typer", "django-typer"),
            ("django.typer", "django-typer"),
            ("DJANGO__TYPER", "django-typer"),
            ("django-tasks-db", "django-tasks-db"),
            ("PyYAML", "pyyaml"),
        ],
    )
    def test_normalises_to_pep503(self, raw: str, expected: str) -> None:
        assert normalize(raw) == expected


class TestEditableSourcePath:
    """Detecting the editable source via PEP 660 ``direct_url.json``."""

    def test_returns_path_when_editable(self, tmp_path: Path) -> None:
        direct_url = json.dumps(
            {"url": f"file://{tmp_path}/clone", "dir_info": {"editable": True}},
        )
        fake_dist = _FakeDist({"direct_url.json": direct_url})
        with patch("teatree.utils.dep_drift.distribution", return_value=fake_dist):
            assert editable_source_path() == Path(f"{tmp_path}/clone")

    def test_returns_none_when_not_editable(self, tmp_path: Path) -> None:
        direct_url = json.dumps(
            {"url": f"file://{tmp_path}/clone", "dir_info": {"editable": False}},
        )
        fake_dist = _FakeDist({"direct_url.json": direct_url})
        with patch("teatree.utils.dep_drift.distribution", return_value=fake_dist):
            assert editable_source_path() is None

    def test_returns_none_when_direct_url_absent(self) -> None:
        fake_dist = _FakeDist({})
        with patch("teatree.utils.dep_drift.distribution", return_value=fake_dist):
            assert editable_source_path() is None

    def test_returns_none_when_direct_url_unparsable(self) -> None:
        fake_dist = _FakeDist({"direct_url.json": "not json {{{"})
        with patch("teatree.utils.dep_drift.distribution", return_value=fake_dist):
            assert editable_source_path() is None

    def test_returns_none_when_url_not_file_scheme(self) -> None:
        direct_url = json.dumps(
            {"url": "https://example.com/wheel", "dir_info": {"editable": True}},
        )
        fake_dist = _FakeDist({"direct_url.json": direct_url})
        with patch("teatree.utils.dep_drift.distribution", return_value=fake_dist):
            assert editable_source_path() is None


class _FakeDist:
    """Stand-in for ``importlib.metadata.Distribution`` exposing ``read_text``."""

    def __init__(self, files: dict[str, str]) -> None:
        self._files = files

    def read_text(self, name: str) -> str | None:
        return self._files.get(name)
