"""The standing feature-inertness report, exercised with fixture declarations."""

import datetime as dt
from dataclasses import replace
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from teatree.config.gate_evidence import GATE_EVIDENCE, ActivationIntent, GateEvidence, ObservableKind
from teatree.core.factory.feature_inertness import (
    DECISION_TRAILER,
    FAULT_BANNER,
    KIND_NEVER_FIRED,
    KIND_OFF_WITH_EVIDENCE,
    KIND_UNOBSERVABLE,
    SATISFIER_MARKER,
    InertFeature,
    feature_inertness,
    render_inertness_report,
)
from teatree.core.models import ConfigSetting
from tests.factories import TicketFactory

# Fixed so the report's age arithmetic is pinned rather than drifting with the wall clock.
TODAY = dt.date(2026, 8, 9)

# The retired gates have no entries in the live registry.


def _entry(
    setting: str,
    *,
    kind: ObservableKind = ObservableKind.TICKET_EXTRA,
    target: str = "review_context",
    shipped: dt.date = dt.date(2026, 1, 1),
    intent: ActivationIntent = ActivationIntent.UNDECIDED,
) -> GateEvidence:
    return GateEvidence(
        setting=setting,
        off_value=False,
        kind=kind,
        target=target,
        shipped=shipped,
        intent=intent,
        rationale="fixture — souliane/teatree#4189",
        satisfier="fixture satisfier",
    )


class TestDefaultOnGatesAreNotInert(TestCase):
    """An enabled gate must not appear in the live default-off audit."""

    def test_default_on_gates_are_not_reported(self) -> None:
        assert feature_inertness(now=TODAY) == ()

    def test_no_default_off_gate_declaration_remains(self) -> None:
        assert GATE_EVIDENCE == {}

    def test_each_detail_names_what_is_not_happening(self) -> None:
        """A finding whose detail only restates its kind gives the operator nothing to act on."""
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        for finding in feature_inertness({"worker_quiescing": _entry("worker_quiescing")}, now=TODAY):
            assert finding.kind in {KIND_NEVER_FIRED, KIND_OFF_WITH_EVIDENCE, KIND_UNOBSERVABLE}
            assert finding.detail != finding.kind
            assert "off for" in finding.detail

    def test_each_detail_names_the_next_action(self) -> None:
        """Naming what never fired without naming what would MAKE it fire is unactionable."""
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        for finding in feature_inertness({"worker_quiescing": _entry("worker_quiescing")}, now=TODAY):
            head, _, satisfier = finding.detail.partition(SATISFIER_MARKER)
            assert satisfier.strip(), f"{finding.setting} names no way to satisfy it: {head}"


class OffGateCase(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=False)


