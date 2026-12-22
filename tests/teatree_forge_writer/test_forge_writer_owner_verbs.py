"""The writer's approve and merge verbs, called on its real socket against a forge that counts what reaches it."""

import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import quote

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import RequestFactory

from teatree.backends.gitlab.merge_request_approval import lagging_approval
from teatree.forge_writer import views
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.guard import UNRECORDED_ATTRIBUTION, LedgerGuard
from teatree.forge_writer.ledger import Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.owner_request import ClearReceipt, ColleagueFacts, MergeOptions, OwnerRequest, Receipts, Verb
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.user_fallback import UserFallbackStore, inside_factory_repositories
from tests._fake_gitlab_merge_request import HEAD
from tests._owner_verb_kit import (
    APPROVED_AT,
    BILLINGAPI,
    BOT,
    BOT_SIDE,
    CLEAR,
    FACTORY,
    GRANT,
    OWNER,
    POOL_TOKEN,
    REVIEW,
    CountingForge,
    no_own_token_of_the_person,
    owner_pool,
    pool,
    pool_secret,
    post_verb,
    request,
    signed,
    thread,
    writer_with_owner_pool,
)

ELSEWHERE = "e" * 40
SECOND_BOT = "factory-reviewer-bot"
APPROVED = [(OWNER, APPROVED_AT)]
RULED = (
    "example-group/example-product",
    "example-group/example-client",
    "example-group/example-translations",
)
GATES: dict[str, tuple[dict[str, object], dict[str, object], str]] = {
    "the live head differs from the head given": (
        {"head": ELSEWHERE, "pipeline_sha": ELSEWHERE},
        {},
        "is not the head",
    ),
    "there is no cold review": ({}, {"receipts": Receipts(None, CLEAR)}, "no merge_safe cold review"),
    "the review is not merge_safe": (
        {},
        {"receipts": Receipts(replace(REVIEW, verdict="hold"), CLEAR)},
        "no merge_safe cold review",
    ),
    "the review is of another head": (
        {},
        {"receipts": Receipts(replace(REVIEW, head=ELSEWHERE), CLEAR)},
        "no merge_safe cold review",
    ),
    "the reviewer is the author": (
        {},
        {"receipts": Receipts(replace(REVIEW, reviewer=BOT), CLEAR)},
        f"the reviewer {BOT} is the maker",
    ),
    "the reviewer is unnamed": (
        {},
        {"receipts": Receipts(replace(REVIEW, reviewer=""), CLEAR)},
        "the reviewer unnamed is the maker",
    ),
    "the reviewer has a maker role": (
        {},
        {"receipts": Receipts(replace(REVIEW, reviewer="coding-agent"), CLEAR)},
        "the reviewer coding-agent is the maker",
    ),
    "there is no clearance": ({}, {"receipts": Receipts(REVIEW, None)}, "no live clearance"),
    "the clearance is spent": ({}, {"receipts": Receipts(REVIEW, replace(CLEAR, live=False))}, "no live clearance"),
    "the clearance is for another head": (
        {},
        {"receipts": Receipts(REVIEW, replace(CLEAR, head=ELSEWHERE))},
        "no live clearance",
    ),
    "CI is red": ({"pipeline_status": "failed"}, {}, "CI at c0ffee12 is failed, not green"),
    "CI has no pipeline for the head": ({"pipeline_sha": ELSEWHERE}, {}, "CI at c0ffee12 is absent, not green"),
    "a thread is unresolved": ({"discussions": [thread(resolved=False)]}, {}, "1 thread(s) are unresolved"),
    "the approving account is the author": ({"author": OWNER}, {}, "is the author of the merge request"),
    "the merge request is closed": ({"state": "closed"}, {}, "the merge request is not open"),
    "the merge request is a draft": ({"draft": True}, {}, "the merge request is not open"),
}


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
@pytest.mark.parametrize(("arranged", "asked", "reason"), GATES.values(), ids=GATES)
def test_a_verb_is_refused_with_its_own_reason_and_nothing_reaches_gitlab(
    verb: Verb, arranged: dict[str, object], asked: dict[str, object], reason: str
) -> None:
    forge = CountingForge(**({"approvers": APPROVED if verb is Verb.MERGE else []} | arranged))
    receipts = replace(cast("Receipts", asked.get("receipts", Receipts(REVIEW, CLEAR))), colleague=BOT_SIDE)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, verb, request(verb, receipts=receipts).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [(verb.value, "refused")]
    assert reason in seen.recorded[0].reason


