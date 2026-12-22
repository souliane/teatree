"""Inside the writer, a kind its route table gains later is refused on a ruled repository by default."""

from unittest.mock import patch

import pytest

from teatree.forge_writer.policy import Admitted
from teatree.forge_writer.tokens import BotTokenStore
from tests._forge_writer_kit import raw_write, token_store_learns, writer_on_socket

PRODUCT = "example-group/example-product"
MERGE = "projects/example-group%2Fexample-product/merge_requests/7/merge"
NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _store() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: "product-write-canary", api="https://gitlab.com/api/v4")


def _admitting(kind: str, project_ref: str) -> Admitted:
    return Admitted(kind=kind, project_ref=project_ref, item="merge_requests/7")


class TestTheWriterAsksTheRules:
    def test_a_pipeline_cancel_the_route_table_were_to_admit_is_refused_by_name_sent_nowhere_and_recorded(self) -> None:
        admitting = _admitting("pipeline_cancel", "example-group%2Fexample-product")
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            patch("teatree.forge_writer.views.admit", return_value=admitting),
        ):
            answer = raw_write(path, {"method": "PUT", "endpoint": MERGE, "payload": {}})

        assert answer.status_code == 403
        assert f"write_repository is refused on {PRODUCT}" in answer.json()["refused"]
        assert seen.gitlab == []
        assert [(entry.kind, entry.status) for entry in seen.recorded] == [("pipeline_cancel", "refused")]

    def test_the_same_kind_on_a_repository_the_rules_do_not_name_is_left_to_the_token_check(self) -> None:
        admitting = _admitting("pipeline_cancel", "example-group%2Ftooling%2Fexample-factory")
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            patch("teatree.forge_writer.views.admit", return_value=admitting),
        ):
            answer = raw_write(path, {"method": "PUT", "endpoint": MERGE, "payload": {}})

        assert "is refused on" not in answer.json()["refused"]
        assert seen.gitlab == []

    def test_a_comment_on_a_ruled_repository_still_lands(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            answer = raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": {"body": "fine"}})

        assert answer.status_code == 200
        assert [entry.status for entry in seen.recorded] == ["landed"]
