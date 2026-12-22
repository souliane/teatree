"""The one headroom-ranking implementation (``teatree.account_headroom``).

A Django-free foundation leaf, so the live routing selector, the CI switcher and the
eval selector can all reach it. These tests pin the two scores, the reset projection,
and the ``order`` tie-break that lets ONE sort key serve all three callers.
"""

import datetime as dt
from collections.abc import Sequence

import pytest

from teatree.account_headroom import (
    MIN_WEEK_LEFT,
    SWITCH_MARGIN,
    AccountHeadroom,
    AccountReading,
    WindowReserve,
    choose,
    headroom_at,
    rank,
)
from tests._login_table import AT, LOGINS, Login

ONE_HOUR = dt.timedelta(hours=1)


def _row(login: Login, *, order: int = 0, at: dt.datetime = AT) -> AccountHeadroom:
    reading = AccountReading(
        login.organization, login.utilization_5h, login.reset_5h, login.utilization_7d, login.reset_7d
    )
    return AccountHeadroom.at(login.name, order, reading, at)


def _entry(account: str, *, h5: float = 1.0, h7: float, order: int = 0, organization: str = "") -> AccountHeadroom:
    return AccountHeadroom(account, order, headroom_5h=h5, headroom_7d=h7, organization=organization)


def _names(entries: Sequence[AccountHeadroom]) -> list[str]:
    return [entry.account for entry in entries]


class TestRanking:
    def test_a_strained_login_goes_behind_one_with_room_however_soon_its_week_resets(self) -> None:
        almost_spent = Login("D2", 0.0, "allowed", None, 0.97, AT + 2 * ONE_HOUR)

        assert _names(rank([_row(almost_spent), _row(LOGINS["B"], order=1), _row(LOGINS["A"], order=2)])) == [
            "A",
            "B",
            "D2",
        ]

    def test_a_nearly_spent_five_hour_window_goes_behind_a_balanced_login(self) -> None:
        five_hour_spent = _entry("a", h5=0.02, h7=0.90)
        balanced = _entry("b", h5=0.40, h7=0.40)

        assert _names(rank([five_hour_spent, balanced])) == ["b", "a"]

    def test_an_unknown_organisation_never_collapses_two_logins(self) -> None:
        assert len(rank([_entry("a", h7=0.5), _entry("b", h7=0.5)])) == 2

    def test_order_breaks_a_tie_before_the_account_name(self) -> None:
        late_but_first = _entry("z", h7=0.5, order=0)
        early_but_second = _entry("a", h7=0.5, order=1)

        assert _names(rank([early_but_second, late_but_first])) == ["z", "a"]

    def test_a_uniform_order_reduces_the_key_to_pace_then_account_name(self) -> None:
        assert _names(rank([_entry("b", h7=0.5), _entry("a", h7=0.5)])) == ["a", "b"]


class TestWeekLeft:
    def test_an_unknown_weekly_reset_counts_a_full_week(self) -> None:
        assert AccountHeadroom.at("a", 0, AccountReading("", 0.1, None, 0.1, None), AT).week_left == pytest.approx(1.0)

    def test_a_reset_minutes_away_is_clamped_to_an_hour(self) -> None:
        reading = AccountReading("", 0.1, None, 0.9, AT + dt.timedelta(minutes=5))

        assert AccountHeadroom.at("a", 0, reading, AT).week_left == pytest.approx(MIN_WEEK_LEFT)

    def test_a_reset_that_has_passed_reads_a_fresh_week(self) -> None:
        reading = AccountReading("", 0.1, None, 0.9, AT - ONE_HOUR)
        row = AccountHeadroom.at("a", 0, reading, AT)

        assert (row.week_left, row.headroom_7d, row.strained) == (pytest.approx(1.0), pytest.approx(1.0), False)


class TestSwitchMargin:
    _BEST_H7 = 0.50

    def _pick_with_h7(self, current_h7: float) -> str | None:
        best = _entry("best", h7=self._BEST_H7, order=0)
        current = _entry("current", h7=current_h7, order=1)
        chosen = choose([best, current], "current")
        return chosen.account if chosen else None

    def test_the_pick_holds_when_the_best_is_ahead_by_less_than_the_margin(self) -> None:
        assert self._pick_with_h7(self._BEST_H7 - SWITCH_MARGIN + 0.01) == "current"

    def test_the_pick_moves_when_the_best_is_ahead_by_more_than_the_margin(self) -> None:
        assert self._pick_with_h7(self._BEST_H7 - SWITCH_MARGIN - 0.01) == "best"

    def test_a_strained_pick_moves_to_an_unstrained_login_however_close(self) -> None:
        strained = _entry("current", h5=0.10, h7=0.50, order=1)

        chosen = choose([_entry("best", h7=0.55, order=0), strained], "current")

        assert chosen is not None
        assert chosen.account == "best"

    def test_a_pick_on_the_other_entry_of_the_best_organisation_holds(self) -> None:
        best = _entry("env", h7=0.9, order=0, organization="org-o")
        current = _entry("stored", h7=0.1, order=1, organization="org-o")

        chosen = choose([best, current], "stored")

        assert chosen is not None
        assert chosen.account == "stored"

    def test_a_pick_that_is_not_among_the_entries_gives_the_best(self) -> None:
        chosen = choose([_entry("a", h7=0.2), _entry("b", h7=0.6)], "gone")

        assert chosen is not None
        assert chosen.account == "b"

    def test_no_entries_choose_nothing(self) -> None:
        assert choose([], "a") is None


class TestHeadroomAt:
    def test_a_window_resetting_before_the_instant_reads_fully_free(self) -> None:
        headroom, resets = headroom_at(0.87, AT - dt.timedelta(minutes=1), AT)

        assert headroom == pytest.approx(1.0)
        assert resets is True

    def test_an_unreported_window_reads_fully_free_without_a_reset(self) -> None:
        assert headroom_at(None, None, AT) == (1.0, False)

    def test_a_window_resetting_after_the_instant_is_scored_on_its_utilization(self) -> None:
        assert headroom_at(0.60, AT + ONE_HOUR, AT) == (pytest.approx(0.40), False)


class TestWindowReserveConfiguration:
    def test_environment_overrides_both_window_floors(self) -> None:
        reserve = WindowReserve.from_environment({"EVAL_RESERVE_5H_FREE": "0.55", "EVAL_RESERVE_7D_FREE": "0.45"})

        assert (reserve.min_5h_free, reserve.min_7d_free) == (0.55, 0.45)

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("invalid", "could not convert"),
            ("-0.1", "fractions must"),
            ("1.1", "fractions must"),
        ],
    )
    def test_invalid_environment_reserve_fails_loud(self, value: str, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            WindowReserve.from_environment({"EVAL_RESERVE_5H_FREE": value})
