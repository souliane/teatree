from dataclasses import dataclass
from enum import StrEnum

from teatree.dash.cycle_time import MergeSummary, MergeWaitRow, OpenPullRequestRow, ScorecardBadge
from teatree.dash.health_bands import ModeBand
from teatree.dash.live import OutcomeRow, QueuedRow, RunningRow
from teatree.dash.loop_control import LoopRow, ModeControl
from teatree.dash.loop_matrix import ActionCell, ActionMatrixRow, LoopCell, LoopMatrixRow
from teatree.dash.pr_board import PrBoardCard
from teatree.dash.preset_editor import PresetCard
from teatree.dash.selectors import KanbanCard, PrChip
from teatree.dash.sessions import SessionRow
from teatree.dash.settings_editor import EditableSetting, SettingsSection
from teatree.dash.settings_readouts import CredentialEntry, ModelPin, SelfRepairRow
from teatree.dash.skill_control import HarnessSkillRow, RequiredSkillRow, TeatreeSkillRow
from teatree.dash.skills import SkillAssurance
from teatree.dash.skipped_starts import SkippedRow
from teatree.dash.telemetry import IncidentRow, TelemetrySource
from teatree.dash.ticket_detail import AttemptRow, TaskRow, TicketDetail, TransitionRow
from teatree.dash.ticket_detail import SessionRow as TicketSessionRow
from teatree.dash.transcript import TranscriptEntry
from teatree.dash.views.inbox import InboxCard, KeptBackCard
from teatree.dash.views.requests import CardTally, RequestRow
from teatree.loops.live import LoopStatusEntry
from teatree.loops.preset_status import PresetSummary

COMPONENT_DIR = "dash/components"


class ObjectType(StrEnum):
    LOOP = "loop"
    TICKET = "ticket"
    ATTEMPT = "attempt"
    SESSION = "session"
    FINDING = "finding"
    PRESET = "preset"
    SETTING = "setting"
    SKILL = "skill"
    MR = "mr"
    ADMIN_CARD = "admin_card"
    MODE = "mode"


@dataclass(frozen=True, slots=True)
class ObjectComponent:
    template: str
    home: str
    full: tuple[str, ...]
    variants: tuple[str, ...]
    view_models: tuple[type, ...]
    extra_fields: frozenset[str] = frozenset()


COMPONENTS: dict[ObjectType, ObjectComponent] = {
    ObjectType.LOOP: ObjectComponent(
        template=f"{COMPONENT_DIR}/loop_row.html",
        home="dash:loops",
        full=("full", "slot"),
        variants=("full", "slot", "name", "switch"),
        view_models=(LoopRow, LoopStatusEntry, LoopMatrixRow, LoopCell),
    ),
    ObjectType.TICKET: ObjectComponent(
        template=f"{COMPONENT_DIR}/ticket.html",
        home="dash:board_lifecycle",
        full=("card",),
        variants=("card", "detail", "compact", "history", "skipped"),
        view_models=(KanbanCard, TicketDetail, TransitionRow, SkippedRow),
    ),
    ObjectType.ATTEMPT: ObjectComponent(
        template=f"{COMPONENT_DIR}/attempt_row.html",
        home="dash:live",
        full=("queue", "outcome"),
        variants=("queue", "outcome", "task", "compact", "ran_with", "assurance"),
        view_models=(QueuedRow, OutcomeRow, TaskRow, AttemptRow, SkillAssurance),
    ),
    ObjectType.SESSION: ObjectComponent(
        template=f"{COMPONENT_DIR}/session_row.html",
        home="dash:sessions",
        full=("full",),
        variants=("full", "running", "compact", "transcript"),
        view_models=(SessionRow, RunningRow, TicketSessionRow, TranscriptEntry),
    ),
    ObjectType.FINDING: ObjectComponent(
        template=f"{COMPONENT_DIR}/finding_row.html",
        home="dash:health",
        full=("issue", "incident", "source"),
        variants=("issue", "incident", "stopped", "source", "notice", "count"),
        view_models=(IncidentRow, TelemetrySource),
        extra_fields=frozenset({"evidence_url", "severity"}),
    ),
    ObjectType.PRESET: ObjectComponent(
        template=f"{COMPONENT_DIR}/preset_row.html",
        home="dash:presets",
        full=("full",),
        variants=("full", "line"),
        view_models=(PresetCard, PresetSummary, ActionMatrixRow, ActionCell),
    ),
    ObjectType.SETTING: ObjectComponent(
        template=f"{COMPONENT_DIR}/setting_row.html",
        home="dash:settings",
        full=("editable", "pane"),
        variants=("editable", "pane", "behaviour", "model", "credential", "repair"),
        view_models=(EditableSetting, SettingsSection, ModelPin, CredentialEntry, SelfRepairRow),
    ),
    ObjectType.SKILL: ObjectComponent(
        template=f"{COMPONENT_DIR}/skill_row.html",
        home="dash:skills",
        full=("teatree", "required", "harness"),
        variants=("teatree", "required", "harness", "chip"),
        view_models=(TeatreeSkillRow, RequiredSkillRow, HarnessSkillRow),
    ),
    ObjectType.MR: ObjectComponent(
        template=f"{COMPONENT_DIR}/mr.html",
        home="dash:board",
        full=("card",),
        variants=("card", "chip", "merged", "open_age", "share", "speed", "interventions"),
        view_models=(PrBoardCard, PrChip, MergeWaitRow, OpenPullRequestRow, ScorecardBadge, MergeSummary),
    ),
    ObjectType.ADMIN_CARD: ObjectComponent(
        template=f"{COMPONENT_DIR}/admin_card.html",
        home="dash:requests",
        full=("tally", "request"),
        variants=("tally", "request", "kept_back", "inbox"),
        view_models=(CardTally, RequestRow, InboxCard, KeptBackCard),
    ),
    ObjectType.MODE: ObjectComponent(
        template=f"{COMPONENT_DIR}/mode.html",
        home="dash:loops",
        full=("full",),
        variants=("full", "compact"),
        view_models=(ModeBand, ModeControl),
    ),
}
