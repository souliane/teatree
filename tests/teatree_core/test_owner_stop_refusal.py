import itertools

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.result_schema import required_evidence_for_phase
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind
from teatree.core.models import DeferredQuestion, Session, Task, TaskAttempt, Ticket
from teatree.loop.stuck_ticket_redispatch import redispatch_stuck_tickets
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._routed_dispatch_kit import admit_route_fallback_loop

CORRECTIVE_MARKER = "[auto-corrective-retry]"
PHASES = ("coding", "testing", "shipping", "planning", "reviewing")
QUESTION = "Should the library bump wait for the upstream fix?"
LATER_QUESTION = "Is ticket 24 still waiting on the upstream fix?"
TOO_MANY_FACTS = ["one fact.", "two facts.", "three facts.", "four facts.", "five facts."]
_ticket_numbers = itertools.count(1)


def owner_stop(
    question: str = QUESTION, *, checked: list[str] | None = None, options: list[dict[str, object]] | None = None
) -> dict[str, object]:
    return {
        "summary": "stopped for the owner",
        "needs_user_input": True,
        "user_input_reason": question,
        "user_input_kind": AdminDecision.ARCHITECTURE.value,
        "user_input_checked": checked or ["The bump is already merged upstream."],
        "user_input_card": {
            "why": "Only the owner can weigh the risk of waiting against the risk of taking it now.",
            "blocker": "Both choices are safe, and they differ only in how soon the fix arrives.",
            "options": options
            or [
                {"label": "Wait", "description": "I keep the old version until the fix lands.", "recommended": True},
                {"label": "Take it", "description": "I use the new version at once."},
            ],
        },
    }


class _RefusedCardFixture(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        self.ticket = self._new_ticket()

    @staticmethod
    def _new_ticket() -> Ticket:
        return Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            short_description="Upgrade the factory hooks",
        )

    def _claimed(self, phase: str) -> Task:
        task = Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase=phase)
        task.claim(claimed_by="loop-slot")
        return Task.objects.get(pk=task.pk)

    def _refused(self, phase: str, stop: dict[str, object] | None = None) -> Task:
        task = self._claimed(phase)
        record_result_envelope(task, stop or owner_stop(checked=TOO_MANY_FACTS), phase=phase)
        return Task.objects.get(pk=task.pk)

    def _reopened_and_claimed_again(self, task: Task) -> Task:
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        task.claim(claimed_by="loop-slot")
        return Task.objects.get(pk=task.pk)

    def _latest_attempt(self, task: Task) -> TaskAttempt:
        return task.attempts.latest("pk")


class TestARefusedOwnerCardIsNamedASchemaRefusal(_RefusedCardFixture):
    def test_the_attempt_and_the_task_both_store_the_schema_kind_on_every_phase(self) -> None:
        for phase in PHASES:
            with self.subTest(phase=phase, evidence_the_stop_lacks=required_evidence_for_phase(phase)):
                task = self._refused(phase)

                assert self._latest_attempt(task).failure_kind == FailureKind.RESULT_SCHEMA_INVALID
                assert task.failure_kind == FailureKind.RESULT_SCHEMA_INVALID

    def test_a_card_quoting_another_failure_marker_is_still_a_schema_refusal(self) -> None:
        for quoted in ("stuck_loop: lease lost", "api_credit: exhausted"):
            with self.subTest(quoted=quoted):
                options = [
                    {"label": quoted, "description": "", "recommended": True},
                    {"label": "No", "description": "x"},
                ]

                task = self._refused("coding", owner_stop(options=options))

                assert quoted in self._latest_attempt(task).error
                assert self._latest_attempt(task).failure_kind == FailureKind.RESULT_SCHEMA_INVALID
                assert task.failure_kind == FailureKind.RESULT_SCHEMA_INVALID

    def test_a_card_naming_no_known_decision_kind_is_a_schema_refusal(self) -> None:
        task = self._refused("coding", owner_stop() | {"user_input_kind": "gate_refusal"})

        assert self._latest_attempt(task).failure_kind == FailureKind.RESULT_SCHEMA_INVALID
        assert task.failure_kind == FailureKind.RESULT_SCHEMA_INVALID

    def test_a_near_miss_of_the_card_refusal_keeps_its_old_kind(self) -> None:
        card_problem_without_the_prefix = self._claimed("coding")
        TaskAttempt.objects.create(
            task=card_problem_without_the_prefix,
            exit_code=1,
            error="the question carries internal shorthand (ticket 224); say it in plain words",
        )
        self.ticket = self._new_ticket()
        occupied = self._claimed("coding")
        TaskAttempt.objects.create(
            task=occupied, exit_code=1, error="Checkout /work/example-factory is already occupied by task 41"
        )

        assert self._latest_attempt(card_problem_without_the_prefix).failure_kind == FailureKind.UNCLASSIFIED
        assert self._latest_attempt(occupied).failure_kind == FailureKind.UNCLASSIFIED


