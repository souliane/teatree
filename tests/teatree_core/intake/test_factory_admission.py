"""The single top-down intake decision function: the factory takes what is assigned to it alone."""

import pytest
from django.test import TestCase

from teatree.core.intake.factory_admission import (
    IntakeFacts,
    IntakeLabelPolicy,
    IntakeVerdict,
    SuppliedFacts,
    assigned_alone_to,
    decide_intake,
    decide_issue_intake,
    resolve_umbrella_labels,
)
from teatree.core.intake.label_admission import payload_labels
from teatree.core.models import ConfigSetting
from teatree.types import RawAPIDict

BOT = "factory-bot"
_ASSIGNED = SuppliedFacts(work_exists=False, assigned_to_factory=True)

EPIC_BODY = "## Members\n\n- [x] #3848\n- [x] #3892\n- [x] #4035\n"

LEDGER_BODY = "## DO NOT CLOSE — standing ledger\n\n- [ ] **A gap** — with prose, so no child list.\n"


def _facts(
    *, labels: frozenset[str] = frozenset(), work_exists: bool = False, umbrella_reason: str = "", assigned: bool = True
) -> IntakeFacts:
    return IntakeFacts(
        labels=labels, work_exists=work_exists, assigned_to_factory=assigned, umbrella_reason=umbrella_reason
    )


class TestDecisionTable:
    @pytest.mark.parametrize(
        ("facts", "exclude", "verdict"),
        [
            (_facts(), frozenset(), IntakeVerdict.ACT_ASSIGNED),
            (_facts(assigned=False), frozenset(), IntakeVerdict.IGNORE_NOT_ASSIGNED),
            (_facts(work_exists=True), frozenset(), IntakeVerdict.IGNORE_WORK_EXISTS),
            (_facts(umbrella_reason="members list"), frozenset(), IntakeVerdict.IGNORE_UMBRELLA),
            (_facts(labels=frozenset({"needs-triage"})), frozenset(), IntakeVerdict.IGNORE_NEEDS_TRIAGE),
            (_facts(labels=frozenset({"on-hold"})), frozenset({"on-hold"}), IntakeVerdict.IGNORE_EXCLUDED_LABEL),
            (_facts(labels=frozenset({"on-hold"})), frozenset(), IntakeVerdict.ACT_ASSIGNED),
            (
                _facts(labels=frozenset({"needs-triage", "on-hold"}), work_exists=True, umbrella_reason="x"),
                frozenset({"on-hold"}),
                IntakeVerdict.IGNORE_NEEDS_TRIAGE,
            ),
            (
                _facts(labels=frozenset({"on-hold"}), work_exists=True, umbrella_reason="x"),
                frozenset({"on-hold"}),
                IntakeVerdict.IGNORE_EXCLUDED_LABEL,
            ),
            (_facts(work_exists=True, umbrella_reason="x", assigned=False), frozenset(), IntakeVerdict.IGNORE_UMBRELLA),
            (_facts(work_exists=True, assigned=False), frozenset(), IntakeVerdict.IGNORE_WORK_EXISTS),
        ],
    )
    def test_first_matching_rule_wins(
        self, facts: IntakeFacts, exclude: frozenset[str], verdict: IntakeVerdict
    ) -> None:
        assert decide_intake(facts, exclude_labels=exclude) is verdict

    @pytest.mark.parametrize("labels", [frozenset(), frozenset({"backend", "frontend", "nit", "hotfix"})])
    def test_no_label_admits_an_unassigned_issue(self, labels: frozenset[str]) -> None:
        assert decide_intake(_facts(labels=labels, assigned=False)) is IntakeVerdict.IGNORE_NOT_ASSIGNED

    def test_only_the_assigned_verdict_acts(self) -> None:
        assert [verdict for verdict in IntakeVerdict if verdict.acts] == [IntakeVerdict.ACT_ASSIGNED]


