"""The owner approves a colleague's product merge request through the writer, once every live gate at its head holds."""

import base64
import json
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, replace
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_writer import views
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.owner_request import ColleagueFacts, OwnerRequest, Receipts, SignedReceipt, Verb
from teatree.forge_writer.receipt_seal import DOMAIN
from teatree.forge_writer.transport import NoWriteTokenError
from tests._declared_repos import declare, entry
from tests._forge_writer_kit import Seen
from tests._owner_verb_kit import (
    APPROVED_AT,
    BOT,
    COLLEAGUE,
    GRANT,
    OWNER,
    POOL_TOKEN,
    PRODUCT,
    PRODUCTS,
    REVIEW,
    WORKER_KEY,
    CountingForge,
    owner_pool,
    pool_secret,
    post_verb,
    request,
    thread,
    writer_with_owner_pool,
)

ELSEWHERE = "e" * 40
SERVICE = "example-group/svc-stock"
FACTORY_TICKET = 77


@pytest.fixture(autouse=True)
def _declared_non_product(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("other", SERVICE)])


COLLEAGUE_SIDE = ColleagueFacts((BOT,), None, "owner grant 1")
SIGNED = Receipts(REVIEW, None, COLLEAGUE_SIDE)


def _colleague_mr(**changes: object) -> CountingForge:
    """A colleague's open merge request with green CI and an unresolved thread, which this approval does not count."""
    return CountingForge(**({"author": COLLEAGUE, "discussions": [thread(resolved=False)]} | changes))


@contextmanager
def _writer(forge: CountingForge) -> Generator[tuple[str, Seen]]:
    with writer_with_owner_pool(forge, owner_pool()) as wired:
        yield wired


def _approve(socket: str, receipts: Receipts = SIGNED, **changes: object) -> httpx.Response:
    asked = {"project": PRODUCT, "receipts": receipts} | changes
    return post_verb(socket, Verb.APPROVE, request(**asked).as_body())


@pytest.mark.parametrize("project", PRODUCTS)
def test_the_owner_approves_a_colleagues_product_merge_request_once_with_no_clearance_and_open_threads(
    project: str,
) -> None:
    forge = _colleague_mr()
    with _writer(forge) as (socket, _seen):
        response = _approve(socket, project=project)

    assert (response.status_code, response.json()["status"]) == (200, 201)
    assert forge.landed == [("POST", "notes"), ("POST", "approve")]
    assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
    assert forge.approvers == [(OWNER, APPROVED_AT)]


def test_a_product_approval_writes_one_ledger_row_with_identity_rung_project_review_receipt_and_grant() -> None:
    with _writer(_colleague_mr()) as (socket, seen):
        _approve(socket)

    [row] = seen.recorded
    assert (row.kind, row.status, row.project, row.item) == ("approve", "landed", PRODUCT, "merge_requests/593")
    assert json.loads(row.written_as) == {
        "identity_kind": "user_fallback",
        "account": OWNER,
        "rung": 4,
        "fingerprint": fingerprint(POOL_TOKEN),
        "project": PRODUCT,
        "grant": GRANT,
        "receipts": {"review": REVIEW.id, "clear": None, "consent": "owner grant 1"},
    }
    assert POOL_TOKEN not in repr(seen.recorded)


