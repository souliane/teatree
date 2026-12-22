"""The privileged git reads the row with its own settings only; any failure to read is an unreadable answer."""

from unittest.mock import patch

import pytest

from teatree.agent_sandbox import declared_repos_read
from teatree.agent_sandbox.declared_repos_read import read_declarations
from teatree.config.control_database import URL_SETTING
from teatree.utils.git_containment.process import Done
from tests._control_store import ControlStore
from tests._declared_repos import RULED_ACTIONS, entry, row_of


def test_settings_that_name_no_control_database_are_unreadable() -> None:
    read = read_declarations({"HOME": "/nonexistent"})

    assert (read.value, read.readable) == (None, False)
    assert read.reason == "the settings name no control database"


def test_a_control_database_that_does_not_answer_is_unreadable() -> None:
    """A real child run: the reader under the full interpreter, against a port nothing listens on."""
    read = read_declarations({"HOME": "/nonexistent", URL_SETTING: "postgresql://nobody@127.0.0.1:1/control"})

    assert (read.value, read.readable) == (None, False)
    assert read.reason == "the control database did not answer"


def test_the_stored_row_is_read_through_the_child(control_store: ControlStore) -> None:
    """A real child run against a real control database: the row it prints is the row stored."""
    row = row_of(
        entry("example-product", "example-group/example-product", product_workflow=True, actions=list(RULED_ACTIONS))
    )
    control_store.set_setting("repos", row)

    read = read_declarations({"HOME": "/nonexistent", URL_SETTING: control_store.url})

    assert (read.readable, read.value) == (True, row)


CONNECTION = b"postgresql://reader:s3cret@db.example.test:5432/control"


@pytest.mark.parametrize(
    ("done", "reason"),
    [
        (Done(3, b"", b"could not reach " + CONNECTION + b"\n"), "the control database did not answer"),
        (
            Done(1, b"", b"Traceback (most recent call last):\n  ...\nModuleNotFoundError: No module named 'x'\n\n"),
            "the reader exited with status 1 (ModuleNotFoundError)",
        ),
        (
            Done(1, b"", b"psycopg.OperationalError: connection to " + CONNECTION + b" failed\n"),
            "the reader exited with status 1 (OperationalError)",
        ),
        (Done(1, b"", b"connecting to " + CONNECTION + b"\n"), "the reader exited with status 1"),
        (Done(0, b"not a row " + CONNECTION, b""), "the stored row is not valid"),
    ],
    ids=["no-answer", "raised", "raised-naming-the-database", "plain-text", "not-a-row"],
)
def test_an_unreadable_answer_gives_a_fixed_reason_and_never_the_child_s_own_text(done: Done, reason: str) -> None:
    with patch.object(declared_repos_read, "_run", return_value=done):
        read = read_declarations({"HOME": "/nonexistent", URL_SETTING: "postgresql://nobody@127.0.0.1:1/control"})

    assert (read.readable, read.reason) == (False, reason)
    assert "s3cret" not in read.reason
    assert "db.example.test" not in read.reason
