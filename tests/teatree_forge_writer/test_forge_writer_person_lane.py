"""A person's own dashboard token posts, approves and merges in that person's name, only on that person's own order."""

import logging
from dataclasses import replace
from unittest.mock import patch

import pytest

from teatree.forge_writer.owner_request import ColleagueFacts, OwnerRequest, Receipts, Verb, gitlab_person, text_digest
from teatree.forge_writer.secret_fetch import NOT_FOUND, SecretUnreadableError
from tests._owner_verb_kit import (
    ADMIN_DECIDED,
    APPROVED_AT,
    BOT_SIDE,
    CLEAR,
    FACTORY,
    POOL_TOKEN,
    REVIEW,
    CountingForge,
    post_verb,
    request,
    signed,
    writer_with_owner_pool,
)
from tests._person_lane_kit import CONTAINER, PERSON, PERSON_TOKEN, PersonForge, person_secret

OWN_ORDER = replace(BOT_SIDE, ordered_by=(gitlab_person(PERSON),))


def _as_person(verb: Verb, colleague: ColleagueFacts, **changes: object) -> dict[str, object]:
    return request(
        verb, account=PERSON, receipts=Receipts(REVIEW, CLEAR, colleague, ADMIN_DECIDED), **changes
    ).as_body()


def test_a_person_posts_a_note_in_their_own_name_with_their_own_token_on_their_own_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    forge = PersonForge()
    fetch, asked = person_secret([PERSON_TOKEN])
    caplog.set_level(logging.DEBUG)
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, Verb.NOTE, _as_person(Verb.NOTE, OWN_ORDER, note="A finding."))

    assert (response.status_code, response.json()["status"]) == (200, 201)
    assert forge.landed == [("POST", "notes")]
    assert [(token, body) for _method, _url, token, body in forge.writes] == [(PERSON_TOKEN, {"body": "A finding."})]
    assert asked == [CONTAINER]
    assert [row.kind for row in seen.recorded] == ["note"]
    assert PERSON_TOKEN not in response.text + caplog.text + repr(seen.recorded)


def test_a_person_approves_with_their_own_token_on_their_own_order() -> None:
    forge = PersonForge()
    fetch, _asked = person_secret([PERSON_TOKEN])
    with (
        writer_with_owner_pool(forge) as (socket, _seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, Verb.APPROVE, _as_person(Verb.APPROVE, OWN_ORDER))

    assert (response.status_code, response.json()["status"]) == (200, 201)
    assert forge.landed == [("POST", "notes"), ("POST", "approve")]
    assert {token for _method, _url, token, _body in forge.writes} == {PERSON_TOKEN}
    assert forge.approvers == [(PERSON, APPROVED_AT)]


def test_a_person_cannot_approve_with_a_pending_draft_in_their_own_account() -> None:
    forge = PersonForge(draft_notes=[{"id": 2, "note": "Please cover the empty input."}])
    fetch, _asked = person_secret([PERSON_TOKEN])
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, Verb.APPROVE, _as_person(Verb.APPROVE, OWN_ORDER))

    assert response.status_code == 403
    assert "publish or remove all draft notes" in response.json()["refused"]
    assert [identity for url, identity in forge.reads if "/draft_notes" in url] == [PERSON_TOKEN]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [("approve", "refused")]


NO_OWN_ORDER = {
    "no order at all": BOT_SIDE,
    "another person's order": replace(BOT_SIDE, ordered_by=(gitlab_person("someone-else"),)),
    "the bare handle, not the GitLab login": replace(BOT_SIDE, ordered_by=(PERSON,)),
}


@pytest.mark.parametrize("verb", [Verb.NOTE, Verb.APPROVE, Verb.MERGE])
@pytest.mark.parametrize("colleague", NO_OWN_ORDER.values(), ids=NO_OWN_ORDER)
def test_nothing_is_done_in_a_persons_name_without_their_own_order(verb: Verb, colleague: ColleagueFacts) -> None:
    forge = PersonForge(approvers=[("a-colleague", APPROVED_AT)] if verb is Verb.MERGE else [])
    fetch, _asked = person_secret([PERSON_TOKEN])
    with (
        writer_with_owner_pool(forge) as (socket, seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, verb, _as_person(verb, colleague))

    assert response.status_code == 403
    assert f"{PERSON} gave no live order" in response.json()["refused"]
    assert forge.writes == []
    assert [(row.kind, row.status) for row in seen.recorded] == [(verb.value, "refused")]
    assert PERSON_TOKEN not in response.text


def test_the_factory_never_posts_a_note_in_the_pool_holders_name_without_their_order() -> None:
    forge = CountingForge()
    with writer_with_owner_pool(forge) as (socket, _seen):
        response = post_verb(socket, Verb.NOTE, request(Verb.NOTE).as_body())

    assert response.status_code == 403
    assert "gave no live order to post_comment" in response.json()["refused"]
    assert forge.writes == []
    assert POOL_TOKEN not in response.text


def test_a_removed_token_stops_the_very_next_verb() -> None:
    forge = PersonForge()
    gone = SecretUnreadableError("gcloud exited 1 (not_found)", NOT_FOUND)
    fetch, asked = person_secret([PERSON_TOKEN, gone])
    with (
        writer_with_owner_pool(forge) as (socket, _seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        first = post_verb(socket, Verb.NOTE, _as_person(Verb.NOTE, OWN_ORDER, note="First."))
        second = post_verb(socket, Verb.NOTE, _as_person(Verb.NOTE, OWN_ORDER, note="Second."))

    assert first.json()["status"] == 201
    assert second.status_code == 403
    assert "could not establish an approving identity" in second.json()["refused"]
    assert forge.landed == [("POST", "notes")]
    assert asked == [CONTAINER, CONTAINER]


def test_a_token_without_api_reads_and_pushes_but_acts_in_nobodys_name() -> None:
    forge = PersonForge(scopes=("read_repository", "write_repository"))
    fetch, _asked = person_secret([PERSON_TOKEN])
    with (
        writer_with_owner_pool(forge) as (socket, _seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, Verb.APPROVE, _as_person(Verb.APPROVE, OWN_ORDER))

    assert response.status_code == 403
    assert "could not establish an approving identity" in response.json()["refused"]
    assert forge.writes == []


RESIGNED = {
    "a receipt signed for another act": ({"verb": Verb.APPROVE.value}, "the receipt is for approve, not note"),
    "a receipt signed for another text": ({"text": text_digest("Another text.")}, "another text than the note asked"),
}


@pytest.mark.parametrize(("claimed", "reason"), RESIGNED.values(), ids=RESIGNED)
def test_a_note_acts_only_on_the_act_and_the_text_its_receipt_was_signed_for(
    claimed: dict[str, object], reason: str
) -> None:
    forge = PersonForge()
    fetch, _asked = person_secret([PERSON_TOKEN])
    asked = OwnerRequest(Verb.NOTE, FACTORY, 593, forge.head, PERSON)
    asked = signed(replace(asked, note="A finding."), Receipts(REVIEW, CLEAR, OWN_ORDER), **claimed)
    with (
        writer_with_owner_pool(forge) as (socket, _seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        response = post_verb(socket, Verb.NOTE, asked.as_body())

    assert response.status_code == 403
    assert reason in response.json()["refused"]
    assert forge.writes == []
