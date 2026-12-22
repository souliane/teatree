"""Shared staging helpers for the teatree config test package.

``_write_manage_py`` stages an on-disk ``manage.py`` (overlay-class discovery); ``_installed``
pins the overlays the entry-point scan reports.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from tests._overlay_answer import answering_overlays, overlay_entry_point


def _write_manage_py(project_path: Path, settings_module: str = "myapp.settings") -> None:
    project_path.mkdir(parents=True, exist_ok=True)
    (project_path / "manage.py").write_text(f'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "{settings_module}")\n')


@contextmanager
def _installed(*names: str) -> Iterator[None]:
    """Run with core finding exactly these overlays (a registry row alone is not an overlay)."""
    with (
        answering_overlays(*(overlay_entry_point(name) for name in names)),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=None),
    ):
        yield