_OTHER_KEY = Ed25519PrivateKey.generate()
_RECEIPTS = Receipts(REVIEW, CLEAR, BOT_SIDE)
UNTRUSTED_RECEIPTS: dict[str, tuple[Callable[[OwnerRequest], OwnerRequest], str]] = {
    "no receipt": (lambda asked: replace(asked, receipt=None), "the request carries no receipt signed by the worker"),
    "a receipt signed by another key": (
        lambda asked: signed(asked, _RECEIPTS, _OTHER_KEY),
        "the receipt is not signed by the worker's key",
    ),
    "a receipt whose payload was changed after signing": (
        lambda asked: replace(
            asked,
            receipt=replace(
                signed(asked, Receipts(None, None)).receipt,
                payload=signed(asked, _RECEIPTS).receipt.payload,
            ),
        ),
        "the receipt is not signed by the worker's key",
    ),
    "an expired receipt": (
        lambda asked: signed(asked, _RECEIPTS, expires_at=int(time.time()) - 1),
        "the receipt expired at",
    ),
    "a receipt for another head": (
        lambda asked: signed(asked, _RECEIPTS, head=ELSEWHERE),
        "the receipt is for the head eeeeeeee, not the head c0ffee12",
    ),
    "a receipt for another merge request": (
        lambda asked: signed(asked, _RECEIPTS, iid=594),
        f"the receipt is for {FACTORY}!594, not {FACTORY}!593",
    ),
    "a receipt for another project": (
        lambda asked: signed(asked, _RECEIPTS, project=BILLINGAPI),
        f"the receipt is for {BILLINGAPI}!593, not {FACTORY}!593",
    ),
    "a receipt for another act": (
        lambda asked: signed(asked, _RECEIPTS, verb=Verb.NOTE.value),
        "the receipt is for note, not ",
    ),
}


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
@pytest.mark.parametrize(("tampered", "reason"), UNTRUSTED_RECEIPTS.values(), ids=UNTRUSTED_RECEIPTS)
def test_a_verb_acts_only_on_a_receipt_the_worker_signed_for_this_merge_request_and_head(
    verb: Verb, tampered: Callable[[OwnerRequest], OwnerRequest], reason: str
) -> None:
    forge = CountingForge(approvers=APPROVED if verb is Verb.MERGE else [])
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, verb, tampered(request(verb)).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [(verb.value, "refused")]
    assert reason in seen.recorded[0].reason


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
def test_a_verb_is_refused_by_name_when_the_writer_cannot_read_the_workers_key(verb: Verb, tmp_path: Path) -> None:
    forge = CountingForge(approvers=APPROVED if verb is Verb.MERGE else [])
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        patch.dict("os.environ", {"FACTORY_FORGE_WRITER_RECEIPT_PUBLIC_KEY": str(tmp_path / "absent.pub")}),
    ):
        response = post_verb(socket, verb, request(verb).as_body())

    assert response.status_code == 403
    assert "the worker's receipt key cannot be read here (FileNotFoundError)" in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [(verb.value, "refused")]


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
def test_a_verb_whose_attribution_cannot_be_recorded_is_refused_and_nothing_is_sent(verb: Verb) -> None:
    forge = CountingForge(approvers=APPROVED if verb is Verb.MERGE else [])
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        patch.object(Ledger, "stamp", side_effect=sqlite3.OperationalError("disk I/O error")),
    ):
        response = post_verb(socket, verb, request(verb).as_body())

    assert response.status_code == 503
    assert response.json()["refused"] == UNRECORDED_ATTRIBUTION
    assert forge.writes == []
    [row] = seen.recorded
    assert (row.kind, row.status) == (verb.value, "refused")
    assert UNRECORDED_ATTRIBUTION in row.reason