REFUSALS: dict[str, tuple[dict[str, object], Receipts, str]] = {
    "a draft finding is still pending": (
        {"draft_notes": [{"id": 2, "note": "Please cover the empty input."}]},
        SIGNED,
        "publish or remove all draft notes",
    ),
    "draft history is unreadable": (
        {"draft_notes": {"message": "invalid draft history"}},
        SIGNED,
        "could not read draft notes",
    ),
    "the receipt names no owner consent": (
        {},
        Receipts(REVIEW, None, replace(COLLEAGUE_SIDE, consent="")),
        "the signed receipt names no recorded owner consent for this approval",
    ),
    "the author is the factory bot": (
        {"author": BOT},
        SIGNED,
        f"the author {BOT} is a factory account, not a colleague",
    ),
    "the author is the owner pool account": (
        {"author": OWNER},
        SIGNED,
        f"the author {OWNER} is the owner pool account, not a colleague",
    ),
    "the author holds a factory ticket for it": (
        {},
        Receipts(REVIEW, None, replace(COLLEAGUE_SIDE, delivering_ticket=FACTORY_TICKET)),
        f"the merge request is delivered by factory ticket {FACTORY_TICKET}, not by a colleague",
    ),
    "there is no merge_safe verdict at the head": (
        {},
        Receipts(None, None, COLLEAGUE_SIDE),
        "no merge_safe cold review of c0ffee12",
    ),
    "the verdict was given at another head": (
        {},
        Receipts(replace(REVIEW, head=ELSEWHERE), None, COLLEAGUE_SIDE),
        "no merge_safe cold review of c0ffee12",
    ),
    "the reviewer is the maker": (
        {},
        Receipts(replace(REVIEW, reviewer=COLLEAGUE), None, COLLEAGUE_SIDE),
        f"the reviewer {COLLEAGUE} is the maker of this change",
    ),
    "CI is red": ({"pipeline_status": "failed"}, SIGNED, "CI at c0ffee12 is failed"),
    "CI has no pipeline for the head": (
        {"pipeline_sha": ELSEWHERE},
        SIGNED,
        "CI at c0ffee12 is absent, not green",
    ),
    "the live head is not the head given": (
        {"head": ELSEWHERE, "pipeline_sha": ELSEWHERE},
        SIGNED,
        "is not the head c0ffee12 the gates were recorded at",
    ),
    "the merge request is closed": (
        {"state": "closed"},
        SIGNED,
        "the merge request is not open",
    ),
}


@pytest.mark.parametrize(("arranged", "stored", "reason"), REFUSALS.values(), ids=REFUSALS)
def test_a_product_approval_is_refused_with_its_own_reason_and_nothing_reaches_gitlab(
    arranged: dict[str, object], stored: Receipts, reason: str
) -> None:
    forge = _colleague_mr(**arranged)
    with _writer(forge) as (socket, seen):
        response = _approve(socket, stored)

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "refused")]
    assert reason in seen.recorded[0].reason


_ABSENT = object()


@dataclass
class _AuthoredAs(CountingForge):
    """A colleague's merge request whose live detail carries the author field exactly as given, or none at all."""

    raw_author: object = _ABSENT

    def _detail(self) -> dict[str, object]:
        detail = {key: value for key, value in super()._detail().items() if key != "author"}
        return detail if self.raw_author is _ABSENT else detail | {"author": self.raw_author}


UNNAMED_AUTHORS: dict[str, object] = {
    "the author field is absent": _ABSENT,
    "the author is null": None,
    "the author is a list": [COLLEAGUE],
    "the author is a number": 5,
    "the author is a bare string": COLLEAGUE,
    "the author has no username": {"id": 9},
    "the username is null": {"username": None},
    "the username is empty": {"username": ""},
    "the username is blank": {"username": "   "},
    "the username is a number": {"username": 5},
}


@pytest.mark.parametrize("raw_author", UNNAMED_AUTHORS.values(), ids=UNNAMED_AUTHORS)
def test_a_product_approval_is_refused_when_the_live_merge_request_names_no_author(raw_author: object) -> None:
    forge = _AuthoredAs(discussions=[thread(resolved=False)], raw_author=raw_author)
    with _writer(forge) as (socket, seen):
        response = _approve(socket)

    assert response.status_code == 403
    assert "the live merge request names no author" in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "refused")]


def test_a_product_approval_is_refused_when_the_factory_logins_are_not_declared() -> None:
    forge = _colleague_mr()
    with _writer(forge) as (socket, _seen):
        response = _approve(socket, Receipts(REVIEW, None, ColleagueFacts((), None, "owner grant 1")))

    assert response.status_code == 403
    assert "the factory's own forge logins are not declared" in response.json()["refused"]
    assert forge.writes == []


def test_a_product_approval_is_refused_by_name_when_the_signed_receipt_carries_no_author_facts() -> None:
    forge = _colleague_mr()
    with _writer(forge) as (socket, _seen):
        response = _approve(socket, Receipts(REVIEW, None))

    assert response.status_code == 403
    assert "the signed receipt names no author facts" in response.json()["refused"]
    assert forge.writes == []


