"""A restate settles what it read: facts that settle the ask deliver it, and unchanged facts get no second run."""

import datetime as dt
import tempfile
from collections.abc import Mapping
from itertools import count
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.core.management.base import CommandError
from django.utils import timezone

from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.agents.result_schema_restating import RESTATED_FACTS_KEY
from teatree.config.loader import clone_root
from teatree.core.models import PullRequest, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import DispatchOutcome, OwnerAskDispatch, worker_brief
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, EventKind, RefKind
from teatree.owner_asks import restated_facts
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError, ScannerErrorClass
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._declared_repos import declaring, entry
from tests._owner_aliases import register_owner_aliases
from tests._owner_ask_kit import (
    OwnerWithTheLoopOnTestCase,
    asks,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    owner_dm,
    owner_proof,
    raised_obligation,
    says_and_files,
    summary_of,
    tick,
)

_FACTORY_REPO = "example-factory"
_FACTORY_PROJECT = "example-group/tooling/example-factory"
FACTORY_MR = f"https://gitlab.com/{_FACTORY_PROJECT}/-/merge_requests/9"
PRODUCT_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/9"
OPEN_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
BROKEN_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/13"
ELSEWHERE_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/14"
HEAD = "b" * 40
MERGE_SHA = "c" * 40
GENERATION = "d" * 40
_TOKEN = ForgeTokenResolution(
    credential="gitlab_token", overlay_name=FACTORY_OVERLAY, state=ForgeTokenState.TOKEN, token="fixture-read-access"
)
_TICKETS = count(1)


def restated(*refs: tuple[str, str], delivered: bool) -> dict[str, object]:
    return {"read": [{"kind": kind, "ref": ref} for kind, ref in refs], "delivered": delivered}


def _workspace() -> Path:
    root = clone_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def workers(ask: OwnerAsk) -> int:
    return OwnerAskDispatch.objects.filter(ask=ask).count()


class RestateTestCase(OwnerWithTheLoopOnTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry(_FACTORY_REPO, _FACTORY_PROJECT)], factory_repo=_FACTORY_REPO))
        merged = {"state": "merged", "merge_commit_sha": MERGE_SHA, "sha": HEAD}
        self.merge_requests: dict[str, Mapping[str, str]] = {
            PRODUCT_MR: merged,
            FACTORY_MR: merged,
            OPEN_MR: {"state": "opened", "sha": HEAD},
            ELSEWHERE_MR: merged,
        }
        for module in ("conditions", "verify"):
            self.enterContext(patch(f"teatree.owner_asks.{module}.resolve_url_token", return_value=_TOKEN))
            self.enterContext(patch(f"teatree.owner_asks.{module}.read_merge_request", side_effect=self._read))
        self.missing: Mock = self.enterContext(patch("teatree.owner_asks.conditions.commits_not_in", return_value=[]))
        self.enterContext(patch("teatree.owner_asks.conditions.current_generation", return_value=GENERATION))

    def _read(self, url: str, **_forge: str) -> Mapping[str, str]:
        if url == BROKEN_MR:
            msg = "the forge client broke on an answer it did not expect"
            raise RuntimeError(msg)
        if (answer := self.merge_requests.get(url)) is None:
            raise ScannerError(scanner="forge", error_class=ScannerErrorClass.NETWORK, detail=f"{url} did not answer")
        return answer

    def ticketed_ask(self, text: str, *merge_requests: str) -> OwnerAsk:
        """An owner ask whose linked ticket holds *merge_requests*, recorded as still in review."""
        ticket = Ticket.objects.create(
            issue_url=f"https://gitlab.com/example-group/example-product/-/issues/{next(_TICKETS)}"
        )
        for url in merge_requests:
            PullRequest.objects.create(
                ticket=ticket,
                url=url,
                repo="example-group/example-product",
                iid=url.rsplit("/", 1)[-1],
                state=PullRequest.State.REVIEW_REQUESTED,
            )
        return says_and_files(text, ticket=ticket)

    def asked_in_a_direct_message(self, words: str) -> OwnerAsk:
        """A ticketless owner ask filed from the owner's own direct message."""
        message = OwnerAskMessage.objects.get(
            pending_chat_injection=owner_dm(f"17300{next(_TICKETS):05}.000100", text=words)
        )
        return message.file(summary=summary_of(words))

    def restate(self, ask: OwnerAsk, facts: Mapping[str, object] | None) -> dict[str, object]:
        tick()
        return self.finish(ask, facts)

    def finish(self, ask: OwnerAsk, facts: Mapping[str, object] | None) -> dict[str, object]:
        worker = OwnerAskDispatch.objects.filter(ask=ask).latest("pk").task
        result: dict[str, object] = {"summary": "read what the ask needs; read-only, nothing written"}
        if facts is not None:
            result[RESTATED_FACTS_KEY] = dict(facts)
        worker.claim(claimed_by="loop")
        worker.complete_with_attempt(result=result)
        return result