@pytest.mark.parametrize(
    "approvals",
    [[], [(BOT, APPROVED_AT)], [(OWNER, "2026-11-07T07:00:00Z")]],
    ids=["nobody approved", "only the author approved", "the approval predates the push of the head"],
)
def test_merge_is_refused_unless_an_account_other_than_the_author_approved_at_the_live_head(
    approvals: list[tuple[str, str]],
) -> None:
    forge = CountingForge(approvers=approvals)
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert response.status_code == 403
    assert "not approved by an account other than its author at c0ffee12" in response.json()["refused"]
    assert forge.writes == []


@pytest.mark.parametrize(
    ("approvals", "landed"),
    [([(SECOND_BOT, APPROVED_AT)], False), ([(SECOND_BOT, APPROVED_AT), (OWNER, APPROVED_AT)], True)],
    ids=["only another factory account approved", "a person approved beside it"],
)
def test_a_factory_accounts_approval_never_counts_toward_merging_an_own_repository_change(
    approvals: list[tuple[str, str]], *, landed: bool
) -> None:
    forge = CountingForge(approvers=approvals)
    receipts = Receipts(REVIEW, CLEAR, ColleagueFacts((BOT, SECOND_BOT), None))
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, receipts=receipts).as_body())

    assert (response.status_code == 200) is landed, response.json()
    assert (("PUT", "merge") in forge.landed) is landed


@dataclass
class _UndatedApprovals(CountingForge):
    """GitLab's user-only approvals list: no approval time, so only the approval's own system note dates it."""

    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **extra: object
    ) -> httpx.Response:
        response = super().request(method, url, headers=headers, json=json, **extra)
        if url.endswith("/approve") and not self.swallow_approval:
            self.discussions.append({"notes": [_approval_note(APPROVED_AT)]})
        return response

    @staticmethod
    def _approval(login: str, _at: str) -> dict[str, object]:
        return {"user": {"username": login}}


def _approval_note(at: str) -> dict[str, object]:
    return {"system": True, "author": {"username": OWNER}, "body": "approved this merge request", "created_at": at}


def test_approve_then_merge_lands_when_gitlab_lists_approvals_without_their_time() -> None:
    forge = _UndatedApprovals()
    with writer_with_owner_pool(forge) as (socket, _seen):
        approved = post_verb(socket, Verb.APPROVE, request(Verb.APPROVE).as_body())
        merged = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert (approved.status_code, merged.status_code) == (200, 200), merged.json()
    assert forge.landed == [("POST", "notes"), ("POST", "approve"), ("PUT", "merge")]


def test_an_undated_approval_whose_note_predates_the_push_does_not_count() -> None:
    forge = _UndatedApprovals(approvers=APPROVED, discussions=[{"notes": [_approval_note("2026-11-07T07:00:00Z")]}])
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert response.status_code == 403
    assert "not approved by an account other than its author at c0ffee12" in response.json()["refused"]
    assert forge.writes == []


@dataclass
class _MalformedNewerPipeline(CountingForge):
    def _pipelines(self) -> list[dict[str, object]]:
        return [cast("dict[str, object]", "a row that is not a pipeline"), *super()._pipelines()]


def test_a_malformed_pipeline_row_ahead_of_a_green_one_leaves_the_merge_request_unread() -> None:
    forge = _MalformedNewerPipeline(approvers=APPROVED)
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert response.status_code == 403
    assert "could not be read (TypeError)" in response.json()["refused"]
    assert forge.writes == []


