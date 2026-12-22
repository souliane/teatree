from teatree.dash.views.board import board, board_columns_partial, board_lifecycle, board_prs_partial
from teatree.dash.views.cycle_time import cycle_time
from teatree.dash.views.health import health, health_bands_partial, skipped_start
from teatree.dash.views.interchange import interchange, interchange_export, interchange_import
from teatree.dash.views.live import live, live_body_partial
from teatree.dash.views.loops import loop_cadence, loops, loops_table_partial, mode_switch
from teatree.dash.views.presets import (
    preset_action,
    preset_create,
    preset_delete,
    preset_entry,
    preset_meta,
    preset_rename,
    preset_use,
    presets,
)
from teatree.dash.views.schedules import (
    schedule_activate,
    schedule_create,
    schedule_delete,
    schedule_rename,
    schedule_slot,
    schedule_slot_delete,
)
from teatree.dash.views.sessions import sessions
from teatree.dash.views.settings import (
    settings,
    settings_group,
    settings_readouts,
    settings_restore,
    settings_seed_set,
    settings_set,
)
from teatree.dash.views.skills import skills, skills_refresh
from teatree.dash.views.tickets import task_action, ticket_drawer, ticket_transition
from teatree.dash.views.transcript import transcript

__all__ = [
    "board",
    "board_columns_partial",
    "board_lifecycle",
    "board_prs_partial",
    "cycle_time",
    "health",
    "health_bands_partial",
    "interchange",
    "interchange_export",
    "interchange_import",
    "live",
    "live_body_partial",
    "loop_cadence",
    "loops",
    "loops_table_partial",
    "mode_switch",
    "preset_action",
    "preset_create",
    "preset_delete",
    "preset_entry",
    "preset_meta",
    "preset_rename",
    "preset_use",
    "presets",
    "schedule_activate",
    "schedule_create",
    "schedule_delete",
    "schedule_rename",
    "schedule_slot",
    "schedule_slot_delete",
    "sessions",
    "settings",
    "settings_group",
    "settings_readouts",
    "settings_restore",
    "settings_seed_set",
    "settings_set",
    "skills",
    "skills_refresh",
    "skipped_start",
    "task_action",
    "ticket_drawer",
    "ticket_transition",
    "transcript",
]
