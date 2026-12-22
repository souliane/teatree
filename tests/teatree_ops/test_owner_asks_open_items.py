"""An open item a run's result names becomes an obligation on the ledger; no session to-do row is written."""

from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.core.models import Session, SessionTodo, Task
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_vocabulary import AskOrigin, AskSource
from tests._owner_ask_kit import ONE_CHANGELOG_REQUEST, OwnerWithTheLoopOnTestCase, owner_says, tick
from tests.factories import TicketFactory


class TestAnOpenItemOfAResultIsAnObligation(OwnerWithTheLoopOnTestCase):
    def _task(self) -> Task:
        ticket = TicketFactory(overlay="t3-teatree")
        session = Session.objects.create(ticket=ticket, agent_id="coordinating")
        return Task.objects.create(ticket=ticket, session=session, phase="coordinating")

    def test_the_result_names_the_ledger_row_and_no_session_todo_row_is_written(self) -> None:
        task = self._task()
        result = {"summary": "x", "open_items": [{"what": "chase the review"}, {"what": "file it", "id": "TODO-7"}]}

        record_reactive_envelopes(task, result, phase="coordinating")

        ask = OwnerAsk.objects.get()
        assert result["open_items"] == [
            {"what": "chase the review", "id": f"ask:{ask.pk}"},
            {"what": "file it", "id": "TODO-7"},
        ]
        assert (ask.origin, ask.source, ask.requester, ask.ticket_id) == (
            AskOrigin.PEER,
            AskSource.OBLIGATION,
            f"task:{task.pk}",
            task.ticket_id,
        )
        assert ask.in_force_version().text == "chase the review"
        assert not SessionTodo.objects.exists()

    def test_an_item_that_repeats_the_owners_words_stays_unfiled_and_the_next_item_is_filed(self) -> None:
        owner_says(ONE_CHANGELOG_REQUEST)
        task = self._task()
        result = {"summary": "x", "open_items": [{"what": ONE_CHANGELOG_REQUEST}, {"what": "chase the review"}]}

        record_reactive_envelopes(task, result, phase="coordinating")

        ask = OwnerAsk.objects.get()
        assert result["open_items"] == [
            {"what": ONE_CHANGELOG_REQUEST},
            {"what": "chase the review", "id": f"ask:{ask.pk}"},
        ]

    def test_the_same_result_recorded_twice_files_one_obligation(self) -> None:
        task = self._task()

        record_reactive_envelopes(task, {"open_items": [{"what": "chase the review"}]}, phase="coordinating")
        record_reactive_envelopes(task, {"open_items": [{"what": "chase the review"}]}, phase="coordinating")

        assert OwnerAsk.objects.count() == 1

    def test_the_next_tick_gives_the_item_its_worker(self) -> None:
        task = self._task()
        record_reactive_envelopes(task, {"open_items": [{"what": "chase the review"}]}, phase="coordinating")

        tick()

        ask = OwnerAsk.objects.get()
        assert ask.task_id is not None
