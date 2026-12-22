"""`t3 ticket rubric-set | rubric-grade` — the rubric population + grading seams.

``call_command`` against real ``Ticket`` / ``Rubric`` rows. The set seam takes
EXPLICIT criteria (no ``/plan`` derivation); the grade seam records a verifier's
per-criterion PASS/FAIL through the guarded factory (grader != maker, SHA-bound).
"""

import io
import json
from typing import cast

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.rubric_gate import check_rubric_satisfied
from teatree.core.management.commands._rubric_commands import RubricCommandError, parse_grades
from teatree.core.models import RubricCriterion, RubricError, Ticket
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases

_SHA = "a" * 40
_CITATION = "unit: tests/teatree_core/test_ticket_rubric_commands.py"


def _ticket() -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)


class TestRubricSetCommand(TestCase):
    def test_set_creates_pending_criteria_from_string_array(self) -> None:
        ticket = _ticket()
        result = cast(
            "dict[str, object]",
            call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["AC1", "AC2"])),
        )
        assert result["criteria_count"] == 2
        rubric = ticket.rubrics.get()
        assert [c.text for c in rubric.criteria.all()] == ["AC1", "AC2"]
        assert all(c.status == RubricCriterion.Status.PENDING for c in rubric.criteria.all())

    def test_set_accepts_text_objects(self) -> None:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps([{"text": "AC1"}]))
        assert [c.text for c in ticket.rubrics.get().criteria.all()] == ["AC1"]

    def test_set_refuses_empty_array(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit):
            call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", "[]")

    def test_set_refuses_malformed_json(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit):
            call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", "{not json")

    def test_set_refuses_non_array(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit):
            call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps({"text": "AC1"}))

    def test_set_with_no_input_exits_nonzero(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit) as exc_info:
            call_command("ticket", "rubric-set", str(ticket.pk))
        assert exc_info.value.code == 1

    def test_set_refuses_non_string_non_object_item(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit):
            call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps([123]))

    def test_set_unknown_ticket_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit):
            call_command("ticket", "rubric-set", "999999", "--criteria-json", json.dumps(["AC1"]))


