"""Detect an owner-decided setting, or a human escape grant, that the owner channel does not explain.

The settings the taxonomy marks as the owner's decision (a gate switch, the master fail-open switch, an
authorization field) are compared as SETS: the ``(scope, key, value)`` triples the owner channel last decided
against the triples live in ``ConfigSetting``. An INSERT, an UPDATE and a DELETE all change the set, whichever
column order or timestamp the writer chose, so the comparison never reads ``updated_at``.

The owner channel is the ledger of ``ConfigSettingChange`` rows written by anything that is not an agent session:
the owner's own terminal (no session principal resolves, so the writer is the anonymous owner), a deploy seed, or an
explicit :func:`attest_current_settings`. A write made while an agent session's principal resolves records that
session as its writer, so it never counts as a decision: a script, a heredoc, ``python -c`` running the CLI or a
symlinked ``t3`` all land as a difference. A human ``GateEscape`` row needs the answered owner card that granted it.

Rows that predate the ledger have no owner-channel record to compare with. The first run records them once as
``legacy`` (no owner id is needed for that), reports them as one plain yellow item and never as critical, and flags
only a difference that appears AFTER the baseline. A row an owner-channel record already explains is never baselined,
so one that disagrees with its record is critical on the first run too. Attesting from outside an agent session turns
the baselined rows into the owner's decisions.

This is tamper-evident, not tamper-proof. The writer is named from the session environment, so a process that removes
or overrides it before writing is recorded as the owner and stays silent, and a script that forges ``authorized_by``
does too; the baseline also accepts whatever is live when it is first taken. The tick runs this through
:func:`health_signals`, so a difference shows on the health chip as one item the agent cannot dismiss.
"""

import re
from dataclasses import dataclass

from django.db import transaction

from teatree.config.enums import SettingChangeAction
from teatree.config.setting_taxonomy import owner_only_reason
from teatree.config.value_visibility import MASKED
from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.config_setting_change import ConfigSettingChange
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.known_issue import KnownIssue
from teatree.core.session_identity import LOOP_RUNNER_SESSION_ID, loop_principal

TAMPER_KIND = "gate_tamper"
AGENT_SESSION = "agent session"
OWNER_ATTESTATION = "owner-attest"
LEGACY_WRITER = "legacy-baseline"
_BASELINE_KEY = "owner-decided-settings"
_DECIDING_ACTIONS = frozenset(
    {SettingChangeAction.SET, SettingChangeAction.SEED, SettingChangeAction.ATTEST, SettingChangeAction.LEGACY}
)
_SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_ABSENT = object()
_SUMMARY_LIMIT = 500

type Coordinate = tuple[str, str]


class AttestationRefusedError(RuntimeError):
    """Raised when an agent session tries to attest the live settings as the owner's decisions."""


@dataclass(frozen=True, slots=True)
class Tamper:
    key: str
    scope: str
    stored: object
    recorded: object
    why: str

    @property
    def where(self) -> str:
        return self.scope or "global"

    @property
    def line(self) -> str:
        if all(value is None or isinstance(value, bool) for value in (self.stored, self.recorded)):
            what = f"is {self._word(self.stored)} but the owner channel recorded {self._word(self.recorded)}"
        else:
            what = "differs from what the owner channel recorded"
        return f"{self.key} [{self.where}] {what} ({self.why})"

    @staticmethod
    def _word(value: object) -> str:
        return "absent" if value is None else repr(value)


@dataclass(frozen=True, slots=True)
class Decision:
    value: object
    legacy: bool


def is_agent_writer(written_by: str) -> bool:
    """Whether a ledger row's writer is an agent session or the loop runner rather than the owner's own channel."""
    return (
        not written_by
        or written_by == LOOP_RUNNER_SESSION_ID
        or written_by.startswith("agent:")
        or _SESSION_ID.match(written_by) is not None
    )


def acting_as_agent() -> bool:
    """Whether the process running this resolves to a session principal (an agent), not the owner's terminal."""
    return bool(loop_principal()[0])


def _decisions() -> dict[Coordinate, Decision]:
    """The ``(scope, key) -> Decision`` the owner channel last made, replaying only non-agent ledger rows in order."""
    keys = [
        key for key in ConfigSettingChange.objects.values_list("key", flat=True).distinct() if owner_only_reason(key)
    ]
    decisions: dict[Coordinate, Decision] = {}
    for change in ConfigSettingChange.objects.filter(key__in=keys).order_by("changed_at", "pk"):
        if is_agent_writer(change.written_by):
            continue
        coordinate = (change.scope, change.key)
        if change.action in _DECIDING_ACTIONS:
            decisions[coordinate] = Decision(change.new_value, legacy=change.action == SettingChangeAction.LEGACY)
        elif change.action == SettingChangeAction.CLEAR:
            decisions.pop(coordinate, None)
    return decisions


def ensure_baseline() -> bool:
    """Record once, as ``legacy``, the live owner-decided rows no owner-channel record explains; True when it wrote."""
    if ConfigSettingChange.objects.filter(action=SettingChangeAction.BASELINE).exists():
        return False
    explained = _decisions().keys()
    with transaction.atomic():
        ConfigSettingChange.record(
            key=_BASELINE_KEY,
            scope="",
            action=SettingChangeAction.BASELINE,
            values=(None, None),
            written_by=LEGACY_WRITER,
        )
        for (scope, key), value in sorted(_live_settings().items()):
            if (scope, key) not in explained:
                ConfigSettingChange.record(
                    key=key,
                    scope=scope,
                    action=SettingChangeAction.LEGACY,
                    values=(None, value),
                    written_by=LEGACY_WRITER,
                )
    return True