def test_merge_sends_the_bound_head_and_the_messages_under_the_pool_credential() -> None:
    forge = CountingForge(approvers=APPROVED)
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert (response.status_code, response.json()["status"]) == (200, 200)
    [(method, url, token, body)] = forge.writes
    assert (method, url.rpartition("merge_requests/")[2], token) == ("PUT", "593/merge", POOL_TOKEN)
    assert body == {
        "sha": HEAD,
        "squash": True,
        "merge_commit_message": "feat: a change",
        "squash_commit_message": "feat: a change",
    }


def _merge_commit_request() -> OwnerRequest:
    options = MergeOptions(merge_commit_message="feat: a change", squash_commit_message="feat: a change", squash=False)
    return request(Verb.MERGE, merge=options)


def test_a_merge_commit_is_asked_with_no_squash_message_and_nothing_else_is_written() -> None:
    forge = CountingForge(approvers=APPROVED)
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, _merge_commit_request().as_body())

    assert (response.status_code, response.json()["status"]) == (200, 200)
    assert forge.landed == [("PUT", "merge")]
    assert forge.writes[-1][3] == {"sha": HEAD, "squash": False, "merge_commit_message": "feat: a change"}


@pytest.mark.parametrize(
    ("arranged", "reason"),
    [
        ({"merge_method": "ff"}, "is ff, which lands no merge commit"),
        ({"unreadable_after_first": (quote(FACTORY, safe=""),)}, "is unreadable, which lands no merge commit"),
        ({"squash_on_merge": True}, "the merge request squashes on merge, so no merge commit can land"),
    ],
    ids=["a fast-forward project", "a project that cannot be read", "a merge request that squashes on merge"],
)
def test_a_merge_commit_is_refused_when_gitlab_would_not_land_one_and_nothing_is_written(
    arranged: dict[str, object], reason: str
) -> None:
    forge = CountingForge(approvers=APPROVED, **arranged)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.MERGE, _merge_commit_request().as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("merge", "refused")]


def test_a_squash_flag_that_is_not_a_boolean_is_answered_400_before_anything_is_read() -> None:
    forge = CountingForge(approvers=APPROVED)
    body = request(Verb.MERGE).as_body() | {"merge": {"squash": "no"}}
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, body)

    assert response.status_code == 400
    assert (forge.reads, forge.writes) == ([], [])


MISSTATED: dict[str, dict[str, object]] = {
    "the receipt is a list": {"receipt": []},
    "the receipt lacks its signature": {"receipt": {"payload": "{}"}},
    "the receipt names an unknown field": {"receipt": {"payload": "{}", "signature": "", "review": {}}},
    "the signature is not text": {"receipt": {"payload": "{}", "signature": 7}},
    "the head is not a commit id": {"head": "HEAD"},
    "the merge options are a list": {"merge": []},
    "the merge options name an unknown field": {"merge": {"fast": True}},
    "a commit message is not text": {"merge": {"merge_commit_message": 7}},
}


@pytest.mark.parametrize("changes", MISSTATED.values(), ids=MISSTATED)
def test_a_request_that_misstates_its_receipt_or_merge_options_is_answered_400_before_anything_is_read(
    changes: dict[str, object],
) -> None:
    forge = CountingForge(approvers=APPROVED)
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body() | changes)

    assert response.status_code == 400
    assert (forge.reads, forge.writes) == ([], [])


def test_approve_leaves_the_note_once_then_approves_and_the_approval_is_read_back() -> None:
    forge = CountingForge()
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert (response.status_code, response.json()["status"]) == (200, 201)
    assert forge.landed == [("POST", "notes"), ("POST", "approve")]
    assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
    assert forge.approvers == APPROVED


def test_approve_leaves_no_second_note_when_the_owner_already_has_one() -> None:
    forge = CountingForge(discussions=[{"notes": [{"author": {"username": OWNER}, "body": "earlier"}]}])
    with writer_with_owner_pool(forge) as (socket, _seen):
        post_verb(socket, Verb.APPROVE, request().as_body())

    assert forge.landed == [("POST", "approve")]