class TestARestateWhoseFactsSettleTheAskDeliversIt(RestateTestCase):
    def test_an_owner_ask_a_merged_merge_request_settles_is_delivered_on_its_read_back_by_the_first_restate(
        self,
    ) -> None:
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        result = self.restate(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))

        tick()
        tick()

        ask.refresh_from_db()
        delivered = ask.events.get(kind=EventKind.TRANSITION, to_state=AskState.DELIVERED)
        assert (ask.state, workers(ask)) == (AskState.DELIVERED, 1)
        assert (delivered.actor, delivered.ref_kind, delivered.ref, delivered.observed) == (
            Actor.RESTATE,
            RefKind.FORGE_MR,
            PRODUCT_MR,
            f"merged@{HEAD[:12]}",
        )
        assert validate_result_keys(result) == ""

    def test_an_obligation_a_report_in_the_workspace_settles_is_delivered_and_closed_on_the_same_tick(self) -> None:
        report = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_workspace()))) / "report.md"
        report.write_text("the stale review branch is rebased\n", encoding="utf-8")
        obligation = raised_obligation()
        self.restate(obligation, restated(("file", str(report)), delivered=True))

        out = tick()

        obligation.refresh_from_db()
        assert (obligation.state, workers(obligation)) == (AskState.ACKNOWLEDGED, 1)
        assert f"closed=[{obligation.pk}]" in out

    def test_a_factory_merge_not_yet_deployed_is_delivered_by_a_later_tick_with_no_second_restate(self) -> None:
        self.missing.return_value = [MERGE_SHA]
        ask = self.ticketed_ask("Tell me once the factory change is live.", FACTORY_MR)
        self.restate(ask, restated(("forge_mr", FACTORY_MR), delivered=True))

        tick()
        tick()
        ask.refresh_from_db()
        assert (ask.state, workers(ask)) == (AskState.ASKED, 1)

        self.missing.return_value = []
        tick()

        ask.refresh_from_db()
        assert (ask.state, workers(ask)) == (AskState.DELIVERED, 1)

    def test_the_restate_itself_may_deliver_it_on_a_merged_merge_request_before_any_reading_is_confirmed(
        self,
    ) -> None:
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        for state in (AskState.PLANNED, AskState.IN_FLIGHT):
            ask.advance(state, Evidence(RefKind.NOTE, "read the merge request"), actor=Actor.AGENT)

        asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", PRODUCT_MR, "--to", "delivered")

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED


