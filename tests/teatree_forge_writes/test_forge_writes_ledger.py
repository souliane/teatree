from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.forge_writes.request import classify
from teatree.ops.models import ForgeWrite

NOTE_ON_MR_7 = "projects/42/merge_requests/7/notes"
NOTE_ON_MR_8 = "projects/42/merge_requests/8/notes"
BY_PATH = "projects/group%2Fproject/merge_requests/7/notes"
NOTE_URL = "https://gitlab.com/group/project/-/merge_requests/7#note_9"
RUN = "run-1"


def reserve(endpoint: str = NOTE_ON_MR_7, *, per_item: int = 2, per_day: int = 100, method: str = "POST") -> ForgeWrite:
    return ForgeWrite.objects.reserve(
        classify(method, endpoint), run_id=RUN, per_item_per_hour=per_item, per_day=per_day
    )


class ReserveTests(TestCase):
    def test_a_write_under_both_caps_is_reserved_with_what_it_will_write(self) -> None:
        row = reserve()

        assert (row.status, row.kind, row.method, row.item_kind, row.item_iid, row.project_id, row.run_id) == (
            ForgeWrite.Status.RESERVED,
            "note",
            "POST",
            "mr",
            7,
            42,
            RUN,
        )

    def test_the_write_past_the_per_item_cap_is_refused_and_the_refusal_is_kept(self) -> None:
        reserve()
        reserve()

        third = reserve()

        assert third.status == ForgeWrite.Status.REFUSED
        assert "2 writes" in third.reason
        assert ForgeWrite.objects.get(pk=third.pk).status == ForgeWrite.Status.REFUSED

    def test_an_item_number_spelled_with_leading_zeros_shares_one_count(self) -> None:
        reserve(per_item=1)

        spellings = [
            reserve(f"projects/42/merge_requests/{number}/notes", per_item=1) for number in ("07", "007", "0007")
        ]

        assert [row.status for row in spellings] == [ForgeWrite.Status.REFUSED] * 3

    def test_a_project_path_spelled_in_another_case_shares_one_count(self) -> None:
        reserve(BY_PATH, per_item=1)

        assert reserve(BY_PATH.replace("group", "Group"), per_item=1).status == ForgeWrite.Status.REFUSED

    def test_another_item_has_its_own_per_item_cap(self) -> None:
        reserve()
        reserve()

        assert reserve(NOTE_ON_MR_8).status == ForgeWrite.Status.RESERVED

    def test_the_daily_cap_counts_every_item(self) -> None:
        reserve(NOTE_ON_MR_7, per_day=2)
        reserve(NOTE_ON_MR_8, per_day=2)

        third = reserve("projects/42/merge_requests/9/notes", per_day=2)

        assert third.status == ForgeWrite.Status.REFUSED
        assert "day" in third.reason

    def test_a_refused_write_does_not_count_so_one_refusal_never_extends_the_lockout(self) -> None:
        reserve(per_item=1)
        reserve(per_item=1)

        assert ForgeWrite.objects.exclude(status=ForgeWrite.Status.REFUSED).count() == 1

    def test_a_write_older_than_the_window_is_not_counted(self) -> None:
        old = reserve()
        reserve()
        ForgeWrite.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(minutes=61))

        assert reserve().status == ForgeWrite.Status.RESERVED

    def test_a_write_older_than_a_day_is_not_counted_against_the_daily_cap(self) -> None:
        old = reserve(per_day=1)
        ForgeWrite.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=25))

        assert reserve(NOTE_ON_MR_8, per_day=1).status == ForgeWrite.Status.RESERVED

    def test_a_write_with_no_item_has_only_the_daily_cap(self) -> None:
        rows = [reserve("projects/42/issues", per_item=1) for _ in range(3)]

        assert {row.status for row in rows} == {ForgeWrite.Status.RESERVED}

    def test_the_cap_counts_one_project_addressed_by_id_and_by_path(self) -> None:
        for _ in range(2):
            reserve(BY_PATH).landed(project_id=42, project_path="group/project", url=NOTE_URL)

        assert reserve(NOTE_ON_MR_7).status == ForgeWrite.Status.REFUSED


class OutcomeTests(TestCase):
    def test_landed_records_the_url_and_both_project_forms(self) -> None:
        row = reserve(BY_PATH)

        row.landed(project_id=42, project_path="group/project", url=NOTE_URL)
        row.refresh_from_db()

        assert (row.status, row.url, row.project_id, row.project_path) == (
            ForgeWrite.Status.LANDED,
            NOTE_URL,
            42,
            "group/project",
        )

    def test_failed_keeps_the_reason_and_still_counts_toward_the_cap(self) -> None:
        reserve().failed("HTTP 502")
        reserve().failed("HTTP 502")

        assert reserve().status == ForgeWrite.Status.REFUSED
