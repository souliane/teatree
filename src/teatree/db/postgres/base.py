"""Django's PostgreSQL backend for the control database.

It refuses a connection whose URL was never configured, and it stores text without the NUL character: PostgreSQL
refuses NUL in a text or JSON column, and text written by other people (an issue title, a chat message) can carry it.
"""

from collections.abc import Callable, Iterable
from json import JSONEncoder
from typing import cast

from django.db import DEFAULT_DB_ALIAS, OperationalError
from django.db.backends.postgresql import base, operations

from teatree.config.control_database import MOUNTED_URL_ID, URL_SETTING

_NUL = "\x00"


class ControlDatabaseUnsetError(OperationalError):
    def __init__(self) -> None:
        super().__init__(
            f"the control database is PostgreSQL and neither {URL_SETTING} nor the mounted secret {MOUNTED_URL_ID} "
            "names one; set either to the database's URL"
        )


def _text_param(value: object) -> object:
    return value.replace(_NUL, "") if isinstance(value, str) and _NUL in value else value


def _json_value(value: object) -> object:
    match value:
        case dict():
            return {_text_param(key): _json_value(item) for key, item in value.items()}
        case list() | tuple():
            return [_json_value(item) for item in value]
    return _text_param(value)


def _params(params: object) -> object:
    match params:
        case dict():
            return {name: _text_param(value) for name, value in params.items()}
        case list() | tuple():
            return tuple(map(_text_param, params))
    return params


def _without_nul(execute: Callable[..., object], sql: str, params: object, *forwarded: object) -> object:
    """Django ``execute_wrapper`` dropping NUL from the statement's text parameters."""
    many, _context = forwarded
    cleaned = [_params(row) for row in cast("Iterable[object]", params)] if many else _params(params)
    return execute(sql, cleaned, *forwarded)


class DatabaseOperations(operations.DatabaseOperations):
    def adapt_json_value(self, value: object, encoder: type[JSONEncoder] | None) -> object:
        return super().adapt_json_value(_json_value(value), encoder)  # ty: ignore[unresolved-attribute] — django-stubs omits it


class DatabaseWrapper(base.DatabaseWrapper):
    ops_class = DatabaseOperations

    def __init__(self, settings_dict: dict[str, dict[str, str]], alias: str = DEFAULT_DB_ALIAS) -> None:
        super().__init__(settings_dict, alias)
        self.execute_wrappers.append(_without_nul)

    def get_connection_params(self) -> dict[str, object]:  # ty: ignore[invalid-method-override] — stubs say None
        if (name := self.settings_dict["NAME"]) is not None and not name:
            raise ControlDatabaseUnsetError
        return super().get_connection_params()  # ty: ignore[invalid-return-type] — django-stubs says None