class TestTheDecisionModelReadsARestatesClaimBesideWhatItReadBack(RestateTestCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases("example-group")

    def test_his_ask_is_read_with_each_reference_as_the_loop_read_it_back(self) -> None:
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        lead = "An earlier request and what has been delivered since:"

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            self.restate(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))
            tick()
            tick()

        ask.refresh_from_db()
        assert [body["state"] for body in model.bodies if body["state"].startswith(lead)] == [
            f"{lead}\nThe request: {ask.title}\nRead since:\nforge_mr {PRODUCT_MR}: merged@{HEAD[:12]}"
        ]
        rows = [row for row in recorded_rows() if row["kind"] == "repeat_work_delivered"]
        assert [(row["llm_choice"], row["used"]) for row in rows] == [(1, "llm")]

    def test_a_merge_request_outside_his_namespace_is_left_out_of_what_is_read(self) -> None:
        outside = "https://gitlab.com/another-group/their-product/-/merge_requests/5"
        self.merge_requests[outside] = {"state": "merged", "merge_commit_sha": MERGE_SHA, "sha": HEAD}
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            self.restate(ask, restated(("forge_mr", outside), ("forge_mr", PRODUCT_MR), delivered=True))
            tick()
            tick()

        sent = [body["state"] for body in model.bodies if body["state"].startswith("An earlier request")]
        assert len(sent) == 1
        assert PRODUCT_MR in sent[0]
        assert "another-group" not in sent[0]

    def test_an_outside_merge_request_written_without_its_scheme_is_left_out_too(self) -> None:
        outside = "gitlab.com/another-group/their-product/-/merge_requests/5"
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            self.restate(ask, restated(("forge_mr", outside), ("forge_mr", PRODUCT_MR), delivered=True))
            tick()
            tick()

        sent = [body["state"] for body in model.bodies if body["state"].startswith("An earlier request")]
        assert len(sent) == 1
        assert "another-group" not in sent[0]


class TestARestateThatFoundNothingToChangeIsNotRepeatedOnTheSameFacts(RestateTestCase):
    def test_no_second_restate_across_ticks_and_both_requeues_and_no_new_card(self) -> None:
        for number, facts in enumerate((None, restated(("forge_mr", OPEN_MR), delivered=False))):
            with self.subTest(facts=facts):
                ask = filed_ask(f"Check whether the review of change {number} is finished.")
                self.restate(ask, facts)
                cards = DeferredQuestion.objects.count()

                tick()
                tick()
                OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=25))
                tick()
                ask.refresh_from_db()
                assert ask.requeue_as_stalled(since=timezone.now() - dt.timedelta(hours=1)) is not None
                tick()
                tick()

                ask.refresh_from_db()
                assert ask.events.filter(kind=EventKind.STALE).count() == 1
                assert workers(ask) == 1
                assert Task.objects.filter(ticket__issue_url__endswith=f"#owner-ask={ask.pk}").count() == 1
                assert DeferredQuestion.objects.count() == cards
                assert not ask.events.filter(ref=OPEN_MR).exists()


class TestAFactChangeStartsTheNextRestate(RestateTestCase):
    def held_ask(self) -> tuple[OwnerAsk, PullRequest]:
        number = next(_TICKETS)
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/example-group/example-product/-/issues/{number}")
        ask = says_and_files(f"Tell me once ticket {number} is reviewed.", ticket=ticket)
        review = PullRequest.objects.create(
            ticket=ticket,
            url=f"https://gitlab.com/example-group/example-product/-/merge_requests/{100 + number}",
            repo="example-group/example-product",
            iid=str(100 + number),
            state=PullRequest.State.REVIEW_REQUESTED,
        )
        self.restate(ask, restated(("forge_mr", OPEN_MR), delivered=False))
        tick()
        tick()
        assert workers(ask) == 1
        assert restated_facts.hold(ask).held
        return ask, review

    def test_a_review_finished_on_the_linked_ticket_starts_it(self) -> None:
        ask, review = self.held_ask()

        PullRequest.objects.filter(pk=review.pk).update(state=PullRequest.State.APPROVED)
        tick()

        assert workers(ask) == 2

    def test_a_new_head_on_a_merge_request_the_restate_read_starts_it(self) -> None:
        ask, _review = self.held_ask()

        self.merge_requests[OPEN_MR] = {"state": "opened", "sha": "e" * 40}
        tick()

        assert workers(ask) == 2

    def test_the_owner_asking_again_starts_it(self) -> None:
        ask, _review = self.held_ask()

        says_and_files("Tell me once the review is finished, please.", ask=ask)
        tick()

        assert workers(ask) == 2

    def test_a_merge_request_that_cannot_be_read_now_is_no_change_and_the_tick_names_it(self) -> None:
        ask, _review = self.held_ask()

        del self.merge_requests[OPEN_MR]
        out = tick()

        assert workers(ask) == 1
        assert f"UNREADABLE ask:{ask.pk}" in out
        assert OPEN_MR in out


