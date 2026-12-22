"""The writer admits every kind its policy names, sends those its rules allow and records each with who sent it, why and for which head."""

import sqlite3
from pathlib import Path

import pytest

from teatree.forge_writer.ledger import Ledger
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.tokens import BotTokenStore
from tests._forge_writer_kit import BOT_ACCOUNT, health, raw_write, token_store_learns, writer_on_socket

PROJECT = "projects/example-group%2Fexample-product"
HEAD = "89abcdef0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _store() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: "bot-token-canary", api="https://gitlab.com/api/v4")


@pytest.mark.parametrize(
    ("method", "endpoint", "kind", "item"),
    [
        ("DELETE", f"{PROJECT}/merge_requests/7/notes/91", "note_delete", "merge_requests/7"),
        ("DELETE", f"{PROJECT}/merge_requests/7/draft_notes/3", "note_delete", "merge_requests/7"),
        ("PUT", f"{PROJECT}/merge_requests/7/discussions/0af3", "resolve", "merge_requests/7"),
        ("POST", f"{PROJECT}/issues", "issue_create", "issues"),
        ("PUT", f"{PROJECT}/issues/12", "issue_edit", "issues/12"),
        ("POST", f"{PROJECT}/labels", "label", "labels"),
        ("PUT", f"{PROJECT}/labels/needs%20review", "label", "labels"),
        ("DELETE", f"{PROJECT}/labels/needs%20review", "label", "labels"),
    ],
)
def test_each_kind_is_sent_and_recorded_under_its_own_name_with_the_bot_as_the_sender(
    method: str, endpoint: str, kind: str, item: str
) -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        response = ForgeWriterRelay(path).send(method, endpoint, {"title": "x"})

    assert response.status_code == 201
    assert [(entry.kind, entry.item, entry.status, entry.reason, entry.origin) for entry in seen.recorded] == [
        (kind, item, "landed", BOT_ACCOUNT, "writer")
    ]


def test_the_stated_reason_the_caller_gave_is_recorded_apart_from_the_sender() -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        ForgeWriterRelay(path).send(
            "POST", f"{PROJECT}/merge_requests/7/notes", {"body": "b"}, stated_reason="owner order"
        )

    (entry,) = seen.recorded
    assert (entry.kind, entry.stated_reason, entry.reason) == ("note", "owner order", BOT_ACCOUNT)


@pytest.mark.parametrize("origin", ["mcp", "hook:out_of_band_merge", "writer"])
def test_an_origin_a_reconciler_names_is_recorded(origin: str) -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        raw_write(
            path,
            {"method": "POST", "endpoint": f"{PROJECT}/issues", "payload": {"title": "x"}, "origin": origin},
        )

    assert [entry.origin for entry in seen.recorded] == [origin]


@pytest.mark.parametrize("origin", ["somebody", "hook:", "hook:a b", "hook:" + "x" * 80, 5])
def test_an_origin_outside_the_three_spellings_is_a_malformed_request_and_nothing_is_sent(origin: object) -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        answer = raw_write(
            path,
            {"method": "POST", "endpoint": f"{PROJECT}/issues", "payload": {"title": "x"}, "origin": origin},
        )

    assert answer.status_code == 400
    assert seen.gitlab == []


def test_a_stated_reason_is_bounded() -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        raw_write(
            path,
            {
                "method": "POST",
                "endpoint": f"{PROJECT}/issues",
                "payload": {"title": "x"},
                "stated_reason": "r" * 900,
            },
        )

    assert [len(entry.stated_reason or "") for entry in seen.recorded] == [500]


def test_a_head_that_is_not_a_sha_is_not_recorded() -> None:
    with writer_on_socket(tokens=_store()) as (path, seen, _answers):
        raw_write(
            path,
            {"method": "PUT", "endpoint": f"{PROJECT}/merge_requests/7/merge", "payload": {"sha": "not a sha"}},
        )

    assert [entry.head_sha for entry in seen.recorded] == [None]


def test_the_log_route_carries_the_three_fields() -> None:
    with writer_on_socket(tokens=_store()) as (path, _seen, _answers):
        raw_write(
            path,
            {
                "method": "POST",
                "endpoint": f"{PROJECT}/merge_requests/7/approve",
                "payload": {"sha": HEAD},
                "stated_reason": "owner order",
                "origin": "mcp",
            },
        )
        (logged,) = ForgeWriterRelay(path).log_latest(5)
        reported = health(path).json()

    assert (logged["head_sha"], logged["stated_reason"], logged["origin"]) == (HEAD, "owner order", "mcp")
    assert reported["readable"] is True


def test_a_ledger_written_before_the_fields_existed_gains_them_and_keeps_its_rows(tmp_path: Path) -> None:
    old = tmp_path / "ledger.db"
    db = sqlite3.connect(old)
    db.executescript(
        "CREATE TABLE writes (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, project TEXT NOT NULL, "
        "item TEXT NOT NULL, kind TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT NOT NULL, "
        "reason TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', logged INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO writes (at, project, item, kind, run_id, status, reason) "
        "VALUES (1.0, 'p/q', 'merge_requests/7', 'note', 'r', 'refused', 'no write token');"
    )
    db.commit()
    db.close()

    (kept,) = Ledger(old).latest(10)

    assert (kept.status, kept.reason, kept.head_sha, kept.stated_reason, kept.origin) == (
        "refused",
        "no write token",
        None,
        None,
        None,
    )
