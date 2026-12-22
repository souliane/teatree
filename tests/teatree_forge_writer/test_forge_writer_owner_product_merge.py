"""The writer merges the factory's or the owner's product merge request as the owner once a colleague approved it."""

import base64
import json
from dataclasses import replace

import httpx
import pytest

from teatree.approvals.colleague_consent import RENOVATE_STANDING_DESIGN
from teatree.forge_writer.owner_request import (
    ColleagueFacts,
    OwnerRequest,
    Receipts,
    ReviewReceipt,
    SignedReceipt,
    Verb,
)
from teatree.forge_writer.receipt_seal import DOMAIN
from tests._owner_verb_kit import (
    APPROVED_AT,
    BILLINGAPI,
    BOT,
    COLLEAGUE,
    FACTORY,
    OWNER,
    POOL_TOKEN,
    PRODUCT,
    PRODUCTS,
    REVIEW,
    WORKER_KEY,
    CountingForge,
    owner_pool,
    post_verb,
    request,
    thread,
    writer_with_owner_pool,
)

FACTORY_SIDE = ColleagueFacts((BOT,), 77, "", counted_approvers=(COLLEAGUE,))
SIGNED = Receipts(REVIEW, None, FACTORY_SIDE)
COLLEAGUE_APPROVED = [(COLLEAGUE, APPROVED_AT)]


def _bot_mr(**changes: object) -> CountingForge:
    return CountingForge(**({"author": BOT, "approvers": list(COLLEAGUE_APPROVED)} | changes))


def _merge(forge: CountingForge, *, project: str = PRODUCT) -> tuple[httpx.Response, list[object]]:
    with writer_with_owner_pool(forge, owner_pool()) as (socket, seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=project, receipts=SIGNED).as_body())
    return response, list(seen.recorded)


@pytest.mark.parametrize("project", PRODUCTS)
def test_a_factory_product_merge_request_a_colleague_approved_at_its_head_is_merged_as_the_owner(
    project: str,
) -> None:
    forge = _bot_mr()

    response, recorded = _merge(forge, project=project)

    assert response.status_code == 200, response.json()
    assert forge.landed == [("PUT", "merge")]
    assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
    [row] = recorded
    assert (row.kind, row.status, json.loads(row.written_as)["account"]) == ("merge", "landed", OWNER)


def _signed_by_a_worker_listing_nobody(asked: OwnerRequest) -> OwnerRequest:
    assert asked.receipt is not None
    body = json.loads(asked.receipt.payload)
    body["colleague"]["counted_approvers"] = []
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    signature = base64.b64encode(WORKER_KEY.sign(DOMAIN + payload.encode())).decode("ascii")
    return replace(asked, receipt=SignedReceipt(payload, signature))


def test_a_receipt_whose_worker_counted_nobody_merges_nothing_a_colleague_approved() -> None:
    forge = _bot_mr()
    asked = _signed_by_a_worker_listing_nobody(request(Verb.MERGE, project=PRODUCT, receipts=SIGNED))
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, asked.as_body())

    assert response.status_code == 403
    assert "no colleague approved" in response.json()["refused"]
    assert forge.writes == []


def test_the_owners_own_product_merge_request_a_colleague_approved_is_merged_as_the_owner() -> None:
    forge = _bot_mr(author=OWNER)

    response, _recorded = _merge(forge)

    assert response.status_code == 200, response.json()
    assert forge.landed == [("PUT", "merge")]