class TestTheNoteVersusFaultSplit(OffGateCase):
    """Criterion 2, both directions — a report that flags everything is as useless as one that flags nothing."""

    def test_an_undecided_gate_is_a_fault(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing")}
        (finding,) = feature_inertness(registry, now=TODAY)
        assert (finding.setting, finding.is_fault) == ("worker_quiescing", True)
        assert "nobody decided" in finding.detail

    def test_a_deliberately_staged_gate_is_a_note(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", intent=ActivationIntent.STAGED)}
        (finding,) = feature_inertness(registry, now=TODAY)
        assert finding.is_fault is False
        assert "deliberately staged" in finding.detail


class TestEvidenceClearsAStagedGateEvenWhileOff(OffGateCase):
    """Criterion 4, narrowed to the case it was written for: the decision already exists.

    A STAGED gate cites when the call was made, so evidence that its behaviour runs leaves
    nothing to report. The undecided half of the same rule is the defect below.
    """

    def test_a_populated_ticket_extra_observable_is_not_reported(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", intent=ActivationIntent.STAGED)}
        assert [f.setting for f in feature_inertness(registry, now=TODAY)] == ["worker_quiescing"]

        TicketFactory(extra={"review_context": {"work_item": "x"}})
        assert feature_inertness(registry, now=TODAY) == ()

    def test_a_populated_model_observable_is_not_reported(self) -> None:
        registry = {
            "worker_quiescing": _entry(
                "worker_quiescing",
                kind=ObservableKind.MODEL,
                target="core.Ticket",
                intent=ActivationIntent.STAGED,
            )
        }
        assert [f.setting for f in feature_inertness(registry, now=TODAY)] == ["worker_quiescing"]

        TicketFactory()
        assert feature_inertness(registry, now=TODAY) == ()

    def test_a_filter_keeps_a_shared_table_from_clearing_the_wrong_gate(self) -> None:
        """A model filter must keep unrelated rows from satisfying the declaration."""
        narrowed = GateEvidence(
            setting="worker_quiescing",
            off_value=False,
            kind=ObservableKind.MODEL,
            target="core.Ticket",
            shipped=dt.date(2026, 1, 1),
            intent=ActivationIntent.STAGED,
            rationale="fixture — souliane/teatree#4189",
            satisfier="fixture satisfier",
            filters={"variant": "never-set"},
        )
        TicketFactory()
        assert [f.setting for f in feature_inertness({"worker_quiescing": narrowed}, now=TODAY)] == ["worker_quiescing"]


class TestEvidenceNeverSilencesAnUndecidedGate(OffGateCase):
    """The clearing rule swallowed the loudest lines it had.

    A gate that is off, undecided, and dropped from the report the day its producer first
    wrote a row becomes one nobody can see — which is how the oldest undecided gates on the
    box went quiet.
    """

    def test_a_populated_ticket_extra_observable_still_reports_a_fault(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing")}
        TicketFactory(extra={"review_context": {"work_item": "x"}})

        (finding,) = feature_inertness(registry, now=TODAY)

        assert (finding.kind, finding.is_fault) == (KIND_OFF_WITH_EVIDENCE, True)
        assert "nobody decided" in finding.detail

    def test_a_populated_model_observable_still_reports_a_fault(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", kind=ObservableKind.MODEL, target="core.Ticket")}
        TicketFactory()

        (finding,) = feature_inertness(registry, now=TODAY)

        assert (finding.kind, finding.is_fault) == (KIND_OFF_WITH_EVIDENCE, True)

    def test_the_detail_carries_the_count_instead_of_claiming_it_never_fired(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing")}
        TicketFactory(extra={"review_context": {"a": 1}})
        TicketFactory(extra={"review_context": {"b": 2}})

        (finding,) = feature_inertness(registry, now=TODAY)

        assert "2 rows" in finding.detail
        assert "never fired" not in finding.detail

    def test_a_single_row_reads_as_one_row(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing")}
        TicketFactory(extra={"review_context": {"a": 1}})

        (finding,) = feature_inertness(registry, now=TODAY)

        assert "1 row in" in finding.detail

    def test_it_still_names_the_next_action(self) -> None:
        registry = {"worker_quiescing": replace(_entry("worker_quiescing"), satisfier="`t3 x record`")}
        TicketFactory(extra={"review_context": {"a": 1}})

        (finding,) = feature_inertness(registry, now=TODAY)

        assert finding.detail.endswith(f"{SATISFIER_MARKER}`t3 x record`")


class TestWhatTheReportDeliberatelyStaysQuietAbout(OffGateCase):
    def test_a_gate_younger_than_the_threshold_is_not_judged(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", shipped=TODAY - dt.timedelta(days=6))}
        assert feature_inertness(registry, now=TODAY) == ()

    def test_a_gate_at_the_threshold_is_judged(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", shipped=TODAY - dt.timedelta(days=7))}
        assert len(feature_inertness(registry, now=TODAY)) == 1

    def test_a_gate_enabled_globally_is_not_reported(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        assert feature_inertness({"worker_quiescing": _entry("worker_quiescing")}, now=TODAY) == ()

    def test_a_gate_enabled_for_a_non_active_overlay_is_not_reported(self) -> None:
        """A gate on for ANY overlay is doing its job.

        The scope is deliberately not the active one: a global read resolves the active
        overlay by itself, so only a scope no ambient resolution reaches proves the
        per-scope union is load-bearing rather than decorative.
        """
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="some-other-overlay")
        assert feature_inertness({"worker_quiescing": _entry("worker_quiescing")}, now=TODAY) == ()


class TestUnobservableGates(OffGateCase):
    def test_a_gate_with_no_observable_is_reported_as_unobservable(self) -> None:
        registry = {"worker_quiescing": _entry("worker_quiescing", kind=ObservableKind.NONE, target="")}
        (finding,) = feature_inertness(registry, now=TODAY)
        assert finding.kind == KIND_UNOBSERVABLE
        assert "nothing can ever prove it ran" in finding.detail

    def test_the_live_registry_marks_the_refusal_only_gates_unobservable(self) -> None:
        unobservable = {key for key, e in GATE_EVIDENCE.items() if e.kind is ObservableKind.NONE}
        assert unobservable == set()


class TestTheReportNamesTheNextAction(OffGateCase):
    """Undecided gates need a visible action against the report.

    Both shapes carry it, and the never-fired one is the regression: its detail was assembled
    from ``_intent_clause`` alone, so the producer the declaration already recorded in prose was
    dropped on exactly the ten loudest lines.
    """

    def test_a_never_fired_line_carries_the_satisfier(self) -> None:
        entry = replace(_entry("worker_quiescing"), satisfier="`t3 <overlay> repro waive`")
        (finding,) = feature_inertness({entry.setting: entry}, now=TODAY)
        assert finding.kind == KIND_NEVER_FIRED
        assert finding.detail.endswith(f"{SATISFIER_MARKER}`t3 <overlay> repro waive`")

    def test_an_unobservable_line_carries_it_too(self) -> None:
        base = _entry("worker_quiescing", kind=ObservableKind.NONE, target="")
        entry = replace(base, satisfier="a diff with no new suppression")
        (finding,) = feature_inertness({entry.setting: entry}, now=TODAY)
        assert finding.kind == KIND_UNOBSERVABLE
        assert finding.detail.endswith(f"{SATISFIER_MARKER}a diff with no new suppression")

    def test_a_blank_satisfier_leaves_no_dangling_clause(self) -> None:
        entry = replace(_entry("worker_quiescing"), satisfier="   ")
        (finding,) = feature_inertness({entry.setting: entry}, now=TODAY)
        assert SATISFIER_MARKER not in finding.detail


class TestTheRenderedReport(TestCase):
    """The operator-facing half — proven from a fixture, both severities present."""

    def test_a_fault_is_loud_and_a_note_is_not(self) -> None:
        findings = (
            InertFeature("staged_gate", KIND_NEVER_FIRED, "off for 30d …", is_fault=False),
            InertFeature("undecided_gate", KIND_NEVER_FIRED, "off for 30d …", is_fault=True),
        )
        rendered = render_inertness_report(findings)
        assert FAULT_BANNER in rendered.splitlines()[0]
        assert "undecided_gate" in rendered.splitlines()[0]
        assert FAULT_BANNER not in rendered.splitlines()[1]

    def test_an_empty_report_says_so_rather_than_rendering_nothing(self) -> None:
        assert render_inertness_report(()) == "  (no gated feature is inert)"

    def test_the_cli_renders_the_live_report(self) -> None:
        out = StringIO()
        call_command("config_setting", "inert", stdout=out)
        assert out.getvalue().strip()


class TestTheReportNamesHowToRecordTheDecision(TestCase):
    """The faults are the decisions nobody made, and nothing said how to make one.

    The satisfier says what would make a gate PASS. This says how the gate leaves UNDECIDED —
    a state it can hold for months. Both exits are named, because naming only
    the arming one turns "record it as deliberately off" into an undocumented source edit,
    which is the friction that let the state be durable in the first place.
    """

    def test_a_report_carrying_a_fault_names_both_exits(self) -> None:
        rendered = render_inertness_report((InertFeature("undecided_gate", KIND_NEVER_FIRED, "off …", is_fault=True),))
        assert rendered.endswith(DECISION_TRAILER)
        assert "config_setting set" in DECISION_TRAILER
        assert "STAGED" in DECISION_TRAILER

    def test_a_report_of_notes_alone_stays_quiet(self) -> None:
        """A staged gate is doing what staging asked for, so there is no decision to prompt for."""
        rendered = render_inertness_report((InertFeature("staged_gate", KIND_NEVER_FIRED, "off …", is_fault=False),))
        assert DECISION_TRAILER not in rendered

    def test_an_empty_report_stays_a_single_line(self) -> None:
        assert DECISION_TRAILER not in render_inertness_report(())
