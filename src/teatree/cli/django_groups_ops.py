"""The ``t3 teatree`` groups of the instance commands in ``ops/management/commands``.

Each group is named after its management command and runs it in the core runtime, whose settings list the app;
a group with no subcommand forwards its arguments to a command that takes none.
"""

from teatree.cli.django_group import DjangoGroup

OPS_GROUPS: dict[str, DjangoGroup] = {
    "admin_approve": DjangoGroup(
        (
            "Approve a factory merge request in an admin's name, for one exact commit, from a hand "
            "session. Every refusal comes before the first write; the forge receives the sha, so a head"
            " that moves is refused there as well."
        ),
        [],
        core_dispatch=True,
    ),
    "asks": DjangoGroup(
        "The owner-ask store: what the owner asked, as pointer and summary, and its progress.",
        [
            (
                "status",
                (
                    "Counts per state, each open ask with its idle time and versions, every unfiled message and"
                    " held fallback."
                ),
            ),
            ("flush", "Refuse while anything the session still runs is not in the ledger."),
            ("list", "One line per ask."),
            ("show", "One ask in full: every version, message and event."),
            (
                "add",
                (
                    "Record an ask the owner gave outside Slack and the transcripts: only a digest and your "
                    "summary are kept."
                ),
            ),
            (
                "propose",
                "Propose narrowing, deferring or rewording an ask; nothing changes until the owner accepts it.",
            ),
            (
                "restate",
                (
                    "Write the factory's reading of an owner ask: the person confirms it on a card before "
                    "anything is built."
                ),
            ),
            (
                "file",
                ("Give an owner message its one disposition: a new ask, an existing ask, a card answer, or no ask."),
            ),
            ("evidence", "Record evidence for an ask, and optionally move it one step forward with it."),
            (
                "ack",
                ("Acknowledge a delivered ask, or put a proposed version in force, on the owner's own direct message."),
            ),
            ("withdraw", "Withdraw an ask on the owner's own direct message."),
            ("flag", "Flag an ask on the owner's own direct message, so the stalled-work alarm watches it."),
            (
                "wait",
                (
                    "Accept a wait on the owner's own direct message: the stalled-work alarm stays quiet "
                    "through that day."
                ),
            ),
            (
                "import",
                (
                    "Import JSON or markdown (--markdown PATH --day YYYY-MM-DD) and DM tickets: digests and "
                    "summaries only."
                ),
            ),
            (
                "link",
                ("Name the session agent working an ask, so the loop starts no second worker until it goes stale."),
            ),
            ("need", "Ask the owner for an input the work cannot go on without: one card, answered in their own DMs."),
            ("tick", "Run message filing on every pass and dispatch ask workers while the ask loop is on."),
            (
                "verify",
                (
                    "Re-read every forge, file and snippet reference and flag the asks whose artefact changed; "
                    "exits 1 on any."
                ),
            ),
            ("raise", "Raise a deferral: read on its due day, closed when its check passes, else given a worker."),
        ],
        core_dispatch=True,
    ),
    "backfill_instance_labels": DjangoGroup(
        "The unmarked owner's label on the bot's open unlabelled items.",
        [],
        core_dispatch=True,
    ),
    "bootstrap_admin": DjangoGroup(
        "Register the first admin of a fresh instance; refused once a different admin exists.",
        [],
        core_dispatch=True,
    ),
    "boot_converge": DjangoGroup(
        ("Run the named init stages (prepare, secrets, agent-home, model-lane, settle, slack, verify) in one process."),
        [],
        core_dispatch=True,
    ),
    "box": DjangoGroup(
        "The deployed factory box, read without changing it.",
        [
            ("probe", "Run inside the box's worker: the connector, model-credential, skill, setup, loop and CLI rows."),
            (
                "forge-reach",
                (
                    "Report how connects to the forge and Slack ended, per hour, vantage, destination and "
                    "address family."
                ),
            ),
            (
                "names",
                (
                    "List the loop, setting, task and overlay names box rows store, and whether the running "
                    "code knows each."
                ),
            ),
        ],
        core_dispatch=True,
    ),
    "coordinator": DjangoGroup(
        "Whether the resident coordinator is alive, read from rows and live sessions.",
        [
            (
                "status",
                ("Generation, seat, last beat and last turn; exits 1 while the resident holds its seat but is stale."),
            ),
        ],
        core_dispatch=True,
    ),
    "critic_waiver": DjangoGroup(
        ("Waive one LLM merge-critic item (test_value or cleanliness) on a ticket; no other check can be waived."),
        [],
        core_dispatch=True,
    ),
    "db_reclaim": DjangoGroup(
        "The database rung of the disk reclaim ladder: list what it would drop, or drop it.",
        [
            ("list", "List every database with whether the rung would drop it and why; drops nothing."),
            ("apply", "Drop the databases the list shows as dropped."),
        ],
        core_dispatch=True,
    ),
    "decision_model": DjangoGroup(
        "Compare the language model and the self-hosted decision model on closed questions.",
        [
            (
                "compare",
                ("Print each case's answers, probabilities and latencies, then agreement, accuracy and latency."),
            ),
            (
                "evaluate",
                "Per kind: agreement with each committed case's gold answer, and the kind's own threshold tried.",
            ),
            (
                "replay",
                "Per kind: agreement with what the factory recorded, sure answers that disagree, and unclear answers.",
            ),
        ],
        core_dispatch=True,
    ),
    "deployment_mode": DjangoGroup(
        "The deployment mode recorded in the control database: record it at first init, or change it.",
        [
            ("record", "Record the setting's mode when none is recorded; refuse a setting the record disagrees with."),
            ("change", "Record MODE in place of the recorded one; then set the setting to it and restart the roles."),
        ],
        core_dispatch=True,
    ),
    "events": DjangoGroup(
        "Where GitLab and GitHub events come from, and what became of the ones that failed.",
        [
            ("hooks", "Make projects deliver merge request, note, pipeline, push, issue events to a URL (--dry-run)."),
            ("github-hooks", "Make GitHub repositories deliver the events the receiver takes to it (--dry-run)."),
            ("dead-letters", "List the deliveries whose handling kept failing."),
            (
                "catch-up",
                "Replay what changed in projects into the event route; a change already received is a duplicate.",
            ),
            ("replay", "Hand a stored delivery back to its handlers with a fresh retry budget."),
        ],
        core_dispatch=True,
    ),
    "factory_secrets": DjangoGroup(
        "List and check the factory's mounted credentials; only a pipe reader is handed one.",
        [
            ("set", "Refused: name the Secret Manager secret NAME is read from, where its value is changed."),
            (
                "plug",
                (
                    "Write the value piped on stdin as KIND [LABEL] of the active operator --handle names; "
                    "never a terminal."
                ),
            ),
            ("ls", "Every Secret Manager secret this venue mounts, by id; never a value."),
            ("count", "How many accounts of POOL the venue mounts."),
            ("has", "Exit 0 when NAME holds a value wherever this venue keeps it, 1 when it does not."),
            (
                "slack-bot-held",
                ("Exit 0 when the bot token of the Slack prefix boot and the listener use is held, 1 when it is not."),
            ),
            (
                "forge-auth",
                ("Log git and glab in to GitLab with the stored factory PAT, or log them out when none is stored."),
            ),
            (
                "git-credential",
                ("Git's credential-helper protocol for the project at PATH, including an authorized hook identity."),
            ),
            ("explain", "Explain."),
            ("learn-projects", "Learn the numeric id of each factory project; failures warn."),
            ("audit", "Every secret label, where this venue holds it and what is wrong with it; exits 1 on a finding."),
        ],
        core_dispatch=True,
    ),
    "forge_read": DjangoGroup(
        "Read any project through the worker: GET only, with the reason for the read.",
        [],
        core_dispatch=True,
    ),
    "forge_writer": DjangoGroup(
        "Does the boundary around the product writes hold, and which owner pool is held?.",
        [
            ("probe", "Run inside the box's worker: the writer, the metadata server, Secret Manager and the bot."),
            (
                "measure",
                ("The acceptance measurement of the writer rules, read only: exit 0 only when all six rows are ok."),
            ),
            (
                "owner-verbs",
                (
                    "Run inside the worker: PASS or GAP for each approve and merge row in the writer's own log,"
                    " read only."
                ),
            ),
            (
                "owner-pool-status",
                (
                    "Run inside the writer: load the owner pool as the writer does and print its source, class "
                    "and account."
                ),
            ),
        ],
        core_dispatch=True,
    ),
    "github_app": DjangoGroup(
        "The factory GitHub App: its manifest, its registration and its installations.",
        [
            ("manifest", "Print the App's manifest; with --form, a page that creates the App from it."),
            ("register", "Exchange the code for the App's id, key and webhook secret; the secrets go to files."),
            ("status", "The installations the ledger holds, with their confirmed and pending repositories."),
            ("confirm-repos", "Confirm pending repositories GitHub reports in the installation."),
        ],
        core_dispatch=True,
    ),
    "hand_over_backlog": DjangoGroup(
        "The issues this box is not working, handed to another box.",
        [],
        core_dispatch=True,
    ),
    "intake_skipped": DjangoGroup(
        "The start proposals the owner skipped, requeueing one, starting any issue, and the intake preview.",
        [
            ("skipped", "List the skipped start proposals, newest first: url, title, requester, skip time and age."),
            ("preview", "List each issue assigned to the factory with the decision a tick would take; writes nothing."),
            ("start", "Start an issue now when an admin runs this at a terminal; a headless run starts nothing."),
            (
                "requeue",
                (
                    "Put a skipped issue back in the queue: the start question is asked again when intake next "
                    "admits it."
                ),
            ),
        ],
        core_dispatch=True,
    ),
    "measure_identity_read": DjangoGroup(
        ("Measure the identity read side on this box: fingerprints and counts only, no login or setting written."),
        [],
        core_dispatch=True,
    ),
    "mutant_table": DjangoGroup(
        "Measure | show | justify | check: which added tests kill a unique mutant.",
        [
            ("measure", "Measure the head's added tests and keep the table."),
            ("show", "Print each mutant with its killing tests, then a verdict per added test."),
            ("justify", "Keep a listed test; editing the test voids this."),
            (
                "check",
                ("Report mutation findings on stderr without blocking a push, as `t3 push` does before it pushes."),
            ),
        ],
        core_dispatch=True,
    ),
    "notion": DjangoGroup(
        "Capture Notion pages over time and diff the captures.",
        [
            ("snapshot", "Capture the page now and add it to the history."),
            ("diff", "Diff the page between the capture at ``--since`` and the newest one."),
            ("import-captures", "Seed the history from page fetches a hand session already left on disk."),
        ],
        core_dispatch=True,
    ),
    "operator_role": DjangoGroup(
        "An admin gives or takes back the admin role.",
        [],
        core_dispatch=True,
    ),
    "operators": DjangoGroup(
        "The people the factory admits: invite, a sign-in link, and the smoke of one person's path.",
        [
            (
                "invite",
                ("Create or update the user and its forge and Slack identities from the registry row; safe to repeat."),
            ),
            (
                "sign-in-link",
                (
                    "Print the path of a one-use sign-in link, good for two minutes: append it to the "
                    "dashboard's address."
                ),
            ),
            (
                "smoke",
                (
                    "Check one person's whole path, one line per check, and stop with a failing exit at the "
                    "first that fails."
                ),
            ),
        ],
        core_dispatch=True,
    ),
    "outlook": DjangoGroup(
        "Read one person's own mail and calendar headlessly, never writing.",
        [
            ("messages", "List sent and received mail, newest first; drafts are never listed."),
            ("show", "Print one mail with its body as text."),
            ("events", "List calendar occurrences in a window, oldest first, times in UTC."),
        ],
        core_dispatch=True,
    ),
    "pr_chain": DjangoGroup(
        "Multi-MR chain helpers around teatree-core ``pr``.",
        [
            ("ensure-worktree", "Attach an orphan on-disk worktree to a terminal Ticket row."),
        ],
        core_dispatch=True,
    ),
    "retire_foreign_review_requests": DjangoGroup(
        "Retire explicitly listed foreign-authored review-request rows without deleting history.",
        [],
        core_dispatch=True,
    ),
    "scorecard": DjangoGroup(
        "The stored scorecard of a ticket or a merge request, read from the database only.",
        [
            ("show", "Print one stored card; a card that was never computed is an error."),
            (
                "annotate",
                ("Record a dated wait outside the factory (the owner paused the ticket) before the ticket merges."),
            ),
        ],
        core_dispatch=True,
    ),
    "smoke": DjangoGroup(
        "File the factory smoke ticket on the factory repo, or say where the open one is.",
        [
            ("start", "File the smoke issue and start it at once: no start card and no intake slot."),
            (
                "short",
                "Run the short tier: scripted steps with no human and no merge, one fix ticket per step that failed.",
            ),
            ("status", "Name the open smoke run; writes nothing."),
        ],
        core_dispatch=True,
    ),
    "started_tickets": DjangoGroup(
        "What the sweep would do to each started ticket, and a run's publish and fetch.",
        [
            ("report", "Classify every started ticket and name the action the next sweep takes; writes nothing."),
            (
                "publish",
                ("Push the commits the ticket's checkouts hold on no remote, then read the merge request head back."),
            ),
            (
                "fetch-refs",
                (
                    "Fetch the named forge refs into the ticket's checkouts through the worker, as origin's "
                    "tracking refs."
                ),
            ),
        ],
        core_dispatch=True,
    ),
}
