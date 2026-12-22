from pathlib import Path

import pytest

from teatree.config.control_database import (
    ENGINE,
    MOUNTED_URL_ID,
    URL_SETTING,
    ControlDatabaseUrlError,
    connection_keywords,
    control_db_url,
    databases,
    describe_target,
    names_database,
)
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING

_PASSWORD = "s3cret-word"


def test_the_url_gives_the_connection_its_name_login_host_and_port() -> None:
    default = databases("postgresql://factory:p%40ss@db.internal:5433/control")["default"]

    assert default["ENGINE"] == ENGINE
    assert (default["NAME"], default["USER"], default["PASSWORD"]) == ("control", "factory", "p@ss")
    assert (default["HOST"], default["PORT"]) == ("db.internal", "5433")


def test_every_connection_gives_up_a_lock_wait_and_an_idle_transaction() -> None:
    options = databases("postgresql://u:p@h/d")["default"]["OPTIONS"]

    assert "-c lock_timeout=10s" in options["options"]
    assert "-c idle_in_transaction_session_timeout=60s" in options["options"]


def test_the_url_keeps_its_ssl_parameters_and_its_own_server_options_after_ours() -> None:
    options = databases(
        "postgresql://u:p@h/d?sslmode=verify-full&sslrootcert=/run/ca.pem&application_name=x"
        "&options=-c%20search_path%3Dcold"
    )["default"]["OPTIONS"]

    assert (options["sslmode"], options["sslrootcert"]) == ("verify-full", "/run/ca.pem")
    assert "application_name" not in options
    assert options["options"].startswith("-c lock_timeout=10s")
    assert options["options"].endswith(" -c search_path=cold")


def test_a_missing_url_leaves_the_database_name_empty_for_the_engine_to_refuse() -> None:
    assert databases("")["default"]["NAME"] == ""


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        pytest.param(f"mysql://u:{_PASSWORD}@h:3306/d", "names no PostgreSQL database", id="other-engine"),
        pytest.param(f"u:{_PASSWORD}@h/d", "names no PostgreSQL database", id="no-scheme"),
        pytest.param(f"postgresql://u:{_PASSWORD}@h:5432/", "names no database", id="no-database"),
        pytest.param(f"postgresql://u:{_PASSWORD}@h:port/d", "port that is not a number", id="bad-port"),
    ],
)
def test_a_url_that_names_no_postgresql_database_is_refused_without_its_password(url: str, problem: str) -> None:
    with pytest.raises(ControlDatabaseUrlError, match=problem) as refused:
        databases(url)

    assert URL_SETTING in str(refused.value)
    assert _PASSWORD not in str(refused.value)
    assert refused.value.__cause__ is None


@pytest.mark.parametrize(
    ("settings_url", "named_url", "expected"),
    [
        pytest.param("postgresql://a:b@h:5432/d", "postgresql://x:y@h:5432/d", True, id="same-database-other-login"),
        pytest.param("postgresql://a:b@h:5432/d", "postgresql://a:b@h:5432/other", False, id="other-name"),
        pytest.param("postgresql://a:b@h:5432/d", "postgresql://a:b@other:5432/d", False, id="other-host"),
        pytest.param("postgresql://a:b@h:5432/d", "postgresql://a:b@h:5433/d", False, id="other-port"),
        pytest.param("postgresql://a:b@h:5432/d", "", False, id="no-url"),
    ],
)
def test_a_connection_is_the_named_database_by_name_host_and_port(
    settings_url: str, named_url: str, *, expected: bool
) -> None:
    assert names_database(databases(settings_url)["default"], named_url) is expected


class TestTheUrlSource:
    _FROM_THE_FILE = "postgresql://worker:from-file@db:5432/control"
    _FROM_THE_ENVIRONMENT = "postgresql://worker:from-env@db:5432/control"

    @pytest.fixture
    def mounted(self, tmp_path: Path) -> dict[str, str]:
        (tmp_path / MOUNTED_URL_ID).write_text(f"{self._FROM_THE_FILE}\n", encoding="utf-8")
        return {MOUNT_DIR_SETTING: str(tmp_path)}

    def test_the_environment_variable_wins_over_the_mounted_secret(self, mounted: dict[str, str]) -> None:
        assert control_db_url({**mounted, URL_SETTING: self._FROM_THE_ENVIRONMENT}) == self._FROM_THE_ENVIRONMENT

    @pytest.mark.parametrize("unset", [{}, {URL_SETTING: ""}, {URL_SETTING: "  "}], ids=["absent", "empty", "blank"])
    def test_without_the_variable_the_mounted_secret_is_read(
        self, mounted: dict[str, str], unset: dict[str, str]
    ) -> None:
        assert control_db_url({**mounted, **unset}) == self._FROM_THE_FILE

    def test_neither_source_reads_as_no_url(self, tmp_path: Path) -> None:
        assert control_db_url({}) == ""
        assert control_db_url({MOUNT_DIR_SETTING: str(tmp_path)}) == ""


class TestTheCredentialFreeTarget:
    def test_names_host_port_and_database_without_the_credential(self) -> None:
        described = describe_target(f"postgresql://operator:{_PASSWORD}@db.internal:6432/control?sslmode=require")

        assert described == "db.internal:6432/control"

    def test_no_url_says_no_database_is_configured(self) -> None:
        assert describe_target("") == "(no control database configured)"

    def test_an_invalid_url_is_named_invalid_without_its_password(self) -> None:
        assert (
            describe_target(f"mysql://operator:{_PASSWORD}@db.internal/control") == "(an invalid control database URL)"
        )


class TestTheDriverKeywords:
    def test_carry_the_login_ssl_options_and_both_server_options_then_the_session_options(self) -> None:
        url = (
            f"postgresql://operator:{_PASSWORD}@db.internal:6432/control"
            "?sslmode=verify-full&options=-c%20search_path%3Dcold_store"
        )

        keywords = connection_keywords(url, connect_timeout=3, session_options="-c statement_timeout=2000")

        assert keywords == {
            "dbname": "control",
            "user": "operator",
            "password": _PASSWORD,
            "host": "db.internal",
            "port": "6432",
            "sslmode": "verify-full",
            "connect_timeout": 3,
            "options": (
                "-c lock_timeout=10s -c idle_in_transaction_session_timeout=60s "
                "-c search_path=cold_store -c statement_timeout=2000"
            ),
        }

    def test_leave_the_login_host_and_port_to_libpq_when_the_url_names_none(self) -> None:
        keywords = connection_keywords("postgresql:///control", connect_timeout=3)

        assert keywords.keys() == {"dbname", "options", "connect_timeout"}