class TestWhatTheLoopReadsFromARestate(RestateTestCase):
    def test_only_a_restating_worker_is_told_to_name_what_it_read(self) -> None:
        assert RESTATED_FACTS_KEY in worker_brief(filed_ask())
        assert RESTATED_FACTS_KEY not in worker_brief(confirmed(filed_ask("Ship the changelog.")))

    def test_restated_facts_of_the_wrong_shape_are_no_facts_and_hold_the_ask(self) -> None:
        shapes = ({"read": "every merge request", "delivered": "yes"}, {"read": [PRODUCT_MR, {"kind": "note"}]})
        for number, shape in enumerate(shapes):
            with self.subTest(shape=shape):
                ask = filed_ask(f"Read the state of change {number} and report.")
                self.restate(ask, shape)

                tick()
                tick()

                ask.refresh_from_db()
                assert (ask.state, workers(ask)) == (AskState.ASKED, 1)

    def test_a_restate_that_found_an_ask_done_the_owner_withdrew_meanwhile_delivers_nothing(self) -> None:
        ask = filed_ask()
        tick()
        with core_agrees_on_the_owner():
            ask.withdraw(owner_proof())
        self.finish(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))

        tick()

        ask.refresh_from_db()
        assert ask.state == AskState.WITHDRAWN
        assert not ask.events.filter(to_state=AskState.DELIVERED).exists()
        assert OwnerAskDispatch.objects.get(ask=ask).outcome == DispatchOutcome.DONE

    def test_a_merge_that_reads_unmerged_during_the_walk_leaves_the_ask_unmoved_and_a_later_tick_delivers_it(
        self,
    ) -> None:
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        self.restate(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))
        answers = iter([self.merge_requests[PRODUCT_MR]])

        def merged_once(*_url: str, **_forge: str) -> Mapping[str, str]:
            return next(answers, {"state": "opened", "sha": HEAD})

        with (
            patch("teatree.owner_asks.conditions.read_merge_request", side_effect=merged_once),
            self.assertLogs("teatree.owner_asks.restated_facts", "ERROR"),
        ):
            tick()

        ask.refresh_from_db()
        row = OwnerAskDispatch.objects.get(ask=ask)
        assert (ask.state, row.outcome) == (AskState.ASKED, DispatchOutcome.UNCHANGED)
        assert f"state {AskState.ASKED}" in row.facts["ledger"]

        tick()

        ask.refresh_from_db()
        assert (ask.state, workers(ask)) == (AskState.DELIVERED, 1)


