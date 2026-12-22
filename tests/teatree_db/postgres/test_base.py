import pytest
from django.db import OperationalError
from django.db.utils import ConnectionHandler
from django.test import TestCase

from teatree.config.control_database import URL_SETTING, databases
from teatree.core.models import Ticket
from teatree.db.postgres.base import ControlDatabaseUnsetError


def test_a_connection_with_no_database_name_refuses_naming_the_url_variable() -> None:
    connection = ConnectionHandler(databases(""))["default"]

    with pytest.raises(ControlDatabaseUnsetError, match=URL_SETTING):
        connection.get_connection_params()


def test_the_refusal_is_an_operational_error_so_django_checks_only_warn() -> None:
    assert issubclass(ControlDatabaseUnsetError, OperationalError)


def test_a_named_database_gets_ordinary_connection_parameters() -> None:
    connection = ConnectionHandler(databases("postgresql://u:p@h:5432/control?sslmode=require"))["default"]

    params = connection.get_connection_params()

    assert (params["dbname"], params["user"], params["host"], params["port"]) == ("control", "u", "h", "5432")
    assert params["sslmode"] == "require"


class TestExternalTextWithANulIsStoredWithoutIt(TestCase):
    def test_a_json_column_drops_it_from_every_key_and_value(self) -> None:
        ticket = Ticket.objects.create(extra={"la\x00bels": [{"name": "a\x00b"}, "literal \\u0000 stays", 0, None]})

        ticket.refresh_from_db()

        assert ticket.extra == {"labels": [{"name": "ab"}, "literal \\u0000 stays", 0, None]}

    def test_a_text_column_drops_it_on_a_save_and_on_an_update(self) -> None:
        ticket = Ticket.objects.create(short_description="a\x00b")
        Ticket.objects.filter(pk=ticket.pk).update(variant="c\x00d")

        ticket.refresh_from_db()

        assert (ticket.short_description, ticket.variant) == ("ab", "cd")
