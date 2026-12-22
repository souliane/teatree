from collections.abc import Generator
from contextlib import contextmanager

import pytest
from django.db import DEFAULT_DB_ALIAS, connections

from teatree.config.control_database import URL_SETTING

CONTAINER_ONLY_DIR = "/nonexistent/container-only/control-db"
UNREACHABLE_HOST = "127.0.0.1"
UNREACHABLE_PORT = "1"


@contextmanager
def host_pointed_at_the_container_only_db(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """The host case: the control database is a server only the container reaches AND the ORM is aimed at it.

    Both halves are the scenario: aiming the environment alone leaves the ORM on a reachable database. Call it from a
    transactional test or one with no database access — the worker's connection is detached for the block.
    """
    wrapper = connections[DEFAULT_DB_ALIAS]
    if wrapper.in_atomic_block:
        msg = "the default connection cannot be detached inside an atomic block; use a transactional test"
        raise RuntimeError(msg)
    monkeypatch.setenv("T3_CONTROL_DB_DIR", CONTAINER_ONLY_DIR)
    monkeypatch.setenv(URL_SETTING, f"postgresql://nobody@{UNREACHABLE_HOST}:{UNREACHABLE_PORT}/absent")
    settings = wrapper.settings_dict
    original_server = {key: settings[key] for key in ("HOST", "PORT")}
    original_raw = wrapper.connection
    wrapper.connection = None
    settings.update(HOST=UNREACHABLE_HOST, PORT=UNREACHABLE_PORT)
    try:
        yield
    finally:
        redirected_raw = wrapper.connection
        if redirected_raw is not None and redirected_raw is not original_raw:
            redirected_raw.close()
        settings.update(original_server)
        wrapper.connection = original_raw
