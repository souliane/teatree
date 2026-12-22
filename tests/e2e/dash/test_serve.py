"""Checkout server guards protect the live configuration database."""

import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx
import psycopg2
import pytest

import teatree
from e2e.dash import serve
from teatree.config.control_database import URL_SETTING
from teatree.visual_qa_server import DATABASE_OVERRIDES, SERVER_START_TIMEOUT_S
from tests._control_store import ControlStore

SCRATCH_REFUSAL = "visual QA requires an isolated scratch directory"
LIVE_CONTROL_DB_DIR = "/var/lib/teatree/control-db"
SCRATCH_DATABASES = r"SELECT datname FROM pg_database WHERE datname LIKE 'teatree\_visual\_qa\_%'"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in (*DATABASE_OVERRIDES, "XDG_DATA_HOME", "TMPDIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "e2e.dash.settings")
    return monkeypatch


def test_foreign_import_refusal_names_both_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "other" / "teatree" / "__init__.py"
    monkeypatch.setattr(teatree, "__file__", str(foreign))

    with pytest.raises(SystemExit) as error:
        serve.main()

    assert str(foreign.parent) in str(error.value)
    assert str(Path(serve.__file__).resolve().parents[2] / "src" / "teatree") in str(error.value)


@pytest.mark.parametrize(
    ("variable", "settings_module", "refusal"),
    [
        (URL_SETTING, "teatree.settings", "visual QA requires e2e.dash.settings"),
        (URL_SETTING, "e2e.dash.settings", "visual QA refuses inherited database overrides"),
        ("T3_CONTROL_DB_DIR", "e2e.dash.settings", "visual QA refuses inherited database overrides"),
        ("DATABASE_URL", "e2e.dash.settings", "visual QA refuses inherited database overrides"),
    ],
)
def test_live_database_override_is_refused_and_left_untouched(
    clean_env: pytest.MonkeyPatch, control_store: ControlStore, variable: str, settings_module: str, refusal: str
) -> None:
    control_store.set_setting("sentinel", "untouched")
    stored = "SELECT scope, key, value FROM teatree_config_setting ORDER BY key"
    before = control_store.rows(stored)
    for key in DATABASE_OVERRIDES:
        clean_env.delenv(key, raising=False)
    clean_env.setenv("DJANGO_SETTINGS_MODULE", settings_module)
    clean_env.setenv(variable, LIVE_CONTROL_DB_DIR if variable == "T3_CONTROL_DB_DIR" else control_store.url)

    with pytest.raises(SystemExit, match=refusal):
        serve.main()

    assert control_store.rows(stored) == before


@pytest.mark.parametrize(
    ("xdg_data_home", "tmpdir"),
    [
        ("teatree-visual-qa-xdg", "teatree-visual-qa-tmp"),
        ("scratch", "scratch"),
    ],
    ids=["tmpdir-differs", "not-a-visual-qa-directory"],
)
def test_scratch_directory_must_be_one_the_gate_created(
    tmp_path: Path, clean_env: pytest.MonkeyPatch, xdg_data_home: str, tmpdir: str
) -> None:
    clean_env.setenv("XDG_DATA_HOME", str(tmp_path / xdg_data_home))
    clean_env.setenv("TMPDIR", str(tmp_path / tmpdir))

    with pytest.raises(SystemExit, match=SCRATCH_REFUSAL):
        serve.main()


def _scratch_databases() -> set[str]:
    with closing(psycopg2.connect(os.environ["FACTORY_TEST_DB_URL"])) as connection, connection.cursor() as cursor:
        cursor.execute(SCRATCH_DATABASES)
        return {name for (name,) in cursor.fetchall()}


def _serve_until_listening(port: int, server: "subprocess.Popen[bytes]", log: Path) -> httpx.Response:
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while server.poll() is None and time.monotonic() < deadline:
        try:
            return httpx.get(f"http://127.0.0.1:{port}/dash/health/")
        except httpx.TransportError:
            time.sleep(0.2)
    message = f"the scratch server never answered (exit {server.poll()}): {log.read_text(encoding='utf-8')[-1500:]}"
    raise AssertionError(message)


def test_the_scratch_server_serves_the_seeded_board_from_a_database_it_drops_when_stopped(tmp_path: Path) -> None:
    scratch = tmp_path / "teatree-visual-qa-run"
    scratch.mkdir()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    environment = {
        **{key: value for key, value in os.environ.items() if key not in DATABASE_OVERRIDES},
        "DJANGO_SETTINGS_MODULE": "e2e.dash.settings",
        "XDG_DATA_HOME": str(scratch),
        "TMPDIR": str(scratch),
        "T3_VISUAL_QA_PORT": str(port),
    }
    before = _scratch_databases()

    log = scratch / "server.log"
    with log.open("w", encoding="utf-8") as output:
        server = subprocess.Popen(
            [sys.executable, serve.__file__],
            cwd=Path(serve.__file__).parents[2],
            env=environment,
            stdout=output,
            stderr=output,
        )
        try:
            health = _serve_until_listening(port, server, log)
            loops = httpx.get(f"http://127.0.0.1:{port}/dash/loops/")
            running = _scratch_databases() - before
        finally:
            server.send_signal(signal.SIGTERM)
            server.wait(timeout=SERVER_START_TIMEOUT_S)

    assert (health.status_code, loops.status_code, "db_backup" in loops.text) == (200, 200, True), log.read_text(
        encoding="utf-8"
    )
    assert len(running) == 1
    assert not running & _scratch_databases()
