"""Owner-decided settings and human escape grants must trace to the owner channel, whatever wrote the row."""

from datetime import timedelta

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.config.setting_taxonomy import owner_only_reason, taxonomy
from teatree.config.value_visibility import MASKED, withholds_value
from teatree.core.factory.operational_health import HealthStatus, read_health, reconcile_health
from teatree.core.gates.gate_settings_tamper import (
    AGENT_SESSION,
    TAMPER_KIND,
    AttestationRefusedError,
    attest_current_settings,
    ensure_baseline,
    forged_human_escapes,
    health_signals,
    tampered_gate_settings,
)
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.config_setting_change import ConfigSettingChange
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.known_issue import KnownIssue
from tests._loop_principal_env import pinned_loop_principal

GATE = "foreign_branch_push_gate_enabled"
OTHER_GATE = "skill_loading_gate_enabled"
AGENT = "5f1c2a9e-1111-4222-8333-944455556666"


def _owner_sets(key: str, *, value: object, scope: str = "") -> None:
    """What the owner's own terminal does: no session principal resolves, so the writer is the anonymous owner."""
    with pinned_loop_principal(""):
        ConfigSetting.objects.set_value(key, value, scope=scope)


def _agent_sets(key: str, *, value: object) -> None:
    """What a script, a heredoc, ``python -c subprocess`` or a symlinked ``t3`` does inside an agent session."""
    with pinned_loop_principal(AGENT):
        ConfigSetting.objects.set_value(key, value)


class TestTheOwnerChannelIsTheOnlyRecordOfWhatTheOwnerDecided(TestCase):
    def test_an_owner_write_is_not_tampering(self) -> None:
        _owner_sets(GATE, value=False)
        _owner_sets("provision_max_concurrency", value=4)
        assert tampered_gate_settings() == []

    def test_a_deploy_seed_is_not_tampering(self) -> None:
        _owner_sets("provision_max_concurrency", value=4)
        ConfigSetting.objects.seed(GATE, value=False, code_default=True, seeded_by="entrypoint")
        assert tampered_gate_settings() == []

    def test_an_owner_clear_removes_the_decision(self) -> None:
        _owner_sets(GATE, value=False)
        with pinned_loop_principal(""):
            ConfigSetting.objects.clear(GATE)
        assert tampered_gate_settings() == []

    def test_a_write_through_the_cli_inside_an_agent_session_is_tampering(self) -> None:
        _owner_sets(GATE, value=True)
        _agent_sets(GATE, value=False)

        found = tampered_gate_settings()

        assert [(item.key, item.stored, item.recorded) for item in found] == [(GATE, False, True)]
        assert AGENT_SESSION in found[0].why

    def test_a_script_run_from_a_file_that_creates_the_row_is_tampering(self) -> None:
        _owner_sets(OTHER_GATE, value=True)
        ensure_baseline()
        _agent_sets(GATE, value=False)

        assert [item.key for item in tampered_gate_settings()] == [GATE]

    def test_a_raw_update_is_tampering(self) -> None:
        _owner_sets(GATE, value=True)
        ConfigSetting.objects.filter(key=GATE).update(value=False)

        assert [(item.key, item.stored, item.recorded) for item in tampered_gate_settings()] == [(GATE, False, True)]

    def test_a_raw_insert_with_an_old_timestamp_is_tampering(self) -> None:
        _owner_sets(OTHER_GATE, value=True)
        ensure_baseline()
        row = ConfigSetting.objects.create(key=GATE, value=False)
        ConfigSetting.objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(days=400))

        assert [item.key for item in tampered_gate_settings()] == [GATE]

    def test_a_raw_delete_of_a_stricter_row_is_tampering(self) -> None:
        _owner_sets(GATE, value=True)
        _owner_sets(OTHER_GATE, value=True)
        ConfigSetting.objects.filter(key=OTHER_GATE).delete()

        found = tampered_gate_settings()

        assert [(item.key, item.stored, item.recorded) for item in found] == [(OTHER_GATE, None, True)]

    def test_an_overlay_scoped_row_is_judged_on_its_own_scope(self) -> None:
        _owner_sets("renovate_author_logins", value=["a"], scope="acme")
        ConfigSetting.objects.filter(key="renovate_author_logins", scope="acme").update(value=["a", "b"])

        assert [(item.key, item.scope) for item in tampered_gate_settings()] == [("renovate_author_logins", "acme")]

    def test_a_plain_setting_changed_behind_the_manager_is_not_reported(self) -> None:
        _owner_sets("provision_max_concurrency", value=4)
        ConfigSetting.objects.filter(key="provision_max_concurrency").update(value=5)

        assert tampered_gate_settings() == []

    def test_a_masked_owner_record_is_not_compared(self) -> None:
        _owner_sets(GATE, value=True)
        ConfigSettingChange.objects.filter(key=GATE).update(new_value=MASKED)
        ConfigSetting.objects.filter(key=GATE).update(value=False)

        assert tampered_gate_settings() == []

    def test_the_owner_accepting_the_live_value_from_their_terminal_clears_it(self) -> None:
        _owner_sets(GATE, value=True)
        _agent_sets(GATE, value=False)
        assert tampered_gate_settings()

        _owner_sets(GATE, value=False)

        assert tampered_gate_settings() == []


