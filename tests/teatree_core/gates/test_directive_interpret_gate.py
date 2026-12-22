"""directive_interpret_gate: recording a headless interpreter's return.

The server-side half of the interpret lane (maker≠checker): a shell-denied interpreter
RETURNS a ``directive_interpretation`` envelope, and this records it — a valid sketch
moves the directive to INTERPRETED, clarifying questions park it in CLARIFYING, an
invalid sketch fails the task (an error string), and a task with no dispatch is a no-op.
"""

from django.test import TestCase

from teatree.core.gates.directive_interpret_gate import (
    record_returned_directive_interpretation,
    validate_activation_scope,
    validate_setting_key,
)
from teatree.core.models import DeferredQuestion, Directive, DirectiveDispatch, Session, Task, Ticket
from teatree.core.owner_dm_sweep import run_sweep
from tests._owner_channel import assert_a_plain_card
from tests.teatree_core.models.test_mechanism_sketch import default_behaviour_envelope, valid_envelope


def _dispatched_directive() -> tuple[Directive, Task]:
    directive = Directive.objects.capture("max 1 MR per repo for overlay X", source=Directive.Source.CLI)
    row = DirectiveDispatch.enqueue(directive=directive, contract="c")
    assert row is not None
    assert row.task is not None
    return directive, row.task


class TestRecordSketch(TestCase):
    def test_a_valid_sketch_moves_the_directive_to_interpreted(self) -> None:
        directive, task = _dispatched_directive()
        envelope = {
            "directive_interpretation": {
                "interpreter_identity": "interp-1",
                "constraint_statement": "at most 1 open PR per (ticket, repo)",
                "sketch": valid_envelope(),
            }
        }
        error = record_returned_directive_interpretation(task, envelope)
        assert error == ""
        directive.refresh_from_db()
        assert directive.state == Directive.State.INTERPRETED
        assert directive.constraint_statement == "at most 1 open PR per (ticket, repo)"
        assert directive.sketch is not None
        assert directive.sketch.rejected_alternatives  # the recorded generic-shape decision

    def test_an_invalid_sketch_fails_the_task_with_an_error(self) -> None:
        directive, task = _dispatched_directive()
        envelope = {"directive_interpretation": {"sketch": valid_envelope(rejected_alternatives=[])}}
        error = record_returned_directive_interpretation(task, envelope)
        assert error  # non-empty -> the caller fails the task, the loop redispatches
        assert "N=2" in error
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED  # unchanged — no garbage recorded

    def test_a_setting_policy_gate_with_no_second_consumer_is_refused_at_the_recorder(self) -> None:
        # Criterion 2: the refusal is observable as a task failure, not a log line —
        # the shipped-inert setting never reaches the human's ratify question.
        directive, task = _dispatched_directive()
        envelope = {"directive_interpretation": {"sketch": valid_envelope(activation_scope="")}}
        error = record_returned_directive_interpretation(task, envelope)
        assert "SECOND overlay" in error
        assert "default_behaviour" in error
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED  # unchanged — no inert setting recorded

    def test_a_default_behaviour_sketch_moves_the_directive_to_interpreted(self) -> None:
        directive, task = _dispatched_directive()
        envelope = {"directive_interpretation": {"sketch": default_behaviour_envelope()}}
        assert record_returned_directive_interpretation(task, envelope) == ""
        directive.refresh_from_db()
        assert directive.state == Directive.State.INTERPRETED
        assert directive.sketch is not None
        assert directive.sketch.setting_key == ""  # no knob minted

    def test_an_unregistered_activation_scope_fails_the_recorder(self) -> None:
        # The registry half of validation lives in the gate (it needs the overlay
        # registry the pure model layer must not import).
        directive, task = _dispatched_directive()
        envelope = {"directive_interpretation": {"sketch": valid_envelope(activation_scope="no-such-overlay-xyz")}}
        error = record_returned_directive_interpretation(task, envelope)
        assert "registered overlay" in error
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED

    def test_an_activation_only_sketch_with_a_bogus_setting_fails_at_record(self) -> None:
        # RED-before the record-time setting_key check: a non-existent setting on an
        # activation_only sketch is rejected at interpret, never parked at configure.
        directive, task = _dispatched_directive()
        sketch = valid_envelope(kind="activation_only", acceptance_tests=[], setting_key="never_added_setting_xyz")
        error = record_returned_directive_interpretation(task, {"directive_interpretation": {"sketch": sketch}})
        assert "not a known setting" in error
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED


