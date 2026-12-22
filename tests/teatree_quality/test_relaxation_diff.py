from teatree.quality.relaxation_diff import parse_diff


class TestParseDiff:
    def test_body_line_before_any_file_header_is_dropped(self) -> None:
        # A `+`/`-` body line preceding the first `+++ b/` header has no owning
        # file — it must be dropped, not attributed to the next file's block.
        diff = (
            "+orphan body line with no preceding file header\n"
            + "--- a/src/teatree/m.py\n+++ b/src/teatree/m.py\n@@ -1,1 +1,1 @@\n+    x = 1\n"
        )
        result = parse_diff(diff)
        assert [fd.path for fd in result] == ["src/teatree/m.py"]
        assert result[0].added == ["    x = 1"]

    def test_removed_line_followed_by_context_line(self) -> None:
        # A context (unchanged) line — leading space, neither `+` nor `-` — is
        # collected into neither the added nor the removed set.
        diff = (
            "diff --git a/src/teatree/m.py b/src/teatree/m.py\n"
            "--- a/src/teatree/m.py\n"
            "+++ b/src/teatree/m.py\n"
            "@@ -1,2 +1,1 @@\n"
            "-old = 1\n"
            " kept = 2\n"
        )
        result = parse_diff(diff)
        assert result[0].removed == ["old = 1"]
        assert result[0].added == []

    def test_deleted_file_removed_lines_do_not_bleed_into_previous_file(self) -> None:
        # A `+++ /dev/null` header (a deleted file) resets the accumulator, so the
        # deleted file's `-` lines are NOT appended to the previous file's removed set.
        diff = (
            "diff --git a/keep.py b/keep.py\n"
            "--- a/keep.py\n"
            "+++ b/keep.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-old_keep = 1\n"
            "+new_keep = 1\n"
            "diff --git a/gone.py b/gone.py\n"
            "deleted file mode 100644\n"
            "--- a/gone.py\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-gone_1 = 1\n"
            "-gone_2 = 2\n"
        )
        result = parse_diff(diff)
        keep = next(fd for fd in result if fd.path == "keep.py")
        assert keep.removed == ["old_keep = 1"]  # NOT polluted by gone.py's removed lines
        assert keep.added == ["new_keep = 1"]
        assert all(fd.path != "gone.py" for fd in result)  # the deleted file yields no FileDiff

    def test_each_added_line_records_the_config_list_it_sits_inside(self) -> None:
        diff = (
            "--- a/tach.toml\n"
            "+++ b/tach.toml\n"
            "@@ -1,3 +1,6 @@ exclude = [\n"
            '+  "**/new",\n'
            " ]\n"
            '+root_module = "forbid"\n'
            "+omit = [\n"
            '+  "a.py",\n'
        )
        [fd] = parse_diff(diff)
        assert fd.added_list_key == ["exclude", "", "", "omit"]
