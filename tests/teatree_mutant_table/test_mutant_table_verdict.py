import pytest

from teatree.mutant_table.verdict import Listing, Reason, listings
from teatree.quality.kill_matrix import KillRow


def _row(node: str, *killed: str, survived: tuple[str, ...] = ("m9",)) -> KillRow:
    return KillRow(node, tuple(killed), survived if not killed else (), (), ())


def _unmeasured(node: str) -> KillRow:
    return KillRow(node, (), (), (), ())


def test_a_test_that_alone_kills_a_mutant_is_not_listed() -> None:
    rows = [_row("t.py::a", "m1"), _row("t.py::b", "m2")]

    assert listings(rows, ["t.py::a", "t.py::b"], justified=set()) == []


def test_two_tests_with_equal_kill_sets_are_each_pinned_by_the_other() -> None:
    rows = [_row("t.py::a", "m1", "m2"), _row("t.py::b", "m1", "m2")]

    assert listings(rows, ["t.py::a", "t.py::b"], justified=set()) == [
        Listing("t.py::a", Reason.PINNED, ("t.py::b",)),
        Listing("t.py::b", Reason.PINNED, ("t.py::a",)),
    ]


def test_a_test_is_pinned_by_the_union_of_the_others_not_by_one_of_them() -> None:
    rows = [_row("t.py::a", "m1", "m2"), _row("t.py::b", "m1"), _row("t.py::c", "m2")]

    assert listings(rows, ["t.py::a"], justified=set()) == [Listing("t.py::a", Reason.PINNED, ("t.py::b", "t.py::c"))]


def test_a_test_with_one_mutant_of_its_own_is_kept_though_it_shares_another() -> None:
    rows = [_row("t.py::a", "m1", "m2"), _row("t.py::b", "m1")]

    assert listings(rows, ["t.py::a"], justified=set()) == []


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (_row("t.py::a"), Reason.KILLS_NOTHING),
        (_unmeasured("t.py::a"), Reason.UNMEASURED),
    ],
)
def test_a_test_that_kills_nothing_or_was_never_measured_is_listed(row: KillRow, reason: Reason) -> None:
    assert listings([row], ["t.py::a"], justified=set()) == [Listing("t.py::a", reason)]


def test_an_added_test_with_no_row_is_listed() -> None:
    assert listings([_row("t.py::b", "m1")], ["t.py::a"], justified=set()) == [Listing("t.py::a", Reason.NO_ROW)]


def test_a_justified_test_is_not_listed() -> None:
    rows = [_row("t.py::a"), _row("t.py::b", "m1")]

    assert listings(rows, ["t.py::a", "t.py::b"], justified={"t.py::a"}) == []


def test_only_added_tests_are_judged_not_the_rest_of_the_pool() -> None:
    rows = [_row("t.py::old"), _row("t.py::a", "m1")]

    assert listings(rows, ["t.py::a"], justified=set()) == []


def test_an_unmeasured_other_test_pins_nothing() -> None:
    rows = [_row("t.py::a", "m1"), _unmeasured("t.py::b")]

    assert listings(rows, ["t.py::a"], justified=set()) == []


def test_a_listing_renders_its_node_reason_and_pins() -> None:
    assert Listing("t.py::a", Reason.PINNED, ("t.py::b",)).render() == (
        "t.py::a: kills only mutants other tests also kill — pinned by t.py::b"
    )
    assert Listing("t.py::a", Reason.NO_ROW).render() == "t.py::a: has no row in the mutant table"