def test_an_approval_gitlab_accepted_is_landed_though_it_does_not_show_yet(caplog: pytest.LogCaptureFixture) -> None:
    forge = CountingForge(swallow_approval=True)
    with caplog.at_level(logging.WARNING), writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.json()["status"] < 300
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "landed")]
    assert lagging_approval() in caplog.text


def test_an_approval_whose_read_back_raises_stays_landed(caplog: pytest.LogCaptureFixture) -> None:
    forge = CountingForge(unreadable_after_first=("/approvals",))
    with caplog.at_level(logging.WARNING), writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.json()["status"] == 201
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "landed")]
    assert lagging_approval(httpx.HTTPStatusError) in caplog.text


_DETAIL = re.compile(r"/merge_requests/\d+$")


class _MergedBeforeTheApproval(CountingForge):
    """Open when the gates read it, merged by the time the approval reads it again."""

    def _detail(self) -> dict[str, object]:
        detail_reads = [url for url, _token in self.reads if _DETAIL.search(url.partition("?")[0])]
        return {**super()._detail(), **({"state": "merged"} if len(detail_reads) > 1 else {})}


def test_an_approval_of_a_merge_request_merged_after_its_gates_writes_no_note_and_no_approval() -> None:
    forge = _MergedBeforeTheApproval()
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.json()["status"] == 409
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "failed")]


class _RedirectsTheApproval(CountingForge):
    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **extra: object
    ) -> httpx.Response:
        answered = super().request(method, url, headers=headers, json=json, **extra)
        return httpx.Response(302, request=answered.request) if url.endswith("/approve") else answered


def test_an_approval_answered_with_a_redirect_is_not_counted_landed_and_not_read_back() -> None:
    forge = _RedirectsTheApproval(swallow_approval=True)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.json()["status"] == 302
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "failed")]
    assert len([url for url, _token in forge.reads if url.partition("?")[0].endswith("/approvals")]) == 1


@pytest.mark.parametrize(
    ("verb", "arranged", "answer"),
    [
        (Verb.APPROVE, {"approvers": APPROVED}, "already_approved"),
        (Verb.MERGE, {"state": "merged", "approvers": APPROVED}, "already_merged"),
    ],
)
def test_a_verb_already_done_at_the_head_is_answered_without_a_second_write(
    verb: Verb, arranged: dict[str, object], answer: str
) -> None:
    forge = CountingForge(**arranged)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, verb, request(verb).as_body())

    assert response.json()["body"][answer] is True
    assert forge.writes == []
    assert seen.recorded == []


def test_an_approval_naming_a_stale_head_is_refused_even_when_the_owner_approved_the_live_head() -> None:
    forge = CountingForge(head=ELSEWHERE, pipeline_sha=ELSEWHERE, approvers=APPROVED)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request(Verb.APPROVE).as_body())

    assert response.status_code == 403
    assert "is not the head" in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [(Verb.APPROVE.value, "refused")]


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
def test_each_verb_writes_one_ledger_row_with_identity_rung_canonical_project_receipts_and_grant(verb: Verb) -> None:
    forge = CountingForge(approvers=APPROVED if verb is Verb.MERGE else [])
    with writer_with_owner_pool(forge) as (socket, seen):
        post_verb(socket, verb, request(verb, project=f"{FACTORY.upper()}.git").as_body())

    [row] = seen.recorded
    assert (row.kind, row.status, row.project, row.item) == (verb.value, "landed", FACTORY, "merge_requests/593")
    assert (row.head_sha, row.origin, row.run_id) == (HEAD, "writer", "test-run")
    assert json.loads(row.written_as) == {
        "identity_kind": "user_fallback",
        "account": OWNER,
        "rung": 4,
        "fingerprint": fingerprint(POOL_TOKEN),
        "project": FACTORY,
        "grant": GRANT,
        "receipts": {"review": REVIEW.id, "clear": CLEAR.id, "consent": ""},
    }
    assert POOL_TOKEN not in repr(seen.recorded)


