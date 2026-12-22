from teatree.agents.bounded_lines import bounded_head_tail


def test_lines_within_the_budget_are_kept_whole() -> None:
    assert bounded_head_tail(["a", "b"], max_bytes=100, pointer="`x`") == ["a", "b"]


def test_an_over_budget_list_keeps_both_ends_and_marks_the_middle() -> None:
    entries = [f"line {index}" for index in range(20)]

    kept = bounded_head_tail(entries, max_bytes=40, pointer="`t3 show`")

    assert kept[0] == "line 0"
    assert kept[-1] == "line 19"
    assert any(line.startswith("[…truncated") and "`t3 show`" in line for line in kept)