def _live_settings() -> dict[Coordinate, object]:
    return {(row.scope, row.key): row.value for row in ConfigSetting.objects.all() if owner_only_reason(row.key)}


def _same(decided: object, live: object) -> bool:
    return decided == live or (decided == MASKED and live is not _ABSENT)


def _latest_writer(coordinate: Coordinate) -> str:
    scope, key = coordinate
    latest = ConfigSettingChange.objects.filter(key=key, scope=scope).order_by("-changed_at", "-pk").first()
    return latest.written_by if latest is not None else ""


def _differences(decisions: dict[Coordinate, object], live: dict[Coordinate, object]) -> list[Tamper]:
    found: list[Tamper] = []
    for coordinate in sorted(decisions.keys() | live.keys()):
        decided, stored = decisions.get(coordinate, _ABSENT), live.get(coordinate, _ABSENT)
        if _same(decided, stored):
            continue
        writer = _latest_writer(coordinate)
        why = (
            f"last written by an {AGENT_SESSION} ({writer})"
            if is_agent_writer(writer) and writer
            else "no owner-channel write explains it"
        )
        found.append(
            Tamper(
                coordinate[1],
                coordinate[0],
                None if stored is _ABSENT else stored,
                None if decided is _ABSENT else decided,
                why,
            )
        )
    return found


def _expected() -> dict[Coordinate, object]:
    ensure_baseline()
    return {coordinate: decision.value for coordinate, decision in _decisions().items()}


def tampered_gate_settings() -> list[Tamper]:
    """Each owner-decided setting whose live value differs from the owner channel's last decision (set difference)."""
    return _differences(_expected(), _live_settings())


def unattested_settings() -> list[Coordinate]:
    """The baselined rows still waiting for the owner to attest or re-set them."""
    ensure_baseline()
    return sorted(coordinate for coordinate, decision in _decisions().items() if decision.legacy)


def attest_current_settings() -> list[str]:
    """Turn the baselined rows that still hold their baselined value into the owner's decisions; an agent may not."""
    if acting_as_agent():
        message = "an agent session cannot attest the owner's settings; run `t3 doctor` from your own terminal"
        raise AttestationRefusedError(message)
    live = _live_settings()
    attested: set[str] = set()
    for scope, key in unattested_settings():
        value = live.get((scope, key), _ABSENT)
        if value is not _ABSENT and _same(_decisions()[scope, key].value, value):
            ConfigSettingChange.record(
                key=key,
                scope=scope,
                action=SettingChangeAction.ATTEST,
                values=(None, value),
                written_by=OWNER_ATTESTATION,
            )
            attested.add(key)
    return sorted(attested)


def forged_human_escapes() -> list[GateEscape]:
    """Human-issued escape grants with no answered owner card that granted exactly that grant."""
    forged: list[GateEscape] = []
    for row in GateEscape.objects.filter(issuer_kind=GateEscape.Issuer.HUMAN):
        scope = EscapeScope(
            gate=row.gate,
            reason="",
            actor=row.actor,
            subject=row.subject,
            head=row.head,
            action_digest=row.action_digest,
            session_id=row.session_id,
            call_id="",
        )
        audits = DeferredQuestionAudit.objects.filter(
            action="carried_out", note=f"Approved one gate escape {row.pk}.", resolver_id=row.issuer_id
        ).select_related("question")
        if not any(_card_binds(audit.question.evidence, scope.binding()) for audit in audits):
            forged.append(row)
    return forged


def _card_binds(evidence: object, binding: str) -> bool:
    action = evidence.get("action") if isinstance(evidence, dict) else None
    return isinstance(action, dict) and action.get("kind") == "escape" and action.get("binding") == binding


def health_signals() -> SignalCollection:
    """At most one health signal: the owner channel disagrees with the store, or baselined rows await the owner."""
    tampered = tampered_gate_settings()
    forged = forged_human_escapes()
    if tampered or forged:
        parts = []
        if tampered:
            keys = ", ".join(sorted(f"{item.key} [{item.where}]" for item in tampered))
            parts.append(f"owner-decided settings differ from the owner-channel record: {keys}")
        if forged:
            parts.append(f"{len(forged)} human escape grant(s) with no answered owner card")
        return _signal("gate-settings-tampered", KnownIssue.Severity.CRITICAL, "; ".join(parts))
    if waiting := unattested_settings():
        count = len(waiting)
        noun, verb = ("setting", "predates") if count == 1 else ("settings", "predate")
        return _signal(
            "gate-settings-unattested",
            KnownIssue.Severity.WARNING,
            f"{count} gate {noun} {verb} the tamper ledger: re-confirm or attest once by running `t3 doctor` "
            "from your own terminal (the writer is named from the session environment, so a write that removes it "
            "is recorded as yours and is not flagged)",
        )
    return SignalCollection()


def _signal(fingerprint: str, severity: str, summary: str) -> SignalCollection:
    return SignalCollection(
        (HealthSignal(fingerprint=fingerprint, severity=severity, kind=TAMPER_KIND, summary=summary[:_SUMMARY_LIMIT]),)
    )


__all__ = [
    "AGENT_SESSION",
    "LEGACY_WRITER",
    "TAMPER_KIND",
    "AttestationRefusedError",
    "Decision",
    "Tamper",
    "acting_as_agent",
    "attest_current_settings",
    "ensure_baseline",
    "forged_human_escapes",
    "health_signals",
    "is_agent_writer",
    "tampered_gate_settings",
    "unattested_settings",
]