STALE_APPROVAL_AT = "2026-11-07T07:00:00Z"
PRODUCT_MERGE_GATES: dict[str, tuple[dict[str, object], str]] = {
    "a factory merge request only the owner approved, with no order of theirs": (
        {"approvers": APPROVED},
        "no colleague approved the merge request at c0ffee12",
    ),
    "a factory merge request a colleague approved at the head": (
        {"approvers": [("a-colleague", APPROVED_AT)]},
        "",
    ),
    "a factory merge request whose only approval predates the head": (
        {"approvers": [(OWNER, STALE_APPROVAL_AT)]},
        "no colleague approved the merge request at c0ffee12",
    ),
    "a factory merge request the forge still wants approvals on": (
        {"approvers": APPROVED, "approvals_left": 1},
        "the approval rules still require 1 approval(s)",
    ),
    "a factory merge request nobody approved": ({}, "no colleague approved the merge request at c0ffee12"),
    "the owner's own merge request with their own approval": (
        {"author": OWNER, "approvers": APPROVED},
        "no colleague approved the merge request at c0ffee12",
    ),
    "a colleague's merge request the owner approved": (
        {"author": "a-colleague", "approvers": APPROVED},
        "the author a-colleague merges their own merge request",
    ),
}


@pytest.mark.parametrize(("arranged", "reason"), PRODUCT_MERGE_GATES.values(), ids=PRODUCT_MERGE_GATES)
def test_with_no_order_of_his_a_product_merge_as_the_owner_waits_for_a_colleague_at_the_head(
    arranged: dict[str, object], reason: str
) -> None:
    factory_side = Receipts(REVIEW, None, ColleagueFacts((BOT,), None, "", counted_approvers=("a-colleague",)))
    forge = CountingForge(**arranged)
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        response = post_verb(
            socket,
            Verb.MERGE,
            request(Verb.MERGE, project="example-group/example-product", receipts=factory_side).as_body(),
        )

    if reason:
        assert response.status_code == 403
        assert reason in response.json()["refused"]
        assert forge.writes == []
    else:
        assert (response.status_code, response.json()["status"]) == (200, 200)
        assert [(method, url.rpartition("merge_requests/")[2]) for method, url, *_ in forge.writes] == [
            ("PUT", "593/merge")
        ]


@pytest.mark.parametrize("repo", RULED)
def test_a_colleagues_own_product_merge_request_is_never_merged_as_the_owner(repo: str) -> None:
    colleague_side = Receipts(REVIEW, None, ColleagueFacts((BOT,), None, "", counted_approvers=("a-colleague",)))
    forge = CountingForge(approvers=APPROVED, author="a-colleague")
    with writer_with_owner_pool(forge, owner_pool()) as (socket, seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=repo, receipts=colleague_side).as_body())

    assert response.status_code == 403
    assert "the author a-colleague merges their own merge request" in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("merge", "refused")]


def test_a_pool_that_lists_more_repositories_than_the_factory_and_product_ones_is_used() -> None:
    widened = owner_pool(pool_secret(projects=[FACTORY, *RULED, "example-group/mailer"]))
    forge = CountingForge()
    with writer_with_owner_pool(forge, widened) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.status_code == 200, response.json()
    assert ("POST", "approve") in forge.landed


def test_a_missing_person_credential_is_a_named_refusal_and_no_other_token_is_tried() -> None:
    def unreadable() -> str:
        raise SecretUnreadableError

    absent = UserFallbackStore(fetch=unreadable, admits=inside_factory_repositories, noun="owner pool")
    forge = CountingForge()
    with writer_with_owner_pool(forge, absent) as (socket, seen), no_own_token_of_the_person():
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.status_code == 403
    assert "could not establish an approving identity" in response.json()["refused"]
    assert (forge.reads, forge.writes) == ([], [])
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "refused")]


