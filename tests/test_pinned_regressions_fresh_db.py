# test-path: cross-cutting — run_regression_corpus, shared by `t3 eval pinned-regressions` and the `t3 eval` suite.
"""The regression corpus runs on its own fresh schema, never the ambient database's own tables."""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import psycopg2
import pytest
from django.db import connection

from tests.pg_engine.databases import TEST_DB_URL_ENV

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CORPUS = (
    "import sys\n"
    "from teatree.utils.django_bootstrap import ensure_django\n"
    "ensure_django()\n"
    "from teatree.eval.regression_corpus import render_text, run_regression_corpus\n"
    "report = run_regression_corpus()\n"
    "print(render_text(report))\n"
    "sys.exit(0 if report.ok else 1)\n"
)


def _names(url: str, query: str) -> set[str]:
    with closing(psycopg2.connect(url)) as session, session.cursor() as cursor:
        cursor.execute(query)
        return {name for (name,) in cursor.fetchall()}


@pytest.fixture
def stale_ambient_url(django_db_setup: None) -> Iterator[str]:
    settings = connection.settings_dict
    server = {key: str(settings[key.upper()]) for key in ("user", "password", "host", "port")}
    name = f"{settings['NAME']}_stale"[:63]
    credentials = f"{quote(server['user'])}:{quote(server['password'], safe='')}"
    url = f"postgresql://{credentials}@{server['host']}:{server['port']}/{name}"
    with closing(psycopg2.connect(dbname="postgres", **server)) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            cursor.execute(f'CREATE DATABASE "{name}"')
        try:
            with closing(psycopg2.connect(url)) as session, session.cursor() as cursor:
                cursor.execute("CREATE TABLE teatree_anthropic_token_usage (x integer)")
                session.commit()
            yield url
        finally:
            with admin.cursor() as cursor:
                cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.mark.timeout(300)
def test_a_stale_ambient_database_neither_reds_the_corpus_nor_is_touched(
    tmp_path: Path, stale_ambient_url: str
) -> None:
    env = {
        **os.environ,
        "XDG_DATA_HOME": str(tmp_path),
        "DJANGO_SETTINGS_MODULE": "tests.django_settings",
        TEST_DB_URL_ENV: stale_ambient_url,
        "PYTHONPATH": str(_REPO_ROOT),
    }
    env.pop("FACTORY_SRC_DIR", None)

    result = subprocess.run(
        [sys.executable, "-c", _CORPUS],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert [line for line in result.stdout.splitlines() if line.startswith("FAIL")] == []
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    public_tables = "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    assert _names(stale_ambient_url, public_tables) == {"teatree_anthropic_token_usage"}
    assert _names(stale_ambient_url, "SELECT nspname FROM pg_namespace WHERE nspname LIKE 't3_corpus_%'") == set()
