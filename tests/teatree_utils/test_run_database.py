"""The run pod's own database: where the component says it is, its login, and which projects it serves."""

from pathlib import Path

import pytest

from teatree.ticket_database import shared_db_login
from teatree.types import DbImportStrategy
from teatree.utils import run_database
from teatree.utils.run_database import RunDatabase, RunDatabaseUnavailableError
from tests._control_plane import CONTROL_PLANE

RUN_PODS = {**CONTROL_PLANE, run_database.SETTING: "17"}
WHAT = "the tests of /work/example"


@pytest.mark.parametrize(
    ("value", "major"),
    [("17", 17), (" 16 ", 16), ("", None), ("0", None), ("-17", None), ("seventeen", None), ("17.2", None)],
)
def test_the_pod_s_own_server_is_known_only_by_a_positive_major(value: str, major: int | None) -> None:
    database = RunDatabase.from_env({run_database.SETTING: value})

    assert (database is not None) is (major is not None)
    assert database is None or (database.host, database.shared) == (run_database.HOST, False)


def test_no_setting_means_no_server() -> None:
    assert RunDatabase.from_env({}) is None


def test_the_url_names_the_loopback_server_its_login_and_the_password_it_drew(tmp_path: Path) -> None:
    password = tmp_path / "password"
    password.write_text("drawn@start\n", encoding="utf-8")

    url = RunDatabase(run_database.HOST, run_database.PORT, run_database.USER, password).url("wt42")

    assert url == f"postgresql://{run_database.USER}:drawn%40start@{run_database.HOST}:{run_database.PORT}/wt42"


@pytest.mark.parametrize("content", [None, "", "\n"])
def test_a_server_with_no_password_yet_is_unavailable_and_says_where_it_looked(
    tmp_path: Path, content: str | None
) -> None:
    password = tmp_path / "password"
    if content is not None:
        password.write_text(content, encoding="utf-8")

    with pytest.raises(RunDatabaseUnavailableError, match=str(password)):
        RunDatabase(run_database.HOST, run_database.PORT, run_database.USER, password).password()


@pytest.mark.parametrize(
    ("env", "strategy", "refused_with"),
    [
        pytest.param(RUN_PODS, None, "", id="no-database-declared"),
        pytest.param({}, None, "", id="no-database-no-run-pods"),
        pytest.param(RUN_PODS, {"kind": "dump"}, "", id="any-major"),
        pytest.param(CONTROL_PLANE, {"kind": "dump"}, run_database.COMPONENT, id="absent"),
    ],
)
def test_a_project_s_database_lives_in_run_pods_only_where_the_component_serves_its_major(
    env: dict[str, str], strategy: DbImportStrategy | None, refused_with: str
) -> None:
    refused = run_database.project_database_refusal(WHAT, strategy, env)

    assert (refused_with in refused) if refused_with else refused == ""
    assert refused.startswith(WHAT) or not refused


def test_the_refusal_without_the_component_names_its_folder_and_setting() -> None:
    refused = run_database.project_database_refusal(WHAT, {"kind": "dump"}, {})

    assert run_database.COMPONENT in refused
    assert run_database.SETTING in refused


@pytest.mark.parametrize(
    ("env", "strategy", "held", "refused"),
    [
        pytest.param(RUN_PODS, {"kind": "dump"}, True, True, id="run-pods-with-the-component"),
        pytest.param(RUN_PODS, None, False, False, id="nothing-declared"),
        pytest.param(CONTROL_PLANE, {"kind": "dump"}, False, True, id="no-component"),
        pytest.param({run_database.SETTING: "17"}, {"kind": "dump"}, False, False, id="checkouts-not-contained"),
        pytest.param({**CONTROL_PLANE, "POSTGRES_HOST": "db"}, {"kind": "dump"}, True, True, id="shared-server"),
    ],
)
def test_the_run_pods_hold_a_declared_database_only_where_they_can_serve_it(
    env: dict[str, str], strategy: DbImportStrategy | None, *, held: bool, refused: bool
) -> None:
    assert run_database.held_by_run_pods(strategy, env) is held
    assert bool(run_database.role_refusal(WHAT, strategy, env)) is refused
    assert ("each run pod builds" in run_database.role_refusal(WHAT, strategy, env)) is held


SHARED = {
    "POSTGRES_HOST": "db",
    "POSTGRES_PORT": "5433",
    "POSTGRES_USER": "tester",
    "POSTGRES_PASSWORD": "the-login",
}


def test_without_the_component_the_server_is_the_shared_one_the_pod_env_names() -> None:
    database = RunDatabase.from_env(SHARED)

    assert database is not None
    assert database.shared
    assert database.url("wt42") == "postgresql://tester:the-login@db:5433/wt42"


def test_the_pod_s_own_server_wins_over_a_shared_one() -> None:
    database = RunDatabase.from_env({**SHARED, run_database.SETTING: "17"})

    assert database is not None
    assert (database.host, database.port, database.user) == (run_database.HOST, run_database.PORT, run_database.USER)


def test_a_shared_server_the_env_names_without_a_login_takes_the_one_the_worker_reads() -> None:
    env = {"POSTGRES_HOST": "db"}
    database = RunDatabase.from_env(env)

    assert database is not None
    assert database.user == shared_db_login.factory_superuser(env)
    assert str(database.port) == shared_db_login.shared_db_port(env)


@pytest.mark.parametrize("port", ["fifty", "-1", "70000"])
def test_a_port_that_is_not_one_is_refused_naming_the_setting(port: str) -> None:
    with pytest.raises(RunDatabaseUnavailableError, match="POSTGRES_PORT"):
        RunDatabase.from_env({"POSTGRES_HOST": "db", "POSTGRES_PORT": port})

    assert "POSTGRES_PORT" in run_database.project_database_refusal(
        WHAT, {"kind": "dump"}, {"POSTGRES_PORT": port, "POSTGRES_HOST": "db"}
    )