@pytest.mark.parametrize(
    ("asked", "reason"),
    [
        ({"account": "someone-else"}, "someone-else's own GitLab token secret"),
        ({"project": BILLINGAPI}, f"the owner pool does not list {BILLINGAPI}"),
    ],
    ids=["another account", "a project the pool does not list"],
)
def test_the_pool_serves_only_the_account_and_the_projects_it_names(asked: dict[str, object], reason: str) -> None:
    listing_one_project = pool(pool_secret(projects=[FACTORY]))
    forge = CountingForge()
    with writer_with_owner_pool(forge, listing_one_project) as (socket, _seen), no_own_token_of_the_person():
        response = post_verb(socket, Verb.APPROVE, request(**asked).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []


def test_a_merge_request_the_writer_cannot_read_is_refused_not_assumed_clean() -> None:
    forge = CountingForge(unreadable=("/discussions",))
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, request().as_body())

    assert response.status_code == 403
    assert "could not be read" in response.json()["refused"]
    assert forge.writes == []


def test_a_malformed_request_is_answered_400_before_anything_is_read() -> None:
    forge = CountingForge()
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, {"project": FACTORY, "iid": "593"})

    assert response.status_code == 400
    assert (forge.reads, forge.writes) == ([], [])


def test_writer_health_reports_the_owner_pool_without_its_token(tmp_path: Path) -> None:
    store = pool()
    guard = LedgerGuard(Ledger(tmp_path / "writer.db"), WriteLimits(20, 300), "https://gitlab.com")
    with (
        patch.object(views, "owner_pool", return_value=store),
        patch.object(views, "write_guard", return_value=guard),
        patch.object(views, "bot_tokens", return_value=Mock(health=dict)),
        patch.object(views, "user_tokens", return_value=Mock(health=dict)),
        patch("teatree.forge_client.pool.api.get", CountingForge().get),
    ):
        store.token_for(FACTORY)
        response = views.health(RequestFactory().get("/v1/health"))

    report = json.loads(response.content)["owner_pool"]
    assert (report["handle"], report["projects"], report["fingerprint"]) == (
        OWNER,
        sorted([FACTORY, BILLINGAPI]),
        fingerprint(POOL_TOKEN),
    )
    assert POOL_TOKEN not in response.content.decode()


PERSON_CONSENTED = Receipts(REVIEW, None, replace(BOT_SIDE, consent="standing design"))
PERSON_CLEARED = replace(PERSON_CONSENTED, clear=CLEAR)


@pytest.mark.parametrize("project", [FACTORY, BILLINGAPI])
def test_a_colleagues_factory_merge_request_is_approved_as_the_owner_once_cleared_at_the_head(project: str) -> None:
    forge = CountingForge(author="a-colleague", discussions=[thread(resolved=True)])
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, request(project=project, receipts=PERSON_CLEARED).as_body())

    assert response.status_code == 200
    assert forge.landed == [("POST", "notes"), ("POST", "approve")]
    assert forge.approvers == [(OWNER, APPROVED_AT)]


PERSON_APPROVAL_GATES: dict[str, tuple[dict[str, object], Receipts, str]] = {
    "a thread is unresolved": ({"discussions": [thread(resolved=False)]}, PERSON_CLEARED, "1 thread(s) are unresolved"),
    "no clearance is recorded": ({}, PERSON_CONSENTED, f"there is no live clearance for {HEAD[:8]}"),
    "the clearance is for another head": (
        {},
        replace(PERSON_CLEARED, clear=ClearReceipt(CLEAR.id, ELSEWHERE, live=True)),
        f"there is no live clearance for {HEAD[:8]}",
    ),
}


