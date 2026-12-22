"""Run a pytest session of its own over a few written files, on a private database of the test server.

For the tests that pin what a pytest plugin of this suite does across a whole session: the child's worker database is
created from the worker's migrated template, and both child databases are dropped after.
"""

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
from psycopg2 import sql

from teatree.quality.pytest_resource_contract import nested_pytest_env
from tests.pg_engine.databases import TEST_DB_URL_ENV

_REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _empty_database_url() -> Iterator[str]:
    server = urlsplit(os.environ[TEST_DB_URL_ENV])
    name = f"child_pytest_{uuid.uuid4().hex[:16]}"
    with closing(
        psycopg2.connect(
            dbname="postgres", user=server.username, password=server.password, host=server.hostname, port=server.port
        )
    ) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield server._replace(path=f"/{name}").geturl()
        finally:
            with admin.cursor() as cursor:
                for leftover in (name, f"test_{name}"):
                    cursor.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(leftover)))


def run_child_pytest(
    directory: Path, files: dict[str, str], *, template: str, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Write *files* into *directory* and run pytest there, serially, on a private database."""
    [result] = run_child_pytest_sessions([(directory, files)], template=template, timeout=timeout)
    return result


def run_child_pytest_sessions(
    sessions: Sequence[tuple[Path, dict[str, str]]], *, template: str, timeout: int
) -> list[subprocess.CompletedProcess[str]]:
    """Run one pytest session per *(directory, files)*, in order, all on the same private database."""
    with _empty_database_url() as base:
        return [
            _run_session(directory, files, base, template=template, timeout=timeout) for directory, files in sessions
        ]


def _run_session(
    directory: Path, files: dict[str, str], base: str, *, template: str, timeout: int
) -> subprocess.CompletedProcess[str]:
    for name, text in files.items():
        (directory / name).write_text(text, encoding="utf-8")
    with (directory / "conftest.py").open("a", encoding="utf-8") as plugin:
        plugin.write(f"""

def pytest_sessionstart(session):
    from django.db import connection
    connection.settings_dict["TEST"]["TEMPLATE"] = {template!r}
""")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-n0", "-q", "--color=no", str(directory)],
        env=nested_pytest_env(
            **{
                TEST_DB_URL_ENV: base,
                "XDG_DATA_HOME": str(directory),
                "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), str(_REPO_ROOT / "src")]),
            }
        ),
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
