from collections import Counter

from teatree.quality.config_entry_moves import Entry, entries, moved

_WIDE = Entry("ignore", "src/a.py", frozenset({"E501", "F401"}))
_NARROW = Entry("ignore", "src/a.py", frozenset({"E501"}))


def test_a_per_file_ignores_line_names_its_glob_and_codes() -> None:
    assert entries('per-file-ignores."src/a.py" = ["E501", "F401"]') == [_WIDE]


def test_an_omit_line_names_each_glob() -> None:
    assert entries('omit = ["src/gen/*", "src/x.py"]') == [
        Entry("omit", "src/gen/*", frozenset()),
        Entry("omit", "src/x.py", frozenset()),
    ]


def test_a_comment_names_nothing() -> None:
    assert entries('# per-file-ignores."src/a.py" = ["E501"]') == []


def test_each_added_entry_takes_the_narrowest_removal_that_covers_it() -> None:
    removed = Counter([_WIDE, _NARROW])

    assert moved('per-file-ignores."src/a.py" = ["E501"]', "pyproject.toml", removed) == [_NARROW]
    assert moved('per-file-ignores."src/a.py" = ["E501", "F401"]', "pyproject.toml", removed) == [_WIDE]


def test_a_removal_is_left_for_the_caller_to_consume() -> None:
    removed = Counter([_NARROW])

    assert moved('per-file-ignores."src/a.py" = ["E501"]', "pyproject.toml", removed) == [_NARROW]
    assert removed == Counter([_NARROW])


def test_one_removal_covers_one_added_entry_even_within_one_line() -> None:
    removed = Counter([Entry("omit", "src/gen/*", frozenset())])

    assert moved('omit = ["src/gen/*", "src/gen/*"]', "pyproject.toml", removed) is None


def test_a_rule_code_the_removed_entry_did_not_carry_is_not_a_move() -> None:
    assert moved('per-file-ignores."src/a.py" = ["E501", "S101"]', "pyproject.toml", Counter([_WIDE])) is None


def test_the_glob_is_read_relative_to_the_config_directory() -> None:
    generated = Entry("omit", "sub/gen/*", frozenset())

    assert moved('omit = ["gen/*"]', "sub/pyproject.toml", Counter([generated])) == [generated]
