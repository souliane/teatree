"""An owner ask a merge request evidences is delivered only once the merge is in, and deployed for the factory's repo."""

import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.ops.models.owner_ask import Evidence, OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, RefKind
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._declared_repos import declaring, entry
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase, ask_in, asks, confirmed

_FACTORY_REPO = "example-factory"
_FACTORY_PROJECT = "example-group/tooling/example-factory"
FACTORY_MR = f"https://gitlab.com/{_FACTORY_PROJECT}/-/merge_requests/9"
PRODUCT_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/9"
MERGE_SHA = "c" * 40
GENERATION = "d" * 40
_CREDENTIAL = "fixture-read-access"
_TOKEN = ForgeTokenResolution(
    credential="gitlab_token", overlay_name=FACTORY_OVERLAY, state=ForgeTokenState.TOKEN, token=_CREDENTIAL
)


class TestAMergeRequestDeliversAnOwnerAskOnlyOnceItIsIn(OwnerWithTheLoopOnTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry(_FACTORY_REPO, _FACTORY_PROJECT)], factory_repo=_FACTORY_REPO))
        for module in ("conditions", "verify"):
            self.enterContext(patch(f"teatree.owner_asks.{module}.resolve_url_token", return_value=_TOKEN))
        self.merge_request = {"state": "merged", "merge_commit_sha": MERGE_SHA, "sha": "b" * 40}
        for module in ("conditions", "verify"):
            self.enterContext(
                patch(
                    f"teatree.owner_asks.{module}.read_merge_request",
                    side_effect=lambda *_args, **_kwargs: self.merge_request,
                )
            )
        self.missing: Mock = self.enterContext(patch("teatree.owner_asks.conditions.commits_not_in", return_value=[]))
        self.enterContext(patch("teatree.owner_asks.conditions.current_generation", return_value=GENERATION))

    def _deliver_on(self, url: str) -> OwnerAsk:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", url, "--to", "delivered")
        ask.refresh_from_db()
        return ask

    def test_a_merge_that_is_in_the_deployed_generation_delivers_it(self) -> None:
        assert self._deliver_on(FACTORY_MR).state == AskState.DELIVERED

    def test_a_merge_the_deployed_generation_lacks_does_not_deliver_it_and_says_what_was_read(self) -> None:
        self.missing.return_value = [MERGE_SHA]
        ask = confirmed(ask_in(AskState.IN_FLIGHT))

        with pytest.raises(CommandError, match=r"merged_deployed_read_back read .* is not in generation"):
            asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", FACTORY_MR, "--to", "delivered")

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT

    def test_a_merge_request_nobody_merged_does_not_deliver_it(self) -> None:
        self.merge_request = {"state": "opened", "sha": "b" * 40}
        ask = confirmed(ask_in(AskState.IN_FLIGHT))

        with pytest.raises(CommandError, match="merge request opened"):
            asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", FACTORY_MR, "--to", "delivered")

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT

    def test_a_merge_in_another_repository_needs_the_merge_alone_since_no_generation_of_it_is_deployed_here(
        self,
    ) -> None:
        self.missing.return_value = [MERGE_SHA]

        assert self._deliver_on(PRODUCT_MR).state == AskState.DELIVERED
        self.missing.assert_not_called()

    def test_evidence_that_moves_nothing_is_recorded_whatever_the_merge_request_reads(self) -> None:
        self.merge_request = {"state": "opened", "sha": "b" * 40}
        ask = confirmed(ask_in(AskState.IN_FLIGHT))

        asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", FACTORY_MR)

        ask.refresh_from_db()
        assert (ask.state, ask.events.filter(ref=FACTORY_MR).count()) == (AskState.IN_FLIGHT, 1)

    def _import_delivered_on(self, url: str) -> OwnerAsk:
        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ledger.json"
        row = {
            "text": "Keep one changelog for all the changes of this week.",
            "summary": "sum: one changelog",
            "state": "delivered",
            "evidence": [{"kind": "forge_mr", "ref": url}],
        }
        ledger.write_text(json.dumps({"asks": [row]}))
        call_command("asks", "import", "--file", str(ledger))
        return OwnerAsk.objects.get()

    def test_an_imported_row_reaches_delivered_on_a_merge_the_deployed_generation_holds(self) -> None:
        assert self._import_delivered_on(FACTORY_MR).state == AskState.DELIVERED

    def test_an_imported_row_stays_in_flight_when_the_deployed_generation_lacks_the_merge(self) -> None:
        self.missing.return_value = [MERGE_SHA]

        ask = self._import_delivered_on(FACTORY_MR)

        assert ask.state == AskState.IN_FLIGHT
        assert ask.events.filter(ref="ledger", observed__contains="read back as delivered").exists()

    def test_an_imported_row_stays_in_flight_on_a_merge_request_nobody_merged(self) -> None:
        self.merge_request = {"state": "opened", "sha": "b" * 40}

        assert self._import_delivered_on(FACTORY_MR).state == AskState.IN_FLIGHT

    def test_an_imported_row_in_another_repository_is_delivered_on_the_merge_alone(self) -> None:
        self.missing.return_value = [MERGE_SHA]

        assert self._import_delivered_on(PRODUCT_MR).state == AskState.DELIVERED

    def test_the_public_model_refuses_an_unmerged_request_without_recording_delivery(self) -> None:
        self.merge_request = {"state": "opened", "sha": "b" * 40}
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        before = list(ask.events.values())

        with pytest.raises(OwnerAskError, match="merge request opened"):
            ask.advance(
                AskState.DELIVERED, Evidence(RefKind.FORGE_MR, PRODUCT_MR, "read by the worker"), actor=Actor.AGENT
            )

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT
        assert list(ask.events.values()) == before

    def test_the_public_model_refuses_a_factory_merge_absent_from_the_deployed_generation(self) -> None:
        self.missing.return_value = [MERGE_SHA]
        ask = confirmed(ask_in(AskState.IN_FLIGHT))

        with pytest.raises(OwnerAskError, match="is not in generation"):
            ask.advance(
                AskState.DELIVERED, Evidence(RefKind.FORGE_MR, FACTORY_MR, "read by the worker"), actor=Actor.AGENT
            )

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT

    def test_the_public_model_accepts_a_factory_merge_read_back_in_the_deployed_generation(self) -> None:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))

        ask.advance(AskState.DELIVERED, Evidence(RefKind.FORGE_MR, FACTORY_MR, "read by the worker"), actor=Actor.AGENT)

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED

    def test_an_unavailable_delivery_checker_cannot_turn_a_merge_into_delivery(self) -> None:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        before = list(ask.events.values())

        with (
            patch("teatree.core.modelkit.gate_registry.get_resolver", side_effect=KeyError("not registered")),
            pytest.raises(OwnerAskError, match=r"delivery.*unavailable"),
        ):
            ask.advance(
                AskState.DELIVERED, Evidence(RefKind.FORGE_MR, FACTORY_MR, "read by the worker"), actor=Actor.AGENT
            )

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT
        assert list(ask.events.values()) == before
