"""The typed field readers of one ``repos`` row entry; standard library only, like the row's reader.

Each reader names the entry and the key it refuses, so a row with one bad value is an error a person can fix.
"""

import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from types import MappingProxyType

_URL_VARIABLE = re.compile(r"[A-Z][A-Z0-9_]*_URL")


class DeclaredReposError(ValueError):
    """The ``repos`` row holds an entry no reader could use; the message names it."""


def text(entry: Mapping[str, object], key: str, where: str, *, required: bool = True) -> str:
    value = entry.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        msg = f"{where}: {key} must be a non-empty text"
        raise DeclaredReposError(msg)
    return value.strip()


def flag(entry: Mapping[str, object], key: str, where: str) -> bool:
    value = entry.get(key, False)
    if not isinstance(value, bool):
        msg = f"{where}: {key} must be true or false"
        raise DeclaredReposError(msg)
    return value


def texts(entry: Mapping[str, object], key: str, where: str) -> tuple[str, ...]:
    value = entry.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        msg = f"{where}: {key} must be a list of texts"
        raise DeclaredReposError(msg)
    return tuple(item.strip() for item in value)


def string_map(entry: Mapping[str, object], key: str, where: str) -> Mapping[str, str]:
    value = entry.get(key, {})
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        msg = f"{where}: {key} must be a table of texts"
        raise DeclaredReposError(msg)
    return MappingProxyType(dict(value))


def issue_numbers(entry: Mapping[str, object], where: str) -> tuple[int, ...]:
    value = entry.get("closed_exempt_issues", [])
    if not isinstance(value, list) or not all(isinstance(item, int) and not isinstance(item, bool) for item in value):
        msg = f"{where}: closed_exempt_issues must be a list of issue numbers"
        raise DeclaredReposError(msg)
    return tuple(value)


def checkout_glob(entry: Mapping[str, object], key: str, where: str) -> str:
    value = text(entry, key, where, required=False)
    if value and (PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts):
        msg = f"{where}: {key} {value!r} is not a pattern under the checkout"
        raise DeclaredReposError(msg)
    return value


def url_variable(entry: Mapping[str, object], key: str, where: str) -> str:
    value = text(entry, key, where, required=False)
    if value and not _URL_VARIABLE.fullmatch(value):
        msg = f"{where}: {key} {value!r} is not the name of an environment variable that ends in _URL"
        raise DeclaredReposError(msg)
    return value


def choice(value: str, allowed: frozenset[str], key: str, where: str) -> str:
    if value not in allowed:
        msg = f"{where}: {key} {value!r} is not one of {', '.join(sorted(allowed))}"
        raise DeclaredReposError(msg)
    return value


def rule_tables(entry: Mapping[str, object], where: str) -> tuple[Mapping[str, object], ...] | None:
    """The declared merge rules as given, ``None`` when the key is absent; their kinds are judged by the merge gate."""
    if "merge_rules" not in entry:
        return None
    value = entry["merge_rules"]
    if not isinstance(value, list) or not all(
        isinstance(rule, dict) and isinstance(rule.get("kind"), str) for rule in value
    ):
        msg = f"{where}: merge_rules must be a list of tables, each naming its kind"
        raise DeclaredReposError(msg)
    return tuple(MappingProxyType(dict(rule)) for rule in value)
