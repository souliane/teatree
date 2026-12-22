from django.test import TestCase

from teatree.ops.models import ForgeWrite

PROJECT = "example-group/tooling/billingapi"
MERGE_REQUEST = f"https://gitlab.com/{PROJECT}/-/merge_requests/97"


def _write(url: str, *, status: str = ForgeWrite.Status.LANDED, **fields: object) -> None:
    row = {"method": "POST", "kind": "note", "item_kind": "mr", "item_iid": 97, "project_path": PROJECT, **fields}
    ForgeWrite.objects.create(status=status, url=url, **row)


class TestTheNotesTheFactoryLandedOnAMergeRequest(TestCase):
    def landed(self, project: str = PROJECT, iid: int = 97) -> frozenset[int]:
        return ForgeWrite.objects.landed_note_ids(project_path=project, merge_request_iid=iid)

    def test_a_landed_note_and_a_landed_discussion_name_their_note_ids(self) -> None:
        _write(f"{MERGE_REQUEST}#note_5001")
        _write(f"{MERGE_REQUEST}#note_5002", kind="discussion")

        assert self.landed() == {5001, 5002}

    def test_the_project_path_matches_whatever_its_case(self) -> None:
        _write(f"{MERGE_REQUEST}#note_5003", project_path=PROJECT.upper())

        assert self.landed() == {5003}

    def test_a_write_that_did_not_land_or_carries_no_note_anchor_names_none(self) -> None:
        _write(f"{MERGE_REQUEST}#note_5004", status=ForgeWrite.Status.REFUSED)
        _write(f"{MERGE_REQUEST}#note_5005", status=ForgeWrite.Status.FAILED)
        _write(f"{MERGE_REQUEST}#note_5006", status=ForgeWrite.Status.RESERVED)
        _write(MERGE_REQUEST, kind="approve")

        assert self.landed() == frozenset()

    def test_another_merge_request_another_project_or_an_issue_is_never_named(self) -> None:
        _write(f"{MERGE_REQUEST}#note_5007", item_iid=98)
        _write(f"{MERGE_REQUEST}#note_5008", project_path="example-group/tooling/example-factory")
        _write(f"{MERGE_REQUEST}#note_5009", item_kind="issue")

        assert self.landed() == frozenset()
