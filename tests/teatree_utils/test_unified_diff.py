from teatree.utils.unified_diff import added_lines


def test_added_lines_carry_their_new_file_numbers_across_hunks() -> None:
    diff = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,3 @@\n keep\n-gone\n+new one\n+new two\n@@ -20,1 +21,2 @@\n ctx\n+late\n"

    assert added_lines(diff) == {2: "new one", 3: "new two", 22: "late"}


def test_lines_before_the_first_hunk_are_not_added_lines() -> None:
    assert added_lines("+orphan\n") == {}


def test_old_file_without_a_final_newline_leaves_the_new_line_number_intact() -> None:
    diff = "@@ -1 +1,2 @@\n-old\n\\ No newline at end of file\n+replacement\n+last\n"
    assert added_lines(diff) == {1: "replacement", 2: "last"}


def test_unicode_line_separator_inside_source_is_part_of_one_git_line() -> None:
    diff = '@@ -0,0 +1,2 @@\n+label = "before\u2028after"\n+print(label)\n'
    assert added_lines(diff) == {1: 'label = "before\u2028after"', 2: "print(label)"}