class TestARefusedOwnerCardEarnsOneCorrectiveResume(_RefusedCardFixture):
    def test_every_phase_is_reopened_with_the_refusal_as_its_instruction_and_asks_nobody(self) -> None:
        for phase in PHASES:
            with self.subTest(phase=phase):
                task = self._refused(phase)
                before = DeferredQuestion.objects.count()

                assert requeue_transient_failed() == 1

                task.refresh_from_db()
                assert task.status == Task.Status.PENDING
                assert CORRECTIVE_MARKER in task.execution_reason
                assert "5 checked facts; give 1 to 4" in task.execution_reason
                assert DeferredQuestion.objects.count() == before

    def test_the_resumed_task_reaches_the_owner_once_it_writes_a_valid_card(self) -> None:
        task = self._reopened_and_claimed_again(self._refused("coding"))

        record_result_envelope(task, owner_stop(), phase="coding")

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED
        asked = DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        assert [row.question for row in asked] == [QUESTION]

    def test_a_second_refused_card_on_the_resumed_task_is_not_corrected_again(self) -> None:
        task = self._reopened_and_claimed_again(self._refused("coding"))
        record_result_envelope(task, owner_stop(LATER_QUESTION), phase="coding")

        assert requeue_transient_failed() == 0
        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert len(halted_retry_signals().signals) == 1

    def test_an_earlier_refused_card_on_the_same_ticket_phase_does_not_spend_the_correction(self) -> None:
        first = self._reopened_and_claimed_again(self._refused("coding"))
        record_result_envelope(first, owner_stop(), phase="coding")
        second = self._refused("coding", owner_stop(LATER_QUESTION))

        assert requeue_transient_failed() == 1

        second.refresh_from_db()
        assert second.status == Task.Status.PENDING
        assert CORRECTIVE_MARKER in second.execution_reason

    def test_other_recorder_refusals_on_a_testing_task_earn_one_correction_quoting_the_refusal(self) -> None:
        for envelope in ({"summary": "tested"}, {"summary": "tested", "bogus": 1}):
            with self.subTest(envelope=envelope):
                self.ticket = self._new_ticket()
                task = self._claimed("testing")
                record_result_envelope(task, envelope, phase="testing")
                refusal = self._latest_attempt(task).error

                resumed = self._reopened_and_claimed_again(task)

                assert CORRECTIVE_MARKER in resumed.execution_reason
                assert refusal in resumed.execution_reason
                record_result_envelope(resumed, envelope, phase="testing")
                assert requeue_transient_failed() == 0
                assert HALT_STAMP in Task.objects.get(pk=task.pk).execution_reason


class TestARefusedOwnerCardDoesNotRestartTheLoop(_RefusedCardFixture):
    @staticmethod
    def _new_ticket() -> Ticket:
        return Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            state=Ticket.State.WORK_STARTED,
            short_description="Upgrade the factory hooks",
        )

    def _tick(self) -> None:
        requeue_transient_failed()
        redispatch_stuck_tickets()

    def test_a_card_refused_twice_halts_the_ticket_instead_of_minting_a_third_run(self) -> None:
        task = self._refused("planning")
        self._tick()
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        task.claim(claimed_by="loop-slot")
        record_result_envelope(task, owner_stop(LATER_QUESTION, checked=TOO_MANY_FACTS), phase="planning")

        self._tick()
        self._tick()

        assert self.ticket.tasks.count() == 1
        assert Task.objects.get(pk=task.pk).status == Task.Status.FAILED
