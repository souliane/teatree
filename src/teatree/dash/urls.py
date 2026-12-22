"""URL config for the ``teatree.dash`` admin dashboard app.

Mounted at ``/dash/`` by the project URLconf. Full-page GETs render the pages
(board / health / loops / presets / settings); the ``*_partial`` and ``readouts``
routes serve the htmx-poll fragments; the POST routes are the CSRF-protected
mutations.
"""

from django.urls import path
from django.views.generic.base import RedirectView

from teatree.dash.access_policy import guard_all
from teatree.dash.views import (
    board,
    board_columns_partial,
    board_lifecycle,
    board_prs_partial,
    cycle_time,
    health,
    health_bands_partial,
    interchange,
    interchange_export,
    interchange_import,
    live,
    live_body_partial,
    loop_cadence,
    loops,
    loops_table_partial,
    mode_switch,
    preset_action,
    preset_create,
    preset_delete,
    preset_entry,
    preset_meta,
    preset_rename,
    preset_use,
    presets,
    schedule_activate,
    schedule_create,
    schedule_delete,
    schedule_rename,
    schedule_slot,
    schedule_slot_delete,
    sessions,
    settings,
    settings_group,
    settings_readouts,
    settings_restore,
    settings_seed_set,
    settings_set,
    skills,
    skills_refresh,
    skipped_start,
    task_action,
    ticket_drawer,
    ticket_transition,
    transcript,
)
from teatree.dash.views.connect_github import connect_github, connect_github_done
from teatree.dash.views.conversations import conversation_say, conversations
from teatree.dash.views.directives import directive
from teatree.dash.views.inbox import inbox, inbox_answer
from teatree.dash.views.requests import requests

app_name = "dash"

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="dash:board", permanent=False), name="index"),
    path("board/", board, name="board"),
    path("board/prs/", board_prs_partial, name="board_prs"),
    path("board/lifecycle/", board_lifecycle, name="board_lifecycle"),
    path("board/columns/", board_columns_partial, name="board_columns"),
    path("cycle-time/", cycle_time, name="cycle_time"),
    path("health/", health, name="health"),
    path("health/bands/", health_bands_partial, name="health_bands"),
    path("health/skipped/<str:verb>/", skipped_start, name="skipped_start"),
    # Retired: the config page merged into /dash/settings/. Kept as a redirect so an old
    # bookmark, doc link or skill reference lands on the page that absorbed it.
    path("config/", RedirectView.as_view(pattern_name="dash:settings", permanent=False), name="config"),
    path("live/", live, name="live"),
    path("live/body/", live_body_partial, name="live_body"),
    path("loops/", loops, name="loops"),
    path("loops/table/", loops_table_partial, name="loops_table"),
    path("loops/mode/", mode_switch, name="mode-switch"),
    path("loops/cadence/", loop_cadence, name="loop_cadence"),
    path("presets/", presets, name="presets"),
    path("requests/", requests, name="requests"),
    path("conversations/", conversations, name="conversations"),
    path("conversations/say/", conversation_say, name="conversation_say"),
    path("inbox/", inbox, name="inbox"),
    path("inbox/<int:question_id>/answer/", inbox_answer, name="inbox_answer"),
    path("directives/<int:directive_id>/", directive, name="directive"),
    path("presets/entry/", preset_entry, name="preset_entry"),
    path("presets/action/", preset_action, name="preset_action"),
    path("presets/use/", preset_use, name="preset_use"),
    path("presets/create/", preset_create, name="preset_create"),
    path("presets/meta/", preset_meta, name="preset_meta"),
    path("presets/rename/", preset_rename, name="preset_rename"),
    path("presets/delete/", preset_delete, name="preset_delete"),
    path("presets/schedule/", schedule_activate, name="schedule_activate"),
    path("presets/schedule/create/", schedule_create, name="schedule_create"),
    path("presets/schedule/delete/", schedule_delete, name="schedule_delete"),
    path("presets/schedule/rename/", schedule_rename, name="schedule_rename"),
    path("presets/schedule/slot/", schedule_slot, name="schedule_slot"),
    path("presets/schedule/slot/delete/", schedule_slot_delete, name="schedule_slot_delete"),
    path("sessions/", sessions, name="sessions"),
    path("settings/", settings, name="settings"),
    path("settings/github/", connect_github, name="connect_github"),
    path("settings/github/done/", connect_github_done, name="connect_github_done"),
    path("settings/readouts/", settings_readouts, name="settings_readouts"),
    path("settings/group/<path:slug>/", settings_group, name="settings_group"),
    # The edited key rides in the PATH so a row carries no hidden inputs; the scope rides
    # in the query string beside it, since the global scope is the empty string.
    path("settings/set/<str:key>/", settings_set, name="settings_set"),
    path("settings/restore/<str:key>/", settings_restore, name="settings_restore"),
    # A seed field is addressed by its three coordinates rather than a key + scope: the
    # loop / preset / schedule rows are not ConfigSetting rows and have no scope at all.
    path(
        "settings/seed/<str:table>/<str:name>/<str:field>/",
        settings_seed_set,
        name="settings_seed_set",
    ),
    path("skills/", skills, name="skills"),
    path("skills/refresh/", skills_refresh, name="skills_refresh"),
    # Moved out of settings: the dump reaches past the settings store. The export is
    # a bookmarkable GET, so its old address redirects (filters and all); the import was
    # POST-only, which nothing can have bookmarked.
    path(
        "settings/export/",
        RedirectView.as_view(pattern_name="dash:interchange_export", permanent=False, query_string=True),
        name="settings_export",
    ),
    path("import-export/", interchange, name="interchange"),
    path("import-export/export/", interchange_export, name="interchange_export"),
    path("import-export/import/", interchange_import, name="interchange_import"),
    path("tickets/<int:ticket_id>/", ticket_drawer, name="ticket_drawer"),
    path("tickets/<int:ticket_id>/transition/", ticket_transition, name="ticket_transition"),
    # The phase rides in the POST body, not the path: the button set is a drawer
    # concern, and the endpoint validates it against the allowlist either way.
    path("tickets/<int:ticket_id>/enqueue/", task_action, name="task_action"),
    path("transcript/<str:session_id>/", transcript, name="transcript"),
]

urlpatterns = guard_all(urlpatterns)
