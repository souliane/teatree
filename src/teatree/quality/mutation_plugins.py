"""The pytest plugins a mutation run injects into the checkout it measures; no doctest collection imports them."""

from collections.abc import Iterable
from pathlib import Path, PurePath, PurePosixPath

INJECTED_PLUGINS = PurePosixPath("teatree/mutant_table/injected_plugins")
INJECTED_PLUGINS_DIR = Path(__file__).resolve().parents[2] / INJECTED_PLUGINS


def doctest_ignore(source_root: str) -> str:
    return f"--ignore={PurePosixPath(source_root, INJECTED_PLUGINS)}"


def doctest_collectable[P: str | PurePath](paths: Iterable[P], source_root: str) -> tuple[P, ...]:
    plugins = PurePosixPath(source_root, INJECTED_PLUGINS)
    return tuple(path for path in paths if not PurePosixPath(path).is_relative_to(plugins))
