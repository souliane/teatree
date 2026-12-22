"""The smoke checks only the worker can run: a slot has no control database, so the run records them as not testable.

The worker fills each row after the merge from what the factory itself recorded; the probes are registered under the
same ids in the ``WORKER_CHECKS`` table of the connector probes module.
"""

from teatree.smoke.smoke_check import Check

LIVE_TASK_SETTING = "smoke_live_task"
CONTROL_DB_KEY = "provision_max_concurrency"
COLLEAGUE_REVIEW_PROBE = "src/teatree/smoke/colleague_review_probe.py"
DASHBOARD_PAGES = ("board", "cycle_time", "health", "live", "loops", "presets", "requests", "sessions", "settings")
_EVENT_EVIDENCE = "the number of wakes counted, of events stored and of events still waiting, never a payload"


def _event(event_id: str, what: str) -> Check:
    return Check(
        event_id,
        "forge events",
        f"The factory acts at once on {what} of this run's merge request: the ship loop is woken, and an event is "
        "kept only while it cannot be handled.",
        "The events this run's own merge request caused; nothing new is sent.",
        _EVENT_EVIDENCE,
        after_merge_request=True,
        after_merge=True,
    )


def _live(check_id: str, act: str, evidence: str) -> Check:
    return Check(
        check_id,
        "live control",
        f"{act} With no task named in the setting {LIVE_TASK_SETTING} the worker leaves it not testable yet. The id "
        "has to name a task still running when the worker reads it after the merge, so an id set before the run is "
        "likely stale by then.",
        f"The one running task the setting {LIVE_TASK_SETTING} names.",
        evidence,
        after_merge=True,
    )


WORKER_RUN_CHECKS: tuple[Check, ...] = (
    _event("event-merge-request", "a change"),
    _event("event-note", "a note"),
    _event("event-pipeline", "a finished pipeline"),
    Check(
        "event-wakes-ship",
        "forge events",
        "The ship loop ran after the last wake an event of this run caused.",
        "The wake counters and the ship loop's last run time, read only.",
        "the minute of the last wake and whether the ship loop ran after it",
        after_merge=True,
    ),
    Check(
        "coord-level",
        "coordinator",
        "Offer one fixed message from a sender the factory does not know to the coordinator route: no task may start "
        "and no session may take it.",
        "One made-up message, removed again before the check ends and never posted.",
        "the number of tasks started and of messages taken",
        after_merge=True,
    ),
    Check(
        "coord-down",
        "coordinator",
        "Read the coordinator's own signals: no admin message is unanswered after 120 seconds and no coordinating "
        "task is parked on a usage window.",
        "The readings only.",
        "the unanswered count and the parked count",
        after_merge=True,
    ),
    Check(
        "slack-mention",
        "slack inbound",
        "The latest admin message that mentioned the factory bot while this run was open got its answer. A run "
        "posts as the bot, and the receiver drops the bot's own messages, so the run posts nothing for it.",
        "The admin messages the factory stored while this run was open, read only.",
        "the number of admin mentions read and the seconds until the latest was answered, never a text",
        after_merge=True,
    ),
    Check(
        "dashboard",
        "dashboard",
        "Render each main page of the dashboard once as a signed-in admin, in the worker's own process: "
        f"{', '.join(DASHBOARD_PAGES)}.",
        "The pages, read only; no session is stored.",
        "the number of pages asked and the status of each",
        after_merge=True,
    ),
    Check(
        "admin-pages",
        "Django admin",
        "Render the admin index once as a signed-in admin and request its sign-in page once, not signed in.",
        "Those two pages, read only.",
        "the status of each",
        after_merge=True,
    ),
    Check(
        "control-db",
        "control database",
        f"Write the setting {CONTROL_DB_KEY} with its current value and read it back inside a transaction that is "
        "rolled back, then read the database size and the server version.",
        f"The setting {CONTROL_DB_KEY}; the rollback leaves it as it was.",
        "written and read back, the size and the server version",
        after_merge=True,
    ),
    Check(
        "loops",
        "schedule",
        "Read the loop status: the active preset, the loops with a manual override and the overdue loops.",
        "The status, read only.",
        "the preset name, the number of overrides and of overdue loops",
        after_merge=True,
    ),
    Check(
        "model-routes",
        "model",
        "Read the box probe row of each credential lane a dispatch can use (the subscription and the API key) and "
        "send one fixed prompt on the cloud route when this host has its token broker.",
        "One minimal request per route.",
        "per route: the row state, never a key",
        after_merge=True,
    ),
    Check(
        "slot-ready",
        "agent slot",
        "Read the box probe rows agent-isolation and agent-grant.",
        "The probe rows, read only.",
        "the state of each row",
        after_merge=True,
    ),
    Check(
        "mcp-access",
        "MCP access",
        "Call gitlab_issue on this issue and review_request_check through the MCP access check, as a colleague and as "
        "an admin: the colleague reads the issue and is refused the admin-only tool; the admin gets both.",
        "This issue and the merge request of this run, read only.",
        "per caller and tool: allowed or refused",
        after_merge_request=True,
        after_merge=True,
    ),
    Check(
        "previous-run-reclaimed",
        "teardown",
        "The previous merged smoke run left nothing behind: its checkouts and databases are gone and it left no "
        "unpushed or untracked work. The previous run is read because this run's own teardown can end after the "
        "follow-up scores it.",
        "The previous run's worktree rows, databases and salvage records, read only.",
        "the number of checkouts, of databases and of checkouts with unshipped work left",
        after_merge=True,
    ),
    _live(
        "live-list", "List the live sessions.", "the exit code, the number of sessions and whether the task is listed"
    ),
    _live("live-inspect", "Inspect the task without contacting its agent.", "the exit code and the state"),
    _live(
        "live-steer",
        "Steer the task with one fixed line, twice with the same command id: the repeat returns the first receipt.",
        "the exit code, the outcome and whether the repeat gave the same receipt, never the text",
    ),
    _live(
        "live-follow-up",
        "Send one follow-up to the idle session: it starts a new turn.",
        "the exit code and the outcome",
    ),
    _live("live-pause", "Pause the task.", "the exit code and the outcome"),
    _live(
        "live-resume",
        "Resume the task, then resume it again: the second is refused as not paused.",
        "both exit codes and outcomes",
    ),
    Check(
        "colleague-review-path",
        "colleague review",
        "A colleague's MR posted in the review channel reaches a reviewer: one pass of the review-channel scan on "
        "the real channel ends inside its budget or moves its stored cursor on, and keeps its signals, a new "
        "broadcast of an open colleague MR is dispatched to a reviewer, the review loop and the preset let colleague "
        "reviews run now, the bot reads the channel and the forge, and no broadcast waited hours with no reviewer "
        "task. Its rubric evidence links the "
        f"code that defines it: [colleague_review_probe.py](../../{COLLEAGUE_REVIEW_PROBE}).",
        "The review channel and the forge, read the way the review loop reads them; the new broadcast is kept "
        "inside a transaction that is rolled back and sends nothing.",
        "per reading: the seconds against the budget, the broadcasts left, the reviewer dispatch, the refusal and "
        "the MRs that waited, never a message text",
        after_merge=True,
    ),
)
