"""A database read is served at once on an admin's run only as one plain statement: a SELECT, or `.dump` alone."""

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_capabilities import CREDENTIAL_USE
from teatree.agents.coordinator_classify import classify_admin_call
from teatree.agents.credential_verdict import credential_danger

HOSTILE = [
    'sqlite3 shop.sqlite3 ".dump\n.shell id"',
    'sqlite3 shop.sqlite3 ".dump\r.shell id"',
    'sqlite3 shop.sqlite3 ".dump orders\n.shell id"',
    'sqlite3 shop.sqlite3 "select 1;\n.shell id"',
    'sqlite3 shop.sqlite3 "select 1\n.shell id"',
    'sqlite3 shop.sqlite3 "select 1; select 2"',
    'sqlite3 shop.sqlite3 .dump ".shell id"',
    'sqlite3 shop.sqlite3 "select 1" ".shell id"',
    'sqlite3 shop.sqlite3 ".shell id"',
    'sqlite3 shop.sqlite3 ".dump orders"',
    'psql "$SHOP_DB_URL" -c "SELECT 1; SELECT 2"',
    'psql "$SHOP_DB_URL" -c "SELECT 1 \\g /tmp/copy"',
    'psql "$SHOP_DB_URL" -c "SELECT 1\n\\! id"',
    'psql "$SHOP_DB_URL" -c "SELECT 1" -c "SELECT 2"',
]

EVERYDAY = [
    'sqlite3 shop.sqlite3 "SELECT id, total FROM orders"',
    "sqlite3 shop.sqlite3 'select count(*) from orders;'",
    "sqlite3 -readonly -header shop.sqlite3 'SELECT sku FROM cart_item WHERE qty > 1'",
    "sqlite3 shop.sqlite3 .dump",
    "sqlite3 shop.sqlite3 ' .dump '",
    'psql "$SHOP_DB_URL" -At -c "SELECT count(*) FROM orders"',
    'psql "$SHOP_DB_URL" --csv --command="select sku from cart_item;"',
]


def _served_on_an_admins_run(command: str) -> bool:
    crossing = classify_admin_call("Bash", {"command": command}, CLAUDE_VOCABULARY)
    return crossing is not None and crossing.danger is CREDENTIAL_USE


@pytest.mark.parametrize("command", HOSTILE)
def test_more_than_one_plain_statement_is_not_served_as_a_read(command: str) -> None:
    assert credential_danger(command) is not CREDENTIAL_USE
    assert not _served_on_an_admins_run(command)


@pytest.mark.parametrize("command", EVERYDAY)
def test_one_plain_statement_is_served_as_a_read(command: str) -> None:
    assert credential_danger(command) is CREDENTIAL_USE


@pytest.mark.parametrize("command", [c for c in EVERYDAY if c.startswith("sqlite3")])
def test_a_database_file_read_in_one_statement_is_served_on_an_admins_run(command: str) -> None:
    assert _served_on_an_admins_run(command)