def _without_the_renovate_field(asked: OwnerRequest) -> OwnerRequest:
    assert asked.receipt is not None
    body = json.loads(asked.receipt.payload)
    del body["colleague"]["renovate"]
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    signature = base64.b64encode(WORKER_KEY.sign(DOMAIN + payload.encode())).decode("ascii")
    return replace(asked, receipt=SignedReceipt(payload, signature))


def test_a_receipt_that_does_not_say_whether_the_merge_request_is_renovates_is_refused() -> None:
    forge = _colleague_mr()
    asked = _without_the_renovate_field(request(project=PRODUCT, receipts=SIGNED))
    with _writer(forge) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, asked.as_body())

    assert response.status_code == 403
    assert "the renovate flag" in response.json()["refused"]
    assert forge.writes == []


def _served(**secret: object) -> tuple[list[str], str]:
    views.owner_pool.cache_clear()
    with (
        patch("teatree.forge_writer.owner_pool_source.fetch_secret", return_value=pool_secret(**secret)),
        patch("teatree.forge_client.pool.api.get", CountingForge().get),
    ):
        store = views.owner_pool()
        with suppress(NoWriteTokenError):
            store.grant()
        health = store.health()
        return health["projects"], health["handle"]


@pytest.mark.parametrize(
    "projects",
    [
        [*PRODUCTS],
        [*PRODUCTS, "example-group/mailer"],
        ["example-group/svc-stock"],
    ],
)
def test_the_writer_loads_a_pool_listing_any_projects(projects: list[str]) -> None:
    try:
        assert _served(projects=projects) == (sorted(projects), OWNER)
    finally:
        views.owner_pool.cache_clear()


@pytest.mark.parametrize(("projects", "listed"), [([], []), ("*", []), (None, [])], ids=["empty", "bare star", "null"])
def test_a_pool_naming_no_project_or_a_bare_star_is_not_loaded(projects: object, listed: list[str]) -> None:
    try:
        assert _served(projects=projects) == (listed, "")
    finally:
        views.owner_pool.cache_clear()


def test_a_pool_with_no_projects_field_is_not_loaded() -> None:
    text = json.dumps({key: value for key, value in json.loads(pool_secret()).items() if key != "projects"})
    views.owner_pool.cache_clear()
    try:
        with (
            patch("teatree.forge_writer.owner_pool_source.fetch_secret", return_value=text),
            patch("teatree.forge_client.pool.api.get", CountingForge().get),
        ):
            store = views.owner_pool()
            with pytest.raises(NoWriteTokenError):
                store.grant()
    finally:
        views.owner_pool.cache_clear()


def test_an_explicit_wildcard_in_the_pool_selects_every_project() -> None:
    try:
        assert _served(projects=["*"]) == (["*"], OWNER)
        assert views.owner_pool().path_for(SERVICE) == SERVICE
    finally:
        views.owner_pool.cache_clear()


def _writer_with_every_project(forge: CountingForge) -> AbstractContextManager[tuple[str, Seen]]:
    return writer_with_owner_pool(forge, owner_pool(pool_secret(projects=["*"])))


def test_a_colleagues_approval_outside_the_product_repositories_passes_the_colleague_gates() -> None:
    forge = _colleague_mr()
    with _writer_with_every_project(forge) as (socket, seen):
        response = _approve(socket, project=SERVICE)

    assert response.status_code == 200, response.json()
    assert response.json()["status"] == 201
    assert forge.landed == [("POST", "notes"), ("POST", "approve")]
    assert [(row.kind, row.status, row.project) for row in seen.recorded] == [("approve", "landed", SERVICE)]


def test_a_merge_outside_the_product_repositories_keeps_the_head_gates() -> None:
    forge = _colleague_mr(author=BOT, discussions=[])
    with _writer_with_every_project(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=SERVICE, receipts=SIGNED).as_body())

    assert response.status_code == 403
    assert "there is no live clearance for c0ffee12" in response.json()["refused"]
    assert forge.writes == []


def test_a_repository_outside_the_pools_explicit_list_is_refused() -> None:
    forge = _colleague_mr()
    with _writer(forge) as (socket, _seen):
        response = _approve(socket, project=SERVICE)

    assert response.status_code == 403
    assert f"the owner pool does not list {SERVICE}" in response.json()["refused"]
    assert forge.writes == []