class TestTheLoopReadsOnlyWhatARunMayPointItAt(RestateTestCase):
    def test_a_file_outside_the_workspace_is_not_read_nor_delivered_on_and_the_tick_names_it(self) -> None:
        report = Path(self.enterContext(tempfile.TemporaryDirectory())) / "report.md"
        report.write_text("the stale review branch is rebased\n", encoding="utf-8")
        obligation = raised_obligation()
        self.restate(obligation, restated(("file", str(report)), delivered=True))

        out = tick()
        tick()

        obligation.refresh_from_db()
        assert (obligation.state, workers(obligation)) == (AskState.ASKED, 1)
        assert f"UNREADABLE ask:{obligation.pk}" in out
        assert "outside the workspace" in out

    def test_a_restate_whose_facts_break_the_reader_is_held_and_the_tick_still_settles_the_others(self) -> None:
        broken, settled = filed_ask("Is change 13 merged?"), self.ticketed_ask("Is change 9 merged?", PRODUCT_MR)
        tick()
        self.finish(broken, restated(("forge_mr", BROKEN_MR), delivered=True))
        self.finish(settled, restated(("forge_mr", PRODUCT_MR), delivered=True))

        with self.assertLogs("teatree.owner_asks.restated_facts", "ERROR"):
            out = tick()
        tick()

        broken.refresh_from_db()
        settled.refresh_from_db()
        assert (settled.state, workers(settled)) == (AskState.DELIVERED, 1)
        assert (broken.state, workers(broken)) == (AskState.ASKED, 1)
        assert OwnerAskDispatch.objects.get(ask=broken).outcome == DispatchOutcome.UNCHANGED
        assert f"UNREADABLE ask:{broken.pk}" in out


class TestOnlyFactsThatBelongToTheAskDeliverIt(RestateTestCase):
    def test_a_merged_merge_request_of_no_ticket_of_the_ask_delivers_nothing_and_the_ask_is_held(self) -> None:
        owners = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        obligation = raised_obligation("Re-review change 9 once it is rebased.")
        for ask in (owners, obligation):
            with self.subTest(ask=ask.raised_by):
                self.restate(ask, restated(("forge_mr", ELSEWHERE_MR), delivered=True))

                tick()
                tick()

                ask.refresh_from_db()
                assert (ask.state, workers(ask)) == (AskState.ASKED, 1)
                assert not ask.events.filter(kind=EventKind.TRANSITION).exists()

    def test_a_file_never_delivers_an_owner_ask_on_a_restates_word(self) -> None:
        report = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_workspace()))) / "report.md"
        report.write_text("the status is green\n", encoding="utf-8")
        ask = filed_ask("Tell me whether the status is green.")
        self.restate(ask, restated(("file", str(report)), delivered=True))

        tick()
        tick()

        ask.refresh_from_db()
        assert (ask.state, workers(ask)) == (AskState.ASKED, 1)

    def test_before_the_yes_a_merge_request_of_no_ticket_of_the_ask_is_refused_as_its_delivery(self) -> None:
        ask = self.ticketed_ask("Tell me once change 9 is merged.", PRODUCT_MR)
        for state in (AskState.PLANNED, AskState.IN_FLIGHT):
            ask.advance(state, Evidence(RefKind.NOTE, "read the merge request"), actor=Actor.AGENT)

        with pytest.raises(CommandError, match=r"refused.*not confirmed"):
            asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", ELSEWHERE_MR, "--to", "delivered")

        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT


class TestATicketlessAskIsBoundToTheMergeRequestsItsOwnerNamed(RestateTestCase):
    def test_a_merged_merge_request_the_owner_named_delivers_it(self) -> None:
        named = (f"Tell me once {PRODUCT_MR} is merged.", "Tell me once example-group/example-product!9 is merged.")
        for words in named:
            with self.subTest(words=words):
                ask = self.asked_in_a_direct_message(words)
                self.restate(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))

                tick()

                ask.refresh_from_db()
                assert (ask.state, workers(ask)) == (AskState.DELIVERED, 1)

    def test_a_merged_merge_request_the_owner_did_not_name_delivers_nothing_and_the_ask_is_held(self) -> None:
        for words in ("Tell me once the review is finished.", f"Tell me once {ELSEWHERE_MR} is merged."):
            with self.subTest(words=words):
                ask = self.asked_in_a_direct_message(words)
                self.restate(ask, restated(("forge_mr", PRODUCT_MR), delivered=True))

                tick()
                tick()

                ask.refresh_from_db()
                assert (ask.state, workers(ask)) == (AskState.ASKED, 1)
