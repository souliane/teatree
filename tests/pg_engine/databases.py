"""The ``DATABASES`` of every test settings module: the PostgreSQL server ``FACTORY_TEST_DB_URL`` names."""

import os
from typing import cast

from django.core.exceptions import ImproperlyConfigured

from teatree.config.control_database import databases

TEST_DB_URL_ENV = "FACTORY_TEST_DB_URL"
ENGINE = "tests.pg_engine"
#: A test holds its transaction across real pushes, which a loaded box stretches past the control database's limit.
#: The later option wins on the server.
NO_IDLE_LIMIT = "-c idle_in_transaction_session_timeout=0"


def databases_of_the_test_url() -> dict[str, dict[str, object]]:
    if not (url := os.environ.get(TEST_DB_URL_ENV, "").strip()):
        message = (
            f"{TEST_DB_URL_ENV} names the PostgreSQL database the tests run beside "
            "(postgresql://<user>:<password>@<host>:<port>/<database>); each worker creates test_<database> on it"
        )
        raise ImproperlyConfigured(message)
    configured = databases(url)
    configured["default"]["ENGINE"] = ENGINE
    options = cast("dict[str, str]", configured["default"]["OPTIONS"])
    options["options"] = f"{options['options']} {NO_IDLE_LIMIT}"
    return configured
