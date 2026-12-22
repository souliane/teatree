"""`forge_writer owner-verbs`: PASS only when the writer's own log names who, what and the head of each approve and merge."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.forge_writer.ledger import Caller
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.owner_request import Verb
from teatree.forge_writer.relay import ForgeWriterRelay
from tests._fake_gitlab_merge_request import HEAD
from tests._forge_writer_kit import Seen
from tests._owner_verb_kit import FACTORY, OWNER, CountingForge, post_verb, request, writer_with_owner_pool

MISSING_SOCKET = "/nonexistent/forge-writer.sock"


def _owner_verbs(relay: ForgeWriterRelay | None) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    code = 0
    with patch("teatree.ops.management.commands.forge_writer.ForgeWriterRelay.for_venue", return_value=relay):
        try:
            call_command("forge_writer", "owner-verbs", stdout=out, stderr=err)
        except SystemExit as stopped:
            code = int(stopped.code or 0)
    return code, out.getvalue(), err.getvalue()


def _unstamped_landed_merge(seen: Seen) -> None:
    reservation = seen.ledger.reserve(
        project=FACTORY, item="merge_requests/7", kind="merge", caller=Caller("run-old"), limits=WriteLimits()
    )
    seen.ledger.land(reservation.row_id, "https://gitlab.com/x")


def test_an_approve_and_a_merge_the_writer_sent_are_each_a_pass_naming_the_item_the_head_the_owner_and_the_run() -> (
    None
):
    with writer_with_owner_pool(CountingForge()) as (socket, _seen):
        for verb in (Verb.APPROVE, Verb.MERGE):
            post_verb(socket, verb, request(verb).as_body())
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    lines = out.splitlines()
    assert code == 0
    assert [line.split("\t")[:3] for line in lines[:2]] == [["PASS", "approve", "landed"], ["PASS", "merge", "landed"]]
    assert all(f"{FACTORY} merge_requests/593" in line and HEAD[:12] in line for line in lines[:2])
    assert all(f"as {OWNER}" in line and "run test-run" in line for line in lines[:2])
    assert lines[-1].startswith("PASS 2 ")


def test_a_refusal_before_any_identity_was_found_is_still_a_pass_when_it_names_the_head_and_the_run() -> None:
    forge = CountingForge(head="f" * 40, pipeline_sha="f" * 40)
    with writer_with_owner_pool(forge) as (socket, _seen):
        post_verb(socket, Verb.APPROVE, request(Verb.APPROVE).as_body())
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    assert code == 0
    assert out.splitlines()[0].split("\t")[:3] == ["PASS", "approve", "refused"]


def test_a_log_holding_no_approve_or_merge_is_a_gap_and_never_a_pass() -> None:
    with writer_with_owner_pool(CountingForge()) as (socket, _seen):
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    assert code == 1
    assert out.startswith("GAP")
    assert "PASS" not in out


def test_a_landed_row_that_names_no_head_and_no_identity_is_a_gap_that_says_what_it_lacks() -> None:
    with writer_with_owner_pool(CountingForge()) as (socket, seen):
        _unstamped_landed_merge(seen)
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    row, summary = out.splitlines()
    assert code == 1
    assert row.split("\t")[:3] == ["GAP", "merge", "landed"]
    assert "lacks head, identity" in row
    assert summary.startswith("GAP 1 ")


@pytest.mark.parametrize("state", ["reserved", "unconfirmed", "failed", "landed"])
def test_a_row_with_a_head_and_a_run_but_no_identity_is_a_gap_in_every_state_that_may_stand_for_a_write(
    state: str,
) -> None:
    with writer_with_owner_pool(CountingForge()) as (socket, seen):
        reservation = seen.ledger.reserve(
            project=FACTORY,
            item="merge_requests/7",
            kind="approve",
            caller=Caller("run-7", head_sha=HEAD),
            limits=WriteLimits(),
        )
        close = {
            "unconfirmed": seen.ledger.unconfirm,
            "failed": seen.ledger.fail,
            "landed": lambda row_id, reason: seen.ledger.land(row_id, "https://gitlab.com/x", reason=reason),
        }.get(state)
        if close:
            close(reservation.row_id, "closed")
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    row, summary = out.splitlines()
    assert code == 1
    assert row.split("\t")[:3] == ["GAP", "approve", state]
    assert row.endswith("lacks identity")
    assert summary.startswith("GAP 1 ")


def test_one_gap_among_passes_fails_the_whole_check() -> None:
    with writer_with_owner_pool(CountingForge()) as (socket, seen):
        post_verb(socket, Verb.APPROVE, request(Verb.APPROVE).as_body())
        _unstamped_landed_merge(seen)
        code, out, _err = _owner_verbs(ForgeWriterRelay(socket))

    assert code == 1
    assert [line.split("\t")[0] for line in out.splitlines()] == [
        "PASS",
        "GAP",
        "GAP 1 of 2 rows lack who, what or the head",
    ]


@pytest.mark.parametrize(
    ("relay", "reason"),
    [
        (None, "no forge writer on this venue"),
        (ForgeWriterRelay(MISSING_SOCKET), "cannot be read"),
    ],
)
def test_a_writer_whose_log_cannot_be_read_is_a_gap_with_a_non_zero_exit(
    relay: ForgeWriterRelay | None, reason: str
) -> None:
    code, out, err = _owner_verbs(relay)

    assert code == 1
    assert (out, err.startswith("GAP"), reason in err) == ("", True, True)