REFUSALS: dict[str, tuple[dict[str, object], str]] = {
    "no approval at all": ({"approvers": []}, "no colleague approved"),
    "approval rules still want approvals": ({"approvals_left": 1}, "approval rules still require 1"),
    "only the owner approved a factory-written merge request": (
        {"approvers": [(OWNER, APPROVED_AT)]},
        "no colleague approved",
    ),
    "only the owner approved the owner's own merge request": (
        {"author": OWNER, "approvers": [(OWNER, APPROVED_AT)]},
        "no colleague approved",
    ),
    "only a factory account approved": ({"approvers": [(BOT, APPROVED_AT)]}, "no colleague approved"),
    "the colleague approved before the last push": (
        {"approvers": [(COLLEAGUE, "2026-11-07T07:00:00Z")]},
        "no colleague approved",
    ),
    "only a bot account approved": ({"approvers": [("a-release-bot", APPROVED_AT)]}, "no colleague approved"),
    "only an account the worker did not count at the head approved": (
        {"approvers": [("a-stranger", APPROVED_AT)]},
        "no colleague approved",
    ),
    "a colleague's own merge request": (
        {"author": COLLEAGUE},
        f"the author {COLLEAGUE} merges their own merge request",
    ),
    "CI is not green": ({"pipeline_status": "failed"}, "not green"),
    "a thread is open": ({"discussions": [thread(resolved=False)]}, "unresolved"),
    "the live head moved": ({"head": "e" * 40, "pipeline_sha": "e" * 40}, "is not the head"),
}


@pytest.mark.parametrize("case", REFUSALS, ids=list(REFUSALS))
def test_a_product_merge_is_refused_by_name_and_nothing_reaches_gitlab(case: str) -> None:
    arranged, reason = REFUSALS[case]

    forge = _bot_mr(**arranged)

    response, _recorded = _merge(forge)

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []


def test_with_a_consent_but_no_order_the_owner_never_approves_a_factory_product_merge_request() -> None:
    forge = _bot_mr(approvers=[])
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        consented = Receipts(REVIEW, None, ColleagueFacts((BOT,), 77, "owner grant 1"))
        response = post_verb(socket, Verb.APPROVE, request(project=PRODUCT, receipts=consented).as_body())

    assert response.status_code == 403
    assert f"the author {BOT} is a factory account, not a colleague" in response.json()["refused"]
    assert forge.writes == []


_ORDERED = ColleagueFacts((BOT,), 77, "owner grant 1", owner_order="owner grant 1")


@pytest.mark.parametrize("approvers", [[(OWNER, APPROVED_AT)], []], ids=["on their approval", "with no approval"])
def test_under_his_recorded_order_a_factory_product_merge_request_merges_with_no_colleague(
    approvers: list[tuple[str, str]],
) -> None:
    forge = _bot_mr(approvers=approvers)
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        ordered = Receipts(REVIEW, None, _ORDERED)
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=PRODUCT, receipts=ordered).as_body())

    assert response.status_code == 200, response.json()
    assert forge.landed == [("PUT", "merge")]


def test_under_his_recorded_order_gitlabs_own_approval_rules_still_hold_the_merge() -> None:
    forge = _bot_mr(approvers=[], approvals_left=1)
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        ordered = Receipts(REVIEW, None, _ORDERED)
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=PRODUCT, receipts=ordered).as_body())

    assert response.status_code == 403
    assert "approval rules still require 1" in response.json()["refused"]
    assert forge.writes == []


def test_under_his_recorded_order_the_owner_approves_a_factory_product_merge_request() -> None:
    forge = _bot_mr(approvers=[])
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        ordered = Receipts(REVIEW, None, _ORDERED)
        response = post_verb(socket, Verb.APPROVE, request(project=PRODUCT, receipts=ordered).as_body())

    assert response.status_code == 200, response.json()
    assert forge.writes
    assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}


@pytest.mark.parametrize(
    ("arranged", "review", "reason"),
    [
        ({}, None, "review"),
        ({"pipeline_status": "failed"}, REVIEW, "not green"),
    ],
    ids=["no passing review at the head", "CI is not green"],
)
def test_his_order_never_lifts_the_review_or_the_checks(
    arranged: dict[str, object], review: ReviewReceipt | None, reason: str
) -> None:
    forge = _bot_mr(approvers=[], **arranged)
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        ordered = Receipts(review, None, _ORDERED)
        response = post_verb(socket, Verb.APPROVE, request(project=PRODUCT, receipts=ordered).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []


ADMIN = "the-admin"
RENOVATE_BOT = "group_1_bot_abc"
RENOVATE = {"author": RENOVATE_BOT, "author_is_bot": True, "source_branch": "renovate/base-images"}
SIGNED_AS_RENOVATES = Receipts(REVIEW, None, ColleagueFacts((BOT,), None, "", renovate=True))
ADMIN_APPROVED = [(ADMIN, APPROVED_AT)]


def _merge_renovate(forge: CountingForge, receipts: Receipts = SIGNED_AS_RENOVATES) -> httpx.Response:
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        return post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=PRODUCT, receipts=receipts).as_body())


