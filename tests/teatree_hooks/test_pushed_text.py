from pathlib import Path

import pytest

from scripts import privacy_scan
from teatree.hooks import pushed_text
from tests._unreadable_file import skip_if_root


def test_the_push_marker_reports_the_file_that_added_it() -> None:
    marker = pushed_text.SECRET_SCAN_MARKER
    patch = f"diff --git a/example b/example\n+++ b/example\n@@ -1 +1 @@\n-old\n+++ new {marker}\n"

    assert pushed_text.marked_paths(patch) == ["example"]
    assert marker in pushed_text.marker_refusal("example")


def test_an_added_line_carrying_the_marker_names_its_file_even_when_it_starts_like_a_header() -> None:
    marker = pushed_text.SECRET_SCAN_MARKER
    hunk = f"@@ -1 +1,3 @@\n x\n+++i; // {marker}\n+++ b/elsewhere {marker}\n"
    clean = "diff --git a/b.c b/b.c\n--- a/b.c\n+++ b/b.c\n@@ -1 +1 @@\n+ok\n"
    patch = f"diff --git a/a.c b/a.c\n--- a/a.c\n+++ b/a.c\n{hunk}{clean}"

    assert pushed_text.marked_paths(patch) == ["a.c"]


@skip_if_root
@pytest.mark.parametrize("directory", [False, True])
def test_a_directory_scan_reports_a_member_it_cannot_read(tmp_path: Path, *, directory: bool) -> None:
    member = tmp_path / "member"
    if directory:
        member.mkdir()
        (member / "sample").touch()
    else:
        member.touch()
    member.chmod(0)
    try:
        assert privacy_scan.main(["--strict", str(tmp_path)]) == 2
    finally:
        member.chmod(0o700)


def test_added_text_resembling_a_header_keeps_the_source_path() -> None:
    marker = pushed_text.SECRET_SCAN_MARKER
    patch = f"+++ b/sample.py\n@@ -0,0 +1,3 @@\n+++ b/docs/example.md\n+# per review\n+{marker}\n"
    assert pushed_text.marked_paths(patch) == ["sample.py"]
    assert pushed_text.diff_findings(patch, private_destination=True) == [
        {"line": 4, "category": "code_comment_self_reference", "match": "per review"}
    ]


def test_a_non_utf8_file_has_the_same_strict_verdict_when_scanned_through_its_directory(tmp_path: Path) -> None:
    member = tmp_path / "sample"
    member.write_bytes(b"\xff Host 192.168.10.1\n")

    assert privacy_scan.main(["--strict", str(member)]) == pushed_text.PRIVACY_FINDINGS_EXIT_CODE
    assert privacy_scan.main(["--strict", str(tmp_path)]) == pushed_text.PRIVACY_FINDINGS_EXIT_CODE


def test_hunk_metadata_keeps_the_skipped_context_scoped_to_its_hunk() -> None:
    subnet = "192.168.10."
    patch = (
        f"+++ b/{subnet}1/sample.py\n"
        "@@@ -1,2 -1,2 +1,2 @@@\n"
        f"- removed {subnet}2\n"
        "\\ No newline at end of file\n"
        f"  unchanged {subnet}3\n"
        "+ # per review\n"
    )

    assert [
        (finding["line"], finding["category"])
        for finding in pushed_text.diff_findings(patch, private_destination=False)
    ] == [(1, "private_ip"), (6, "code_comment_self_reference")]
