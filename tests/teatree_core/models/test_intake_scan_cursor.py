"""The intake resume point and pass-health ledger."""

from django.test import TestCase

from teatree.core.models import IntakeScanCursor

OVERLAY = "acme"
ISSUE = "https://github.com/souliane/teatree/issues/4466"


class IntakeScanCursorTests(TestCase):
    def test_no_row_resumes_at_the_oldest_candidate(self) -> None:
        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ""
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset()

    def test_an_unfinished_cycle_remembers_each_batch_of_examined_issues(self) -> None:
        batch = (ISSUE, f"{ISSUE}1")
        IntakeScanCursor.objects.record_batch(OVERLAY, examined_issue_urls=batch, complete=False)
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=f"{ISSUE}2", complete=False)

        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset((*batch, f"{ISSUE}2"))
        assert IntakeScanCursor.objects.examined_urls("other") == frozenset()

    def test_a_completed_cycle_clears_its_history_before_the_next_cycle(self) -> None:
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=False)

        cursor = IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=f"{ISSUE}1", complete=True)

        assert cursor.examined_issue_urls == []
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset()
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=f"{ISSUE}2", complete=False)
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset({f"{ISSUE}2"})

    def test_a_legacy_cursor_without_cycle_history_keeps_its_last_examined_issue(self) -> None:
        IntakeScanCursor.objects.create(overlay=OVERLAY, last_issue_url=ISSUE, consecutive_incomplete_passes=1)

        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset({ISSUE})
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=f"{ISSUE}1", complete=False)
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset({ISSUE, f"{ISSUE}1"})

    def test_a_recorded_pass_supplies_the_resume_point(self) -> None:
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=False)

        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ISSUE

    def test_each_overlay_keeps_its_own_resume_point(self) -> None:
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=True)

        assert IntakeScanCursor.objects.resume_after("other") == ""

    def test_an_incomplete_pass_stamps_its_moment(self) -> None:
        row = IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=False)

        assert row.last_incomplete_at is not None
        assert row.last_complete_at is None

    def test_a_complete_pass_stamps_its_moment(self) -> None:
        row = IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=True)

        assert row.last_complete_at is not None

    def test_stalled_reads_nothing_below_the_threshold(self) -> None:
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=False)

        assert not list(IntakeScanCursor.objects.stalled(threshold=2))

    def test_stalled_reads_the_overlay_at_the_threshold(self) -> None:
        for _ in range(2):
            IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=False)

        assert [row.overlay for row in IntakeScanCursor.objects.stalled(threshold=2)] == [OVERLAY]

    def test_str_names_the_overlay_and_the_resume_point(self) -> None:
        row = IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=True)

        assert str(row) == f"{OVERLAY} @ {ISSUE}"

    def test_str_of_a_global_row_at_the_start(self) -> None:
        row = IntakeScanCursor.objects.record_pass("", last_issue_url="", complete=True)

        assert str(row) == "(global) @ (start)"


class IntakeScanCursorPassTests(TestCase):
    def test_a_begun_pass_counts_once_however_many_checkpoints_follow(self) -> None:
        IntakeScanCursor.objects.begin_pass(OVERLAY)
        for index in range(5):
            IntakeScanCursor.objects.checkpoint(
                OVERLAY, examined_issue_urls=(f"{ISSUE}{index}",), last_issue_created_at=None
            )

        row = IntakeScanCursor.objects.get(overlay=OVERLAY)

        assert row.consecutive_incomplete_passes == 1
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == {f"{ISSUE}{index}" for index in range(5)}
        assert IntakeScanCursor.objects.resume_after(OVERLAY) == f"{ISSUE}4"

    def test_a_pass_cut_before_it_finished_still_counts_toward_the_stall_alarm(self) -> None:
        for _ in range(3):
            IntakeScanCursor.objects.begin_pass(OVERLAY)

        assert [row.overlay for row in IntakeScanCursor.objects.stalled()] == [OVERLAY]

    def test_a_new_cycle_does_not_inherit_the_last_issue_of_the_finished_one(self) -> None:
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=ISSUE, complete=True)

        IntakeScanCursor.objects.begin_pass(OVERLAY)

        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset()
        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ""

    def test_completion_after_checkpoints_clears_them(self) -> None:
        IntakeScanCursor.objects.begin_pass(OVERLAY)
        IntakeScanCursor.objects.checkpoint(OVERLAY, examined_issue_urls=(ISSUE,), last_issue_created_at=None)

        IntakeScanCursor.objects.record_batch(OVERLAY, examined_issue_urls=(ISSUE,), complete=True)

        assert IntakeScanCursor.objects.get(overlay=OVERLAY).consecutive_incomplete_passes == 0
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == frozenset()