class TestValidateActivationScope(TestCase):
    def test_an_empty_scope_is_a_valid_global_mechanism(self) -> None:
        assert validate_activation_scope(valid_envelope(activation_scope="")) is None

    def test_a_registered_overlay_scope_is_accepted(self) -> None:
        assert validate_activation_scope(valid_envelope(activation_scope="t3-teatree")) is None

    def test_an_unregistered_scope_is_rejected(self) -> None:
        finding = validate_activation_scope(valid_envelope(activation_scope="no-such-overlay-xyz"))
        assert finding is not None
        assert "registered overlay" in finding


class TestValidateSettingKey(TestCase):
    def test_activation_only_with_a_real_setting_is_accepted(self) -> None:
        assert validate_setting_key(valid_envelope(kind="activation_only", acceptance_tests=[])) is None

    def test_activation_only_with_a_bogus_setting_is_rejected(self) -> None:
        finding = validate_setting_key(
            valid_envelope(kind="activation_only", acceptance_tests=[], setting_key="never_added_setting_xyz")
        )
        assert finding is not None
        assert "not a known setting" in finding

    def test_setting_policy_gate_with_a_new_setting_is_not_required_to_exist(self) -> None:
        # A setting_policy_gate creates the setting — it need not exist at record time.
        assert validate_setting_key(valid_envelope(setting_key="brand_new_setting_the_impl_adds")) is None


class TestRecordClarifications(TestCase):
    def test_clarifying_questions_park_the_directive_and_record_deferred_questions(self) -> None:
        directive, task = _dispatched_directive()
        envelope = {
            "directive_interpretation": {
                "clarifying_questions": ["Does 'max 1 MR' mean open concurrently or ever per ticket?"],
            }
        }
        error = record_returned_directive_interpretation(task, envelope)
        assert error == ""
        directive.refresh_from_db()
        assert directive.state == Directive.State.CLARIFYING
        question = DeferredQuestion.objects.get(options_hash__startswith=f"directive_clarify:{directive.pk}:")
        assert question.evidence["decision"] == "architecture"
        text = assert_a_plain_card(question, f"#{directive.pk}", "directive_clarify")
        assert f"> {directive.raw_text}" in text

    def test_the_hourly_sweep_keeps_every_directives_clarifying_question_open(self) -> None:
        envelope = {"directive_interpretation": {"clarifying_questions": ["Does the cap apply per repo?"]}}
        for _ in range(2):
            _directive, task = _dispatched_directive()
            assert record_returned_directive_interpretation(task, envelope) == ""

        assert run_sweep().resolved == 0
        assert DeferredQuestion.owner_pending().count() == 2

    def test_a_directive_text_with_internal_names_is_quoted_as_written(self) -> None:
        directive = Directive.objects.capture("cap max_open_prs at 2 (#42)", source=Directive.Source.CLI)
        row = DirectiveDispatch.enqueue(directive=directive, contract="c")
        assert row is not None
        assert row.task is not None
        envelope = {"directive_interpretation": {"clarifying_questions": ["Does the cap apply per repo?"]}}

        assert record_returned_directive_interpretation(row.task, envelope) == ""

        text = assert_a_plain_card(DeferredQuestion.objects.get())
        assert "> cap max_open_prs at 2 (#42)" in text
        assert text.splitlines()[1] == f"Your directive of {directive.created_at:%d %B %Y}"

    def test_a_jargon_question_is_refused_before_any_is_recorded(self) -> None:
        directive, task = _dispatched_directive()
        envelope = {
            "directive_interpretation": {
                "clarifying_questions": ["Does the cap apply per repo?", "Does max_open_prs also count drafts?"],
            }
        }

        error = record_returned_directive_interpretation(task, envelope)

        assert error.startswith("directive clarification refused:")
        assert "max_open_prs" in error
        assert not DeferredQuestion.objects.exists()
        directive.refresh_from_db()
        assert directive.state != Directive.State.CLARIFYING


class TestNoOps(TestCase):
    def test_a_task_with_no_dispatch_is_a_no_op(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        session = Session.objects.create(ticket=ticket, agent_id="x")
        task = Task.objects.create(ticket=ticket, session=session, phase="directive_interpreting")
        result = {"directive_interpretation": {"sketch": valid_envelope()}}
        assert record_returned_directive_interpretation(task, result) == ""

    def test_a_result_without_the_envelope_is_a_no_op(self) -> None:
        _directive, task = _dispatched_directive()
        assert record_returned_directive_interpretation(task, {"summary": "nothing"}) == ""
