"""A person's own note goes from the worker through the writer once per order, and only on that person's own order."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.approvals.person_act import PersonAct
from teatree.approvals.person_orders import OrderMissingError
from teatree.core.models import OnBehalfApproval
from teatree.core.models.operator_identity import OperatorIdentity, verified_identity
from teatree.forge_writer.owner_request import OwnerRequest, Verb
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from tests._fake_gitlab_merge_request import HEAD
from tests._owner_verb_kit import FACTORY, readable_merge_requests, receipt_keys, writer_with_owner_pool
from tests._person_lane_kit import PERSON, PERSON_TOKEN, PersonForge, person_secret

IID = 593
TARGET = f"{FACTORY}!{IID}"
NOTE = OwnerRequest(Verb.NOTE, FACTORY, IID, HEAD, PERSON, note="A finding.")


@contextmanager
def person_writer(forge: PersonForge) -> Generator[PersonAct]:
    fetch, _asked = person_secret([PERSON_TOKEN])
    with (
        writer_with_owner_pool(forge) as (socket, _seen),
        patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=fetch),
    ):
        yield PersonAct(ForgeWriterRelay(socket))


def live_orders() -> int:
    return OnBehalfApproval.objects.filter(target=TARGET, consumed_at__isnull=True).count()


class TestAPersonsOwnNote(TestCase):
    def setUp(self) -> None:
        user = get_user_model().objects.create(username=PERSON)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle=PERSON)
        OperatorIdentity.objects.create(user=user, platform="slack", handle="U-PERSON")

    def test_it_lands_once_with_their_token_and_spends_their_order(self) -> None:
        OnBehalfApproval.record(TARGET, "post_comment", "slack:U-PERSON")
        forge = PersonForge()
        with person_writer(forge) as act, verified_identity("slack:U-PERSON"):
            landed = act.perform(NOTE)
            with pytest.raises(OrderMissingError):
                act.perform(replace(NOTE, note="A second finding."))

        assert landed.status_code == 201
        assert [(token, body) for _method, _url, token, body in forge.writes] == [
            (PERSON_TOKEN, {"body": "A finding."})
        ]
        assert live_orders() == 0

    def test_an_order_typed_for_them_by_someone_else_selects_no_token(self) -> None:
        OnBehalfApproval.record(TARGET, "post_comment", f"gitlab:{PERSON}")
        forge = PersonForge()
        with person_writer(forge) as act, pytest.raises(OrderMissingError):
            act.perform(NOTE)

        assert forge.writes == []
        assert live_orders() == 1

    def test_a_refused_act_gives_their_order_back(self) -> None:
        OnBehalfApproval.record(TARGET, "post_comment", "slack:U-PERSON")
        forge = PersonForge(scopes=("read_repository", "write_repository"))
        with (
            person_writer(forge) as act,
            verified_identity("slack:U-PERSON"),
            pytest.raises(ForgeWriterRefusedError, match="could not establish an approving identity"),
        ):
            act.perform(NOTE)

        assert forge.writes == []
        assert live_orders() == 1

    def test_an_act_that_began_sending_keeps_their_order_spent(self) -> None:
        OnBehalfApproval.record(TARGET, "post_comment", "slack:U-PERSON")
        forge = PersonForge(drops_answers=True)
        with person_writer(forge) as act, verified_identity("slack:U-PERSON"):
            answered = act.perform(NOTE)

        assert answered.status_code == httpx.codes.GATEWAY_TIMEOUT
        assert "stopped after it began sending" in answered.text
        assert len(forge.writes) == 1
        assert live_orders() == 0

    def test_the_order_is_spent_before_the_writer_is_asked(self) -> None:
        OnBehalfApproval.record(TARGET, "post_comment", "slack:U-PERSON")
        seen: list[int] = []

        def asking(_request: OwnerRequest) -> httpx.Response:
            seen.append(live_orders())
            raise httpx.ConnectError(TARGET)

        relay = ForgeWriterRelay("/nonexistent")
        with (
            readable_merge_requests(),
            receipt_keys(),
            patch.object(ForgeWriterRelay, "owner_verb", side_effect=asking),
            verified_identity("slack:U-PERSON"),
            pytest.raises(httpx.ConnectError),
        ):
            PersonAct(relay).perform(NOTE)

        assert seen == [0]
        assert live_orders() == 0