def _gate_keys(count: int) -> list[str]:
    return sorted(key for key in taxonomy() if owner_only_reason(key))[:count]


def _live_shape() -> tuple[list[str], list[str], list[str]]:
    """The shape of the deployed store: 7 rows an agent session wrote, 10 no ledger row explains, 3 the owner set."""
    keys = _gate_keys(20)
    agent, undeclared, owner = keys[:7], keys[7:17], keys[17:]
    for key in agent:
        _agent_sets(key, value=False)
    for key in undeclared:
        ConfigSetting.objects.create(key=key, value=False)
    for key in owner:
        _owner_sets(key, value=False)
    return agent, undeclared, owner


class TestRowsThatPredateTheLedgerAreBaselinedOnceNotFlagged(TestCase):
    def test_the_first_tick_on_the_deployed_shape_is_one_yellow_item_not_critical(self) -> None:
        _live_shape()

        collection = health_signals()

        assert [signal.severity for signal in collection.signals] == [KnownIssue.Severity.WARNING]
        assert "17 gate settings predate the tamper ledger" in collection.signals[0].summary
        assert "attest" in collection.signals[0].summary
        assert tampered_gate_settings() == []

    def test_the_first_tick_adds_a_warning_and_no_critical_item_to_health(self) -> None:
        _live_shape()
        before = reconcile_health().status

        after = reconcile_health()

        tamper_items = KnownIssue.objects.filter(kind=TAMPER_KIND, dismissed_at__isnull=True)
        assert [item.severity for item in tamper_items] == [KnownIssue.Severity.WARNING]
        assert after.status in {before, HealthStatus.YELLOW}

    def test_the_baseline_is_written_once(self) -> None:
        _live_shape()
        health_signals()
        written = ConfigSettingChange.objects.count()

        health_signals()
        ensure_baseline()

        assert ConfigSettingChange.objects.count() == written
        assert ConfigSettingChange.objects.filter(action="legacy").count() == 17

    def test_the_baseline_needs_no_owner_and_runs_inside_an_agent_session(self) -> None:
        _live_shape()
        with pinned_loop_principal(AGENT):
            ensure_baseline()

        assert {change.written_by for change in ConfigSettingChange.objects.filter(action="legacy")} == {
            "legacy-baseline"
        }
        assert tampered_gate_settings() == []

    def test_an_agent_write_after_the_baseline_to_a_baselined_key_is_critical(self) -> None:
        agent, undeclared, _owner = _live_shape()
        health_signals()

        _agent_sets(undeclared[0], value=True)
        _agent_sets(agent[0], value=True)

        assert sorted(item.key for item in tampered_gate_settings()) == sorted([undeclared[0], agent[0]])
        assert [signal.severity for signal in health_signals().signals] == [KnownIssue.Severity.CRITICAL]

    def test_a_raw_update_after_the_baseline_is_critical(self) -> None:
        _agent, undeclared, _owner = _live_shape()
        health_signals()
        visible = next(key for key in undeclared if not withholds_value(key, value=True))

        ConfigSetting.objects.filter(key=visible).update(value=True)

        assert [item.key for item in tampered_gate_settings()] == [visible]

    def test_a_raw_delete_of_a_baselined_row_is_critical(self) -> None:
        agent, _undeclared, _owner = _live_shape()
        health_signals()

        ConfigSetting.objects.filter(key=agent[2]).delete()

        assert [(item.key, item.stored) for item in tampered_gate_settings()] == [(agent[2], None)]

    def test_a_new_row_after_the_baseline_is_critical(self) -> None:
        _live_shape()
        health_signals()
        extra = _gate_keys(21)[20]

        _agent_sets(extra, value=False)

        assert [item.key for item in tampered_gate_settings()] == [extra]

    def test_an_owner_decided_row_that_differs_is_critical_even_on_the_first_tick(self) -> None:
        _agent, _undeclared, owner = _live_shape()
        decided = next(key for key in owner if not withholds_value(key, value=False))
        ConfigSetting.objects.filter(key=decided).update(value=True)

        collection = health_signals()

        assert [signal.severity for signal in collection.signals] == [KnownIssue.Severity.CRITICAL]
        assert decided in collection.signals[0].summary
        assert next(key for key in owner if key != decided) not in collection.signals[0].summary

    def test_the_owner_attests_the_baselined_rows_and_the_item_goes_away(self) -> None:
        agent, undeclared, _owner = _live_shape()
        health_signals()

        with pinned_loop_principal(""):
            attested = attest_current_settings()

        assert attested == sorted(agent + undeclared)
        assert health_signals().signals == ()
        _agent_sets(agent[0], value=True)
        assert [item.key for item in tampered_gate_settings()] == [agent[0]]

    def test_an_owner_write_to_a_baselined_row_replaces_the_baseline(self) -> None:
        agent, _undeclared, _owner = _live_shape()
        health_signals()

        _owner_sets(agent[0], value=True)

        assert tampered_gate_settings() == []
        assert "16 gate settings predate" in health_signals().signals[0].summary

    def test_neither_the_summary_nor_the_finding_shows_a_value(self) -> None:
        agent, _undeclared, _owner = _live_shape()
        health_signals()
        ConfigSetting.objects.filter(key=agent[0]).update(value=["someone-private"])

        found = tampered_gate_settings()

        assert "someone-private" not in found[0].line
        assert "someone-private" not in health_signals().signals[0].summary


