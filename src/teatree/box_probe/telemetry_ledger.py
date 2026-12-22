import os
from pathlib import Path

from django.db import DEFAULT_DB_ALIAS, connections

from teatree import path_helpers
from teatree.config.control_database import control_db_url, names_database
from teatree.utils.hook_registry import loop_registry_dir

_LIVE_LOOP_REGISTRY_DIR = loop_registry_dir()


def leaks_into_live_spans(span_folder: Path) -> bool:
    # The span folder is keyed by the machine's data dir, never by the database that wrote the row.
    live_folders = (
        path_helpers.PathHelpers.true_canonical_data_dir() / "otel",
        _LIVE_LOOP_REGISTRY_DIR / "otel",
    )
    writes_from_live_database = names_database(connections[DEFAULT_DB_ALIAS].settings_dict, control_db_url(os.environ))
    return any(span_folder.resolve() == folder.resolve() for folder in live_folders) and not writes_from_live_database
