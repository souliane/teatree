"""The admin dashboard and the terminal show the same account health and window resets."""
# test-path: cross-cutting — exercises the terminal renderer and the dashboard's account readout.

import ast
import datetime as dt
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from django.template.loader import render_to_string

from teatree.credential_config import TokenKind
from teatree.dash import settings_readouts
from teatree.token_report import TokenReport
from teatree.token_rows import (
    RESET_CELL_FORMAT,
    RowIdentity,
    TokenAccountRow,
    TokenSource,
    TokenStatus,
    blank_row,
    render_table,
)

_RESET = dt.datetime(2099, 3, 12, 14, 30, tzinfo=dt.UTC)
_WEEK = _RESET + dt.timedelta(days=3)


def _rows() -> list[TokenAccountRow]:
    identity = RowIdentity("team/ready", TokenKind.OAUTH, TokenSource.STORE)
    ready = blank_row(identity, TokenStatus.WARNING)
    waiting = replace(
        ready,
        account="team/waiting",
        status=TokenStatus.EXHAUSTED,
        next_window_reset=_RESET,
        weekly_reset=_WEEK,
        frees_up_at=_WEEK,
    )
    return [ready, waiting, replace(ready, account="team/unknown", status=TokenStatus.UNCACHED)]


def test_narrow_output_preserves_reset_times_and_the_actual_next_return() -> None:
    with patch.dict("os.environ", COLUMNS="48"):
        table = render_table(_rows(), from_cache=True)

    assert max(map(len, table.splitlines())) <= 48
    assert "1 of 3 accounts usable" in table
    assert _RESET.astimezone().strftime(RESET_CELL_FORMAT) in table
    assert _WEEK.astimezone().strftime(RESET_CELL_FORMAT) in table
    assert f"Next known return {_WEEK.astimezone().strftime(RESET_CELL_FORMAT)}" in table
    assert all(row.account in table for row in _rows())


def test_an_account_with_no_reading_has_no_promised_return() -> None:
    report = render_table([_rows()[-1]], from_cache=True)
    assert "0 of 1 account usable" in report
    assert "Return time unknown" in report


def test_settings_display_matches_the_cached_account_report() -> None:
    rows = _rows()
    with (
        patch.object(settings_readouts, "_model_rows", return_value=[]),
        patch.object(settings_readouts, "_credential_rows", return_value=[]),
        patch.object(settings_readouts, "_deployment_rows", return_value=()),
        patch.object(settings_readouts, "_self_repair_rows", return_value=()),
        patch.object(TokenReport, "__init__", autospec=True, side_effect=TokenReport.__init__) as construct,
        patch.object(TokenReport, "rows", autospec=True, return_value=rows) as read,
    ):
        html = render_to_string(
            "dash/sections/settings_readouts.html", {"readouts": settings_readouts.build_readouts_view()}
        )

    read.assert_called_once()
    assert construct.call_args.kwargs == {"from_cache": True}
    assert "1 of 3 accounts usable" in html
    assert all(row.account in html for row in rows)
    assert rows[1].col_next_window in html
    assert rows[1].col_reset in html


def test_an_unavailable_account_cache_keeps_the_other_settings_readouts() -> None:
    pin = settings_readouts.ModelPin("engine", "test-model")
    with (
        patch.object(settings_readouts, "_model_rows", return_value=[pin]),
        patch.object(settings_readouts, "_credential_rows", return_value=[]),
        patch.object(settings_readouts, "_deployment_rows", return_value=()),
        patch.object(settings_readouts, "_self_repair_rows", return_value=()),
        patch.object(TokenReport, "rows", side_effect=RuntimeError("cache unavailable")),
    ):
        view = settings_readouts.build_readouts_view()
        html = render_to_string("dash/sections/settings_readouts.html", {"readouts": view})

    assert "test-model" in html
    assert "How much of the accounts is used could not be read." in html


def test_the_reset_columns_and_availability_summary_have_one_owner() -> None:
    src = Path(__file__).resolve().parents[1] / "src/teatree"
    paths = [*src.glob("token*.py"), *src.joinpath("dash").rglob("*.py"), src / "core/management/commands/tokens.py"]
    owners: dict[str, set[Path]] = {"5h reset": set(), "accounts usable": set()}
    for path in paths:
        strings = [
            n.value
            for n in ast.walk(ast.parse(path.read_text()))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        for label, sources in owners.items():
            if any(label in value and "\n" not in value for value in strings):
                sources.add(path)
    for label, sources in owners.items():
        assert sources == {src / "token_rows.py"}, (label, sources)