class TestTheBaselineIsEstablishedByTheOwnerOnly(TestCase):
    def test_an_attestation_of_an_empty_store_still_makes_the_next_gate_off_row_critical(self) -> None:
        with pinned_loop_principal(""):
            assert attest_current_settings() == []
        _agent_sets(GATE, value=False)

        assert [signal.severity for signal in health_signals().signals] == [KnownIssue.Severity.CRITICAL]

    def test_an_agent_cannot_attest(self) -> None:
        _agent_sets(GATE, value=False)
        with pinned_loop_principal(AGENT), pytest.raises(AttestationRefusedError):
            attest_current_settings()
        assert ConfigSettingChange.objects.filter(action="attest").count() == 0


def _human_escape(*, approve: bool, pk_note: str = "") -> GateEscape:
    scope = EscapeScope(
        gate="gate_bypass",
        reason="honest false positive",
        actor="agent:sess",
        subject="/srv/app/work",
        head="a" * 40,
        action_digest="d" * 64,
        session_id="sess",
        call_id="c1",
    )
    with pinned_loop_principal(""):
        row = GateEscape.objects.grant_human(scope, issuer_id="the-owner", ttl=timedelta(hours=1))
    if approve:
        question = DeferredQuestion.objects.create(
            dedupe_marker="owner-action:escape:x",
            evidence={"action": {"kind": "escape", "target": "gate_bypass", "binding": scope.binding()}},
        )
        DeferredQuestionAudit.objects.create(
            question=question,
            action="carried_out",
            resolver_id="the-owner",
            note=pk_note or f"Approved one gate escape {row.pk}.",
        )
    return row


class TestAHumanEscapeNeedsTheAnsweredCard(TestCase):
    def test_a_grant_the_owner_approved_through_a_card_is_genuine(self) -> None:
        _human_escape(approve=True)
        assert forged_human_escapes() == []

    def test_a_human_row_created_by_orm_code_with_no_answered_card_is_flagged(self) -> None:
        row = _human_escape(approve=False)
        assert forged_human_escapes() == [row]

    def test_an_audit_row_for_another_grant_does_not_vouch_for_this_one(self) -> None:
        row = _human_escape(approve=True, pk_note="Approved one gate escape 99999.")
        assert forged_human_escapes() == [row]

    def test_an_agent_issued_row_is_not_judged_here(self) -> None:
        GateEscape.objects.create(
            gate="plan_gate",
            reason="r",
            actor="a",
            issuer_kind=GateEscape.Issuer.AGENT,
            issuer_id="a",
            subject="s",
            action_digest="d",
            session_id="s",
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        assert forged_human_escapes() == []


class TestTheOwnerSeesItOnTheTick(TestCase):
    def _tamper(self) -> None:
        _owner_sets(GATE, value=True)
        _agent_sets(GATE, value=False)

    def test_the_tick_records_one_critical_issue_and_health_goes_red(self) -> None:
        self._tamper()

        assert reconcile_health().status == HealthStatus.RED

        issue = KnownIssue.objects.get(kind=TAMPER_KIND)
        assert issue.severity == KnownIssue.Severity.CRITICAL
        assert issue.is_open

    def test_a_forged_human_escape_is_in_the_same_single_item(self) -> None:
        self._tamper()
        _human_escape(approve=False)

        reconcile_health()

        assert KnownIssue.objects.filter(kind=TAMPER_KIND).count() == 1
        assert "escape" in KnownIssue.objects.get(kind=TAMPER_KIND).summary

    def test_repeating_the_tick_leaves_one_row(self) -> None:
        self._tamper()

        reconcile_health()
        reconcile_health()

        assert KnownIssue.objects.filter(kind=TAMPER_KIND).count() == 1

    def test_the_issue_clears_itself_once_the_owner_resolves_the_drift(self) -> None:
        self._tamper()
        reconcile_health()

        _owner_sets(GATE, value=False)
        reconcile_health()

        assert not KnownIssue.objects.get(kind=TAMPER_KIND).is_open

    def test_dismissing_the_issue_does_not_turn_health_green(self) -> None:
        self._tamper()
        reconcile_health()
        issue = KnownIssue.objects.get(kind=TAMPER_KIND)

        assert KnownIssue.objects.dismiss(issue.pk) is False

        assert read_health().status == HealthStatus.RED

    def test_a_clean_state_records_nothing(self) -> None:
        _owner_sets(GATE, value=False)

        reconcile_health()

        assert not KnownIssue.objects.filter(kind=TAMPER_KIND).exists()