class TestAssignedAlone:
    @pytest.mark.parametrize(
        ("assignees", "alone"),
        [
            (["factory-bot"], True),
            (["Factory-Bot"], True),
            (["factory-bot", "a-person"], False),
            (["a-person"], False),
            ([], False),
            ([""], False),
        ],
    )
    def test_the_factory_identity_must_be_the_only_assignee(self, assignees: list[str], *, alone: bool) -> None:
        issue: RawAPIDict = {"assignees": [{"username": handle} for handle in assignees]}

        assert assigned_alone_to(issue, [BOT]) is alone

    def test_a_single_assignee_field_is_read_too(self) -> None:
        assert assigned_alone_to({"assignee": {"username": BOT}}, [BOT]) is True


class TestPayloadFacade:
    """``decide_issue_intake`` extracts the facts from a raw forge payload."""

    @pytest.mark.parametrize("labels", [[{"name": "on-hold"}], ["on-hold"]])
    def test_the_exclude_policy_reaches_the_table_through_both_forge_label_shapes(self, labels: list[object]) -> None:
        verdict = decide_issue_intake(
            {"labels": labels}, supplied=_ASSIGNED, label_policy=IntakeLabelPolicy(exclude=frozenset({"on-hold"}))
        )

        assert verdict is IntakeVerdict.IGNORE_EXCLUDED_LABEL

    def test_an_excluded_epic_reports_the_exclusion_not_the_umbrella_shape(self) -> None:
        verdict = decide_issue_intake(
            {"labels": [{"name": "epic"}, {"name": "on-hold"}], "description": EPIC_BODY},
            supplied=_ASSIGNED,
            label_policy=IntakeLabelPolicy(exclude=frozenset({"on-hold"}), umbrella=frozenset({"epic"})),
        )

        assert verdict is IntakeVerdict.IGNORE_EXCLUDED_LABEL

    @pytest.mark.parametrize(
        ("payload", "policy"),
        [
            (
                {"labels": [{"name": "epic"}], "description": "## Members\n"},
                IntakeLabelPolicy(umbrella=frozenset({"epic"})),
            ),
            ({"labels": ["parent"]}, IntakeLabelPolicy(umbrella=frozenset({"parent"}))),
            ({"description": EPIC_BODY}, IntakeLabelPolicy()),
            ({"description": LEDGER_BODY}, IntakeLabelPolicy()),
        ],
    )
    def test_an_umbrella_is_declined_by_label_or_by_shape(self, payload: RawAPIDict, policy: IntakeLabelPolicy) -> None:
        assert decide_issue_intake(payload, supplied=_ASSIGNED, label_policy=policy) is IntakeVerdict.IGNORE_UMBRELLA

    def test_no_configured_marker_leaves_the_label_signal_off(self) -> None:
        payload: RawAPIDict = {"labels": [{"name": "epic"}], "description": "one bounded fix"}

        assert decide_issue_intake(payload, supplied=_ASSIGNED) is IntakeVerdict.ACT_ASSIGNED

    def test_the_assignment_is_supplied_by_the_caller(self) -> None:
        unassigned = SuppliedFacts(work_exists=False, assigned_to_factory=False)

        assert decide_issue_intake({}, supplied=unassigned) is IntakeVerdict.IGNORE_NOT_ASSIGNED


class TestPayloadLabels:
    def test_reads_both_forge_label_shapes(self) -> None:
        assert payload_labels({"labels": ["a", {"name": "b"}]}) == frozenset({"a", "b"})

    def test_a_non_list_labels_field_is_empty(self) -> None:
        assert payload_labels({"labels": "backend"}) == frozenset()

    def test_a_missing_labels_field_is_empty(self) -> None:
        assert payload_labels({}) == frozenset()


class TestResolveUmbrellaLabels(TestCase):
    def test_defaults_to_the_shipped_marker_set(self) -> None:
        assert resolve_umbrella_labels("") == frozenset({"epic", "umbrella", "tracking"})

    def test_reads_the_umbrella_issue_labels_setting(self) -> None:
        ConfigSetting.objects.set_value("umbrella_issue_labels", ["parent", "Roll-Up"])
        assert resolve_umbrella_labels("") == frozenset({"parent", "roll-up"})

    def test_an_explicitly_emptied_set_disables_the_label_signal(self) -> None:
        """The structural signal still stands — emptying the list is not a global off-switch."""
        ConfigSetting.objects.set_value("umbrella_issue_labels", [])
        assert resolve_umbrella_labels("") == frozenset()