def test_a_reviewed_renovate_merge_request_is_merged_as_the_owner_once_gitlabs_rules_are_met() -> None:
    forge = _bot_mr(**RENOVATE, approvers=[])

    response = _merge_renovate(forge)

    assert response.status_code == 200, response.json()
    assert forge.landed == [("PUT", "merge")]


NOT_MERGED: dict[str, tuple[dict[str, object], Receipts, str]] = {
    "gitlab's approval rules still require an approval": (
        {"approvals_left": 1},
        SIGNED_AS_RENOVATES,
        "approval rules still require 1",
    ),
    "the worker did not sign it as renovate's": ({}, SIGNED, "merges their own merge request"),
    "no merge_safe review of the head is signed": (
        {},
        replace(SIGNED_AS_RENOVATES, review=None),
        "no merge_safe cold review of c0ffee12",
    ),
    "the signed review is of an earlier head": (
        {},
        replace(SIGNED_AS_RENOVATES, review=replace(REVIEW, head="a" * 40)),
        "no merge_safe cold review of c0ffee12",
    ),
}


@pytest.mark.parametrize("case", NOT_MERGED, ids=list(NOT_MERGED))
def test_a_renovate_merge_request_is_refused_by_name_and_nothing_reaches_gitlab(case: str) -> None:
    arranged, receipts, reason = NOT_MERGED[case]
    forge = _bot_mr(**RENOVATE | {"approvers": ADMIN_APPROVED} | arranged)

    response = _merge_renovate(forge, receipts)

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []


RENOVATE_SIDE = ColleagueFacts((BOT,), None, RENOVATE_STANDING_DESIGN, renovate=True)
REVIEWED = Receipts(REVIEW, None, RENOVATE_SIDE)


def _renovate_mr(**changes: object) -> CountingForge:
    return _bot_mr(**(RENOVATE | {"approvers": []} | changes))


def _approve_renovate(forge: CountingForge, receipts: Receipts = REVIEWED, project: str = PRODUCT) -> httpx.Response:
    asked = request(project=project, receipts=receipts, note="")
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        return post_verb(socket, Verb.APPROVE, asked.as_body())


def test_the_owner_approves_a_renovate_merge_request_whose_head_has_a_clean_review_with_no_note() -> None:
    forge = _renovate_mr()

    response = _approve_renovate(forge)

    assert response.status_code == 200, response.json()
    assert forge.landed == [("POST", "approve")]
    assert forge.approvers == [(OWNER, APPROVED_AT)]


def test_a_renovate_approval_takes_the_gates_of_the_approval_he_orders_and_asks_no_colleague_consent() -> None:
    forge = _renovate_mr(discussions=[thread(resolved=False)])

    response = _approve_renovate(forge, replace(REVIEWED, colleague=replace(RENOVATE_SIDE, consent="")))

    assert response.status_code == 200, response.json()
    assert forge.landed == [("POST", "approve")]


@pytest.mark.parametrize("project", [FACTORY, BILLINGAPI])
def test_on_the_factorys_own_repositories_a_renovate_approval_keeps_the_factory_gates_and_their_clearance(
    project: str,
) -> None:
    forge = _renovate_mr()

    response = _approve_renovate(forge, project=project)

    assert response.status_code == 403
    assert "there is no live clearance for c0ffee12" in response.json()["refused"]
    assert forge.writes == []