class TestRubricGradeCommand(TestCase):
    def _ticket_with_rubric(self) -> Ticket:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["AC1", "AC2"]))
        return ticket

    def test_grade_stamps_pass_and_reports_fully_passed(self) -> None:
        ticket = self._ticket_with_rubric()
        grades = json.dumps(
            [
                {"ordinal": 0, "status": "pass", "rationale": _CITATION},
                {"ordinal": 1, "status": "pass", "rationale": _CITATION},
            ]
        )
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                grades,
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            ),
        )
        assert result["graded_count"] == 2
        assert result["fully_passed"] is True

    def test_grade_echoes_each_criterion_with_hash_and_text(self) -> None:
        ticket = self._ticket_with_rubric()
        rubric = ticket.rubrics.get()
        output = io.StringIO()
        call_command(
            "ticket",
            "rubric-grade",
            str(ticket.pk),
            "--grades-json",
            json.dumps([{"ordinal": 0, "status": "fail"}]),
            "--grader-identity",
            "cold-reviewer",
            "--reviewed-sha",
            _SHA,
            stdout=output,
        )
        criterion = rubric.criteria.get(ordinal=0)
        assert f"#0 {criterion.text_hash} AC1" in output.getvalue()

    def test_grade_partial_is_not_fully_passed(self) -> None:
        ticket = self._ticket_with_rubric()
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 0, "status": "pass", "rationale": _CITATION}]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            ),
        )
        assert result["graded_count"] == 1
        assert result["fully_passed"] is False

    def test_grade_refuses_maker_grader(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 0, "status": "pass"}]),
                "--grader-identity",
                "merge-loop",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_truncated_sha(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 0, "status": "pass"}]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                "abc123",
            )

    def test_grade_refuses_unknown_ordinal(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 99, "status": "pass"}]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_when_no_rubric(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 0, "status": "pass"}]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_malformed_grades_json(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                "{not json",
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_non_object_grade_item(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps(["not-an-object"]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_grade_missing_status(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps([{"ordinal": 0}]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_grade_refuses_empty_grades(self) -> None:
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                "[]",
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

    def test_a_refused_batch_stamps_nothing(self) -> None:
        # The atomicity the CLI inherits from `Rubric.apply_grades`: criterion 0's
        # grade is valid, criterion 1's PASS is uncited. A non-atomic run leaves the
        # rubric half-graded — a state no verifier chose to record.
        ticket = self._ticket_with_rubric()
        with pytest.raises(SystemExit):
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps(
                    [{"ordinal": 0, "status": "pass", "rationale": _CITATION}, {"ordinal": 1, "status": "pass"}]
                ),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
            )

        assert [c.status for c in ticket.rubrics.get().criteria.all()] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]


class TestParseGrades(TestCase):
    """The CLI parser yields the same :class:`RubricGrade` shape the envelope carries.

    The per-item refusals below are :meth:`Rubric.normalize_grades`, shared verbatim with
    the reviewing recorder — the CLI's own contract is now only the JSON and the
    non-empty-array rule, which the envelope path does not share.
    """

    def test_an_ordinal_string_is_coerced_to_the_int_the_lookup_needs(self) -> None:
        assert parse_grades(json.dumps([{"ordinal": "0", "status": "pass"}])) == [
            {"ordinal": 0, "status": "pass", "rationale": ""}
        ]

    def test_a_non_integer_ordinal_is_refused_by_name(self) -> None:
        with pytest.raises(RubricError, match="a grade ordinal must be an integer naming a criterion"):
            parse_grades(json.dumps([{"ordinal": "first", "status": "pass"}]))

    def test_a_float_ordinal_is_refused_rather_than_truncated(self) -> None:
        with pytest.raises(RubricError, match="a grade ordinal must be an integer naming a criterion"):
            parse_grades(json.dumps([{"ordinal": 1.5, "status": "pass"}]))

    def test_the_non_empty_array_rule_stays_the_command_own_refusal(self) -> None:
        # The envelope path does not share it — an absent ``rubric_grades`` grades nothing
        # there rather than refusing — so this rung stays behind the CLI's own error type.
        with pytest.raises(RubricCommandError, match="non-empty array"):
            parse_grades(json.dumps({"ordinal": 0, "status": "pass"}))

    def test_a_bare_string_item_is_refused_by_name(self) -> None:
        with pytest.raises(RubricError, match="must be an object, not a str"):
            parse_grades(json.dumps(["pass"]))

    def test_an_item_naming_the_wrong_status_field_is_refused_by_name(self) -> None:
        with pytest.raises(RubricError, match="needs an ordinal and a status"):
            parse_grades(json.dumps([{"ordinal": 0, "grade": "pass"}]))

    def test_a_malformed_item_names_the_refusal_on_stderr_and_exits_nonzero(self) -> None:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["the fix is pinned RED"]))
        stderr = io.StringIO()

        with pytest.raises(SystemExit) as raised:
            call_command(
                "ticket",
                "rubric-grade",
                str(ticket.pk),
                "--grades-json",
                json.dumps(["pass"]),
                "--grader-identity",
                "cold-reviewer",
                "--reviewed-sha",
                _SHA,
                stderr=stderr,
            )

        assert raised.value.code == 1
        assert "rubric-grade refused: each grade must be an object, not a str: 'pass'" in stderr.getvalue()
        assert [c.status for c in ticket.rubrics.get().criteria.all()] == [RubricCriterion.Status.PENDING]


class TestRubricWaiveCommand(TestCase):
    def test_waiver_removes_pending_criterion_and_gate_passes(self) -> None:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["AC1", "AC2"]))
        rubric = ticket.rubrics.get()
        rubric.criteria.get(ordinal=0).record_grade(
            status="pass", grader_identity="cold-reviewer", reviewed_sha=_SHA, rationale=_CITATION
        )
        text_hash = rubric.criteria.get(ordinal=1).text_hash
        call_command(
            "ticket",
            "rubric-waive",
            str(ticket.pk),
            "--text-hash",
            text_hash,
            "--waived-by",
            "owner",
            "--reason",
            "out of scope",
        )
        check_rubric_satisfied(ticket, _SHA, transition="merge")
        assert list(rubric.criteria.values_list("text", flat=True)) == ["AC1"]

    def test_refusal_exits_nonzero(self) -> None:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["AC1"]))
        with pytest.raises(SystemExit) as exc:
            call_command(
                "ticket",
                "rubric-waive",
                str(ticket.pk),
                "--text-hash",
                "0" * 12,
                "--waived-by",
                "owner",
                "--reason",
                "out of scope",
            )
        assert exc.value.code == 1

    def test_blank_waived_by_exits_nonzero_and_changes_nothing(self) -> None:
        ticket = _ticket()
        call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["AC1", "AC2"]))
        rubric = ticket.rubrics.get()
        with pytest.raises(SystemExit) as exc:
            call_command(
                "ticket",
                "rubric-waive",
                str(ticket.pk),
                "--text-hash",
                rubric.criteria.get(ordinal=0).text_hash,
                "--waived-by",
                "",
                "--reason",
                "out of scope",
            )
        assert exc.value.code == 1
        ticket.refresh_from_db()
        assert rubric.criteria.count() == 2
        assert not ticket.extra.get("rubric_waivers")

    def test_ticket_without_a_rubric_exits_nonzero(self) -> None:
        ticket = _ticket()
        with pytest.raises(SystemExit) as exc:
            call_command(
                "ticket",
                "rubric-waive",
                str(ticket.pk),
                "--text-hash",
                "0" * 32,
                "--waived-by",
                "owner",
                "--reason",
                "out of scope",
            )
        assert exc.value.code == 1


class TestTheDecisionModelReadsEachCriterionBesideTheAbsenceRule(TestCase):
    def test_a_checklist_on_his_own_ticket_is_read_refused_or_not_and_one_on_another_repository_never_is(self) -> None:
        register_owner_aliases("acme")
        absent, positive = "The parser stays unchanged", "The command returns the cached value"
        for namespace, read in (("company", []), ("acme", [absent, absent, positive])):
            ticket = Ticket.objects.create(
                overlay="test", issue_url=f"https://forge.example.invalid/{namespace}/app/-/issues/5"
            )
            with self.subTest(namespace), DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
                with pytest.raises(SystemExit):
                    call_command(
                        "ticket",
                        "rubric-set",
                        str(ticket.pk),
                        "--criteria-json",
                        json.dumps([absent]),
                        stderr=io.StringIO(),
                    )
                call_command("ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps([absent, positive]))

            assert [body["state"].split("\n", 1)[1] for body in model.bodies] == read
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows()] == [
            ("acceptance_criterion", 2),
            ("acceptance_criterion", 2),
            ("acceptance_criterion", 1),
        ]
