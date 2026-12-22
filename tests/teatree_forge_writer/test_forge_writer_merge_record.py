"""The writer's merge-record route: a merge a person did by hand becomes one `recorded` row, never a forge write."""

import json
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command

from teatree.forge_writer.ledger import Caller
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from tests._fake_gitlab_merge_request import HEAD
from tests._owner_verb_kit import FACTORY, OWNER, CountingForge, owner_pool, pool_secret, writer_with_owner_pool

MERGED = "feedbeef" * 5
SQUASHED = "5ca5ca5c" * 5
PERSON = "person-who-recorded"
HAND_MERGED = {"state": "merged", "merge_commit_sha": MERGED, "merger": OWNER}


def _record(socket: str, merged_sha: str = MERGED, *, project: str = FACTORY) -> bool:
    return ForgeWriterRelay(socket).record_hand_merge(
        project=project, iid=593, merged_sha=merged_sha, recorded_by=PERSON, run="hand-run"
    )


def _post_record(socket: str, body: object) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=socket), base_url="http://forge-writer") as client:
        return client.post("/v1/merge-record", content=json.dumps(body), headers={"content-type": "application/json"})


def _owner_verbs(socket: str) -> tuple[int, str]:
    out = StringIO()
    code = 0
    with patch(
        "teatree.ops.management.commands.forge_writer.ForgeWriterRelay.for_venue",
        return_value=ForgeWriterRelay(socket),
    ):
        try:
            call_command("forge_writer", "owner-verbs", stdout=out, stderr=StringIO())
        except SystemExit as stopped:
            code = int(stopped.code or 0)
    return code, out.getvalue()


def test_a_hand_merge_is_recorded_once_naming_who_merged_who_recorded_and_the_sha_and_sends_nothing_to_gitlab() -> None:
    forge = CountingForge(**HAND_MERGED)
    with writer_with_owner_pool(forge) as (socket, seen):
        first, again = _record(socket), _record(socket)
        code, report = _owner_verbs(socket)

    (row,) = seen.recorded
    written_as = json.loads(row.written_as)
    assert (first, again) == (True, False)
    assert (row.kind, row.status, row.project, row.item, row.head_sha, row.origin) == (
        "merge",
        "recorded",
        FACTORY,
        "merge_requests/593",
        HEAD,
        "hand_session",
    )
    assert (written_as["account"], written_as["recorded_by"], written_as["merged_sha"]) == (OWNER, PERSON, MERGED)
    assert forge.writes == []
    assert code == 0
    assert report.splitlines()[0].startswith("PASS\tmerge\trecorded")
    assert f"recorded by {PERSON}" in report


def test_a_squash_commit_sha_is_recorded_as_the_merge_sha() -> None:
    forge = CountingForge(state="merged", squash_commit_sha=SQUASHED, merger=OWNER)
    with writer_with_owner_pool(forge) as (socket, seen):
        assert _record(socket, SQUASHED) is True

    assert json.loads(seen.recorded[0].written_as)["merged_sha"] == SQUASHED


def test_a_merge_the_writer_itself_sent_is_not_recorded_again() -> None:
    forge = CountingForge(**HAND_MERGED)
    with writer_with_owner_pool(forge) as (socket, seen):
        reservation = seen.ledger.reserve(
            project=FACTORY, item="merge_requests/593", kind="merge", caller=Caller("run-1"), limits=WriteLimits()
        )
        seen.ledger.land(reservation.row_id, "https://gitlab.com/x")
        recorded = _record(socket)

    assert recorded is False
    assert [row.status for row in seen.recorded] == ["landed"]


REFUSED = {
    "the merge request is still open": (dict(HAND_MERGED, state="opened"), {}, "is not merged"),
    "the sha is not a sha the merge landed": (
        {},
        {"merged_sha": "e" * 40},
        "is not the sha the merge request merged at",
    ),
    "the owner pool does not list the project": ({}, {"project": "example-group/example-product"}, "does not list"),
    "the project is no GitLab project path": ({}, {"project": "no-namespace"}, "not a canonical GitLab project path"),
    "the forge names no account that merged it": (dict(HAND_MERGED, merger=""), {}, "names no account that merged"),
}


@pytest.mark.parametrize(("arranged", "asked", "reason"), REFUSED.values(), ids=REFUSED)
def test_a_record_the_forge_does_not_bear_out_is_refused_and_leaves_no_row(
    arranged: dict[str, object], asked: dict[str, str], reason: str
) -> None:
    forge = CountingForge(**(HAND_MERGED | arranged))
    with (
        writer_with_owner_pool(forge, owner_pool(pool_secret(projects=[FACTORY]))) as (socket, seen),
        pytest.raises(ForgeWriterRefusedError, match=reason),
    ):
        _record(socket, **asked)

    assert seen.recorded == []
    assert forge.writes == []


def test_a_forge_that_cannot_be_read_is_refused_and_leaves_no_row() -> None:
    forge = CountingForge(**HAND_MERGED, unreadable=("/merge_requests/593",))
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        pytest.raises(ForgeWriterRefusedError, match="could not be read"),
    ):
        _record(socket)

    assert seen.recorded == []


@pytest.mark.parametrize(
    "body",
    [
        {"project": FACTORY, "iid": 593, "merged_sha": "abc123", "recorded_by": PERSON},
        {"project": FACTORY, "iid": 593, "merged_sha": MERGED, "recorded_by": " "},
        {"project": FACTORY, "iid": "593", "merged_sha": MERGED, "recorded_by": PERSON},
    ],
    ids=["an abbreviated sha", "nobody recorded it", "an iid that is not a number"],
)
def test_a_malformed_record_is_a_bad_request(body: dict[str, object]) -> None:
    with writer_with_owner_pool(CountingForge(**HAND_MERGED)) as (socket, seen):
        response = _post_record(socket, body)

    assert response.status_code == 400
    assert seen.recorded == []


def test_a_recorded_row_counts_against_neither_cap() -> None:
    forge = CountingForge(**HAND_MERGED)
    capped = WriteLimits(per_item_per_hour=1, per_day=1)
    with writer_with_owner_pool(forge, limits=capped) as (socket, seen):
        _record(socket)
        reservation = seen.ledger.reserve(
            project=FACTORY, item="merge_requests/593", kind="note", caller=Caller("run-2"), limits=capped
        )

    assert reservation.refusal == ""