@pytest.mark.parametrize(("arranged", "receipts", "reason"), PERSON_APPROVAL_GATES.values(), ids=PERSON_APPROVAL_GATES)
def test_a_colleagues_factory_merge_request_is_not_approved_while_a_gate_at_its_head_is_open(
    arranged: dict[str, object], receipts: Receipts, reason: str
) -> None:
    forge = CountingForge(author="a-colleague", **arranged)
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.APPROVE, request(receipts=receipts).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "refused")]


@pytest.mark.parametrize(
    ("author", "reason"),
    [
        ("a-colleague", "a person wrote this merge request, so a person merges it"),
        (OWNER, f"the approving account {OWNER} is the author of the merge request"),
    ],
)
def test_a_persons_factory_merge_request_is_never_merged_even_cleared_and_approved(author: str, reason: str) -> None:
    forge = CountingForge(author=author, approvers=[("another-colleague", APPROVED_AT)])
    cleared = Receipts(REVIEW, CLEAR, replace(BOT_SIDE, consent="standing design"))
    with writer_with_owner_pool(forge) as (socket, seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, receipts=cleared).as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("merge", "refused")]


def test_a_colleagues_factory_merge_request_is_not_approved_without_a_recorded_consent() -> None:
    forge = CountingForge(author="a-colleague")
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.APPROVE, request(receipts=Receipts(REVIEW, None, BOT_SIDE)).as_body())

    assert response.status_code == 403
    assert "names no recorded owner consent" in response.json()["refused"]
    assert forge.writes == []


@pytest.mark.parametrize("verb", [Verb.APPROVE, Verb.MERGE])
def test_a_factory_receipt_without_the_author_facts_is_refused_whoever_wrote_the_merge_request(verb: Verb) -> None:
    forge = CountingForge(approvers=APPROVED if verb is Verb.MERGE else [])
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, verb, request(verb, receipts=Receipts(REVIEW, CLEAR)).as_body())

    assert response.status_code == 403
    assert "names no author facts" in response.json()["refused"]
    assert forge.writes == []


def test_with_no_declared_factory_login_a_bot_merge_request_is_not_merged() -> None:
    forge = CountingForge(approvers=APPROVED)
    unknown = Receipts(REVIEW, CLEAR, ColleagueFacts((), None))
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, receipts=unknown).as_body())

    assert response.status_code == 403
    assert "a person wrote this merge request, so a person merges it" in response.json()["refused"]
    assert forge.writes == []


@pytest.mark.parametrize("project", [FACTORY, BILLINGAPI])
def test_a_factory_merge_needs_no_admin_decision_in_its_receipt(project: str) -> None:
    forge = CountingForge(approvers=APPROVED)
    without_admin = Receipts(REVIEW, CLEAR, BOT_SIDE)
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        response = post_verb(socket, Verb.MERGE, request(Verb.MERGE, project=project, receipts=without_admin).as_body())

    assert (response.status_code, response.json()["status"]) == (200, 200)


def test_a_colleague_approved_product_merge_needs_no_admin_decision() -> None:
    forge = CountingForge(approvers=[("a-colleague", APPROVED_AT)])
    colleague_side = Receipts(REVIEW, None, ColleagueFacts((BOT,), None, "", counted_approvers=("a-colleague",)))
    with writer_with_owner_pool(forge, owner_pool()) as (socket, _seen):
        response = post_verb(
            socket,
            Verb.MERGE,
            request(Verb.MERGE, project="example-group/example-product", receipts=colleague_side).as_body(),
        )

    assert (response.status_code, response.json()["status"]) == (200, 200)
    assert forge.landed == [("PUT", "merge")]


def test_a_hand_merge_record_refuses_a_non_string_run_identifier() -> None:
    from teatree.forge_writer.owner_request import MalformedOwnerRequestError, MergeRecordRequest

    request = {
        "project": "group/project",
        "iid": 7,
        "merged_sha": "a" * 40,
        "recorded_by": "alice",
        "run": ["other-run"],
    }
    with pytest.raises(MalformedOwnerRequestError, match="the run is a string"):
        MergeRecordRequest.parse(request)
