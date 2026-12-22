# Management Commands

Generated from the live Django management command registry. Edit the command, not this page.

## `admin_approve`

Approve a factory merge request in an admin's name, for one exact commit, from a hand session. Every refusal comes before the first write; the forge receives the sha, so a head that moves is refused there as well.

## `approval_dial`

| Subcommand | Description |
| --- | --- |
| `set` | Set *action_class*'s trust to *trust* in *overlay*'s dial table (merging) |
| `clear` | Remove *action_class* from *overlay*'s dial table (it falls back to ASK) |
| `show` | Render every class's configured trust, never-fades floor, breach, and verdict |

## `asks`

What the owner asked, as pointer and summary, and how far each ask has come; forward only, with evidence.

| Subcommand | Description |
| --- | --- |
| `status` | Counts per state, open asks with idle time and versions, unfiled requests and held fallbacks |
| `flush` | Refuse while anything the session still runs is not in the ledger |
| `show` | One ask in full: every version, message and event |
| `add` | Record an ask the owner gave outside Slack and the transcripts: only a digest and your summary are kept |
| `propose` | Propose narrowing, deferring or rewording an ask; nothing changes until the owner accepts it |
| `restate` | Write the factory's reading of an owner ask: the person confirms it on a card before anything is built |
| `file` | Give an owner message its one disposition: a new ask, an existing ask, a card answer, or no ask |
| `evidence` | Record evidence for an ask, and optionally move it one step forward with it |
| `ack` | Acknowledge a delivered ask, or put a proposed version in force, on the owner's own direct message |
| `withdraw` | Withdraw an ask on the owner's own direct message |
| `flag` | Flag an ask on the owner's own direct message, so the stalled-work alarm watches it |
| `wait` | Accept a wait on the owner's own direct message: the stalled-work alarm stays quiet through that day |
| `link` | Name the interactive agent working an ask, so the loop starts no second worker until it goes stale |
| `need` | Ask the owner for an input the work cannot go on without: one card, answered in their own DMs |
| `tick` | Run message filing on every pass and dispatch ask workers while the ask loop is on |
| `verify` | Re-read every forge, file and snippet reference and flag the asks whose artefact changed; exits 1 on any |
| `raise` | Raise a deferral: read on its due day, closed when its check passes, else given a worker |
| `list` | One line per ask |
| `import` | Import JSON or markdown (--markdown PATH --day YYYY-MM-DD) and DM tickets: digests and summaries only |

## `backfill_instance_labels`

List the bot's open merge requests and issues with no box label; --apply labels them.

## `boot_converge`

Run the named init stages (prepare, secrets, agent-home, model-lane, settle, slack, verify) in one process.

## `bootstrap_admin`

Register the first admin of a fresh instance; refused once a different admin exists.

## `box`

Read the deployed factory box without changing it: probe | forge-reach | names.

| Subcommand | Description |
| --- | --- |
| `probe` | Run inside the box's worker: the connector, model-credential, skill, setup, loop and CLI rows |
| `names` | List the loop, setting, task and overlay names box rows store, and whether the running code knows each |
| `forge-reach` | Report how connects to the forge and Slack ended, per hour, vantage, destination and address family |

## `checking`

``t3 <overlay> checking`` group root.

| Subcommand | Description |
| --- | --- |
| `shoot` | Post or nudge waiting owner questions through the existing Slack drains |
| `show` | Reconcile owner questions and print a terse, grouped, clickable report of changes since the last check |
| `brief` | Print the one-screen status while keeping full groups in the returned payload |

## `config_setting`

| Subcommand | Description |
| --- | --- |
| `set` | Upsert the global DB override row for *key* to *value* |
| `seed` | Provenance-aware DEPLOY seed of *key* → *value* |
| `clear` | Delete the DB override row for *key*, and every overlay row still layered over it |
| `flags` | The read-only dead-toggle audit report over the ``FEATURE_FLAGS`` registry |
| `inert` | Which gated features shipped and then never ran |
| `get` | Print the resolved value for *key* and name its source (DB vs env/default) |
| `export` | Dump the ``ConfigSetting`` store to TOML — the inverse of ``import`` |
| `list` | List every DB config override row under its group, naming each row's scope |
| `import` | Load a ``config_setting export`` TOML dump into the store — the inverse of ``export`` |

## `coordinator`

Read the resident coordinator without changing it: status.

| Subcommand | Description |
| --- | --- |
| `status` | Generation, seat, last beat and last turn; exits 1 while the resident holds its seat but is stale |

## `cost`

Print cycle-to-date SDK-equivalent spend.

## `cost_profile`

Profile real dispatches: read share, resume-context cost and addressable upper bounds.

## `credentials`

Inspect the instance-scope AI credentials.

| Subcommand | Description |
| --- | --- |
| `check` | List each instance AI credential with its state; exit 1 when none is usable |

## `critic_waiver`

Waive one LLM merge-critic item (test_value or cleanliness) on a ticket; no other check can be waived.

## `db`

| Subcommand | Description |
| --- | --- |
| `migrate` | Apply pending migrations to the runtime self-DB, non-destructively |
| `refresh` | Re-import the worktree database from DSLR snapshot or dump |
| `approve` | Record a single-use ``DbApproval`` that satisfies the fresh-dump gate without a TTY |
| `query` | Run a read-only SQL query against the control DB; emit rows as JSON |
| `shell` | Drop into a Django shell against the resolved (gate) control DB |
| `seed-loops` | Seed the shipped loops, prompts, modes and schedules into the control DB |
| `restore-ci` | Rebuild the reference from the committed CI dump, refused while it has a DSLR snapshot, and copy it |
| `migrate-app` | Apply pending migrations to the worktree's APP database, without re-importing it |
| `reset-passwords` | Reset all user passwords to a known dev value |

## `db_backup`

Back up teatree's control DB and prune past the keep-last-N-days retention.

## `db_reclaim`

The database rung of the disk reclaim ladder: list | apply.

| Subcommand | Description |
| --- | --- |
| `apply` | Drop the databases the list shows as dropped |
| `list` | List every database with whether the rung would drop it and why; drops nothing |

## `db_restore`

Replace the control DB with a backup and keep a dump of what it replaced. Stop every process that uses it first.

## `decision_model`

Compare the language model and the self-hosted decision model on closed questions.

| Subcommand | Description |
| --- | --- |
| `compare` | Print each case's answers, probabilities and latencies, then agreement, accuracy and latency |
| `evaluate` | Per kind: agreement with each case's gold answers, sure wrong answers, and the kind's own threshold tried |
| `replay` | Per kind: agreement with the reference, sure wrong answers, and a threshold tried on held-out cases |

## `deployment_mode`

The deployment mode recorded in the control database: record it at first init, or change it.

| Subcommand | Description |
| --- | --- |
| `record` | Record the setting's mode when nothing is recorded yet; refuse a setting the record disagrees with |
| `change` | Record MODE in place of the recorded one; then set the setting to it and restart the roles |

## `directive`

Capture, drive, and inspect plain-language directives about teatree's own behavior.

| Subcommand | Description |
| --- | --- |
| `capture` | Record a plain-language directive verbatim and ask the owner whether it is for always or just this once |
| `status` | Print one directive's state, sketch, and the owner's always-or-once answer (read-only) |
| `tick` | Advance the directive loop one step IF the cadence elapsed (cron entry) |
| `history` | Print the recent directive ledger with decisions (read-only) |
| `list` | Print the recent directive ledger (read-only) |
| `resolve-revert` | Close a REVERT_PENDING directive to terminal REVERTED (config already rolled back) |

## `do`

Walk a ticket through the lifecycle, each phase's existing gate enforced.

## `dogfood`

Dogfood overlay smokes — exercise CLI paths so bugs surface in the loop, not in E2E.

| Subcommand | Description |
| --- | --- |
| `overlay-provision-smoke` | Run the overlay provision smoke against a fixture ticket |

## `dream`

Drive the idle-time memory-consolidation (dreaming) cron.

| Subcommand | Description |
| --- | --- |
| `run` | Run one consolidation pass NOW (manual escape hatch; ignores cadence) |
| `tick` | Run one consolidation pass IF the dream cadence has elapsed (cron entry) |
| `compliance` | Print the latest instruction-compliance snapshot — read-only |
| `funnel` | Report the daily dream funnel and whether a recurring question class has stopped |
| `gap-coverage` | Prove every dream gap has exactly one owner; exit 1 on an orphan, duplicate, bad link or open gap |
| `gap-disposition` | Record a folded dream gap's ADDRESS (with its citation) or reasoned REJECT on its host |

## `e2e`

Run E2E specs and post their evidence — the overlay-agnostic e2e verbs.

| Subcommand | Description |
| --- | --- |
| `run` | Run E2E tests — the one command that works for every overlay |
| `external` | Run Playwright tests from an external specs repo (the overlay's own, or --repo) |
| `project` | Run E2E tests from the project's own test directory |
| `lanes` | Emit the ``{lane: [spec, ...]}`` split derived from the overlay's registered specs |
| `trigger-ci` | Trigger E2E tests on a remote CI pipeline |
| `in-tree` | Run a Playwright config that lives in THIS checkout's e2e dir — no stack, no credentials |
| `write-test-plan` | Write (or update) the ticket's plan at ``test-plans/<repo>-<ticket>.md`` in the e2e repo |
| `verify-plan-captures` | Verify every capture committed under ``test-plans/evidence/`` passes the preflight |
| `write-plan-from-seams` | Assemble the ``scenario-plan`` file from the overlay seams instead of a manifest |
| `tracked-manifest` | Print a manifest's authored half (run provenance stripped) for a private test repo to commit |

## `env`

| Subcommand | Description |
| --- | --- |
| `show` | Print the current env as the DB would render it |
| `unset` | Delete an override row and refresh the cache |
| `overrides` | List user-declared overrides for this worktree |
| `set-var` | Persist an override on the worktree and refresh the cache |
| `check` | Exit non-zero if the on-disk cache diverges from the DB render |

## `escapes`

Each day's gate escapes, the ones without a filed disposition, per gate and per session.

## `events`

``t3 <overlay> events`` group root.

| Subcommand | Description |
| --- | --- |
| `hooks` | Make each project deliver merge request, note, pipeline, push and issue events to the URL |
| `replay` | Hand a stored delivery back to its handlers with a fresh retry budget; finished reactions stay done |
| `github-hooks` | Make each GitHub repository deliver the events the receiver takes to it, signed with the hooks' secret |
| `dead-letters` | List the deliveries whose handling kept failing, newest first |
| `catch-up` | Replay what changed in each project into the event route; a change already received is a duplicate |

## `factory_secrets`

The factory's mounted Secret Manager secrets: ls, count, has, audit, plug, the owner copy and token verbs.

| Subcommand | Description |
| --- | --- |
| `plug` | Write the value piped on stdin as KIND [LABEL] of the active operator --handle names; never a terminal |
| `ls` | Every Secret Manager secret this venue mounts, by id; never a value |
| `count` | How many accounts of POOL the venue mounts |
| `has` | Exit 0 when NAME holds a value wherever this venue keeps it, 1 when it does not |
| `audit` | Every secret label, where this venue holds it and what is wrong with it; exits 1 on a finding |
| `set` | Refused: name the Secret Manager secret NAME is read from, where its value is changed |
| `slack-bot-held` | Exit 0 when the bot token of the Slack prefix boot and the listener use is held, 1 when it is not |
| `forge-auth` | Log git and glab in to GitLab with the stored factory PAT, or log them out when none is stored |
| `git-credential` | Git's credential-helper protocol for the project at PATH, including an authorized hook identity |
| `explain` |  |
| `learn-projects` | Learn the numeric id of each factory project; failures warn |

## `followup`

Daily follow-up: MR discovery and ticket/PR sync; reviewer reminders are the review nag's.

| Subcommand | Description |
| --- | --- |
| `refresh` |  |
| `sync` |  |
| `remind` |  |
| `discover-mrs` | List the user's open, non-draft PRs/MRs awaiting a review request |

## `forge_read`

Read a project's forge API through the worker and record why. GET only; JSON up to 1 MiB, or with --raw a job log, an artifact or a project snippet as bytes up to 256 MiB.

## `forge_writer`

Ask whether the forge writer's boundary holds: probe, and read the owner pool the writer holds.

| Subcommand | Description |
| --- | --- |
| `probe` | Run inside the box's worker: the writer, the metadata server, Secret Manager and the bot |
| `measure` | The acceptance measurement of the writer rules, read only: exit 0 only when all six rows are ok |
| `owner-verbs` | Run inside the worker: PASS or GAP for each approve and merge row in the writer's own log, read only |
| `owner-pool-status` | Run inside the writer: load the owner pool as the writer does and print its source, class and account |

## `github_app`

``github_app`` group root.

| Subcommand | Description |
| --- | --- |
| `manifest` | Print the App's manifest; with --form, a page that creates the App from it once opened and submitted |
| `register` | Exchange the code for the App's id, key and webhook secret; the secrets go to files, never to the screen |
| `status` | The installations the ledger holds, with their confirmed and pending repositories |
| `confirm-repos` | Confirm pending repositories GitHub reports in the installation: only then are their deliveries handled |

## `grant`

| Subcommand | Description |
| --- | --- |
| `record` | Record one grant from a person's own terminal; an agent, an empty quote or an empty source is refused |
| `repair` | List the listener grants that differ from what their card showed; ``--apply`` is refused like ``record`` |
| `list` | List the recorded grants, newest first, with the found mark and the scope |

## `hand_over_backlog`

List the open issues only this box marks and is not working; --apply hands them to --to.

## `handover`

Hand all current work from this session to another session.

| Subcommand | Description |
| --- | --- |
| `create` | Hand this session's full durable state to another session |
| `whoami` | Print this Claude session's own id (the hand-off ``--to`` target) |
| `claim-on-start` | Atomically claim an unclaimed hand-off for *session* and print its payload |

## `health`

``t3 <overlay> health`` group root.

| Subcommand | Description |
| --- | --- |
| `show` | Reconcile and print the global-health verdict + open KnownIssue rows |
| `add` | Record a manual operational-health issue the deterministic signals miss |
| `dismiss` | Acknowledge and close an open issue by id |

## `honesty`

``t3 <overlay> honesty`` group root.

| Subcommand | Description |
| --- | --- |
| `escalate` | Record a honesty escalation so the next verification spawn routes to the most-honest model |

## `info`

``t3 info`` group root.

| Subcommand | Description |
| --- | --- |
| `artifacts` | Locate every artifact for a ticket: stack, ports, plans, run artifacts, E2E evidence |

## `intake_skipped`

Skipped start proposals: list them, start one now or put one back; and preview what intake takes.

| Subcommand | Description |
| --- | --- |
| `skipped` | List the skipped start proposals, newest first: url, title, requester, skip time and age |
| `preview` | Print, as JSON, each issue assigned to the factory and what a tick would decide; it writes nothing |
| `start` | Start an issue now when an admin runs this at a terminal; a headless run starts nothing |
| `requeue` | Put a skipped issue back in the queue: the start question is asked again when intake next admits it |

## `landing_round`

``t3 <overlay> landing_round`` group root.

| Subcommand | Description |
| --- | --- |
| `start` | Land the oldest ready requests of the factory's own repository together, through one carrier request |
| `settle` | Settle every round still carrying members: its combined checks, a member at fault, the merged target |

## `learnings`

``t3 <overlay> learnings`` group root.

| Subcommand | Description |
| --- | --- |
| `show` | Print the repo's durable learnings store |
| `add` | Append a timestamped entry to the repo's durable learnings store |
| `edit` | Open the repo's full learnings store in ``$EDITOR`` and replace it |

## `lifecycle`

Group root — forces sub-commands to be addressed by name.

| Subcommand | Description |
| --- | --- |
| `visit-phase` | Mark a phase as visited and advance the ticket FSM if applicable |
| `clear-ledger` | Clear a reused ticket's stale phase ledger (sanctioned session-retire) |
| `record-review-context` | Record durable evidence the referenced context was retrieved + analyzed |
| `record-e2e-run` | Record SHA-bound, PUBLISHED E2E evidence for the mandatory-E2E gate |
| `record-anti-vacuity` | Record the SHA-bound anti-vacuity attestation backing review-request/merge |

## `live`

Live sessions: list and inspect are passive; steer, follow-up, pause and resume are active.

| Subcommand | Description |
| --- | --- |
| `inspect` | Show one live session's state, tool and progress without contacting the agent |
| `steer` | Send input into a running agent's current turn and print its receipt (active) |
| `pause` | Interrupt a running task and park it for an operator resume; the park names who paused it |
| `resume` | Release a task an operator paused so the loop claims it again (active) |
| `list` | List every live session on this host's workers (passive) |
| `follow-up` | Start one new turn in a still-open idle session and print its receipt (active) |

## `logs`

Search the factory's saved logs, admission holds and cloud log history (read-only)

| Subcommand | Description |
| --- | --- |
| `search` | Hits name their source and UTC time; secrets and personal data are removed; exit 3 if a source is down |

## `loop_cadence`

Set a loop's period, validated like the dashboard's cadence form (60s grid, self-gated maximum).

| Subcommand | Description |
| --- | --- |
| `set` |  |

## `loop_directive_set`

Switch standing-directive slots off (disable) or back on (enable).

| Subcommand | Description |
| --- | --- |
| `disable` | Switch each named slot off by writing an empty override body |
| `enable` | Switch each named slot back on, restoring the owner's own text where there is one |

## `loop_directives`

Print the standing directives with their resolved cadence, scope and text.

## `loop_dispatch`

``loop_dispatch`` group root.

| Subcommand | Description |
| --- | --- |
| `claim-next` | Atomically claim the oldest pending dispatchable Task, then emit it |

## `loop_drain_queue`

Run one reactive DB-queue drain cycle (expire stale READY jobs, then drain a bounded batch).

## `loop_list`

Print LIVE loop status computed from the DB (read-only).

## `loop_owner`

Claim, inspect, or release the session-scoped t3-master slot.

| Subcommand | Description |
| --- | --- |
| `claim` | Claim the t3-master slot for this session |
| `owner` | Show which session owns the t3-master slot |
| `whoami` | Print this Claude session's own id |
| `release` | Release this session's t3-master claim (CAS — non-owner is a no-op unless --force) |

## `loop_preset`

List/show/use/auto/create/edit/delete loop presets.

| Subcommand | Description |
| --- | --- |
| `show` | Show a named preset, or (no arg) the active preset + WHY + per-loop verdict table |
| `use` | Activate *name* as the manual override — it holds until someone clears it |
| `auto` | Clear the manual override so the active schedule / default mode decides again |
| `create` | Create a new preset from its ``--set`` entries |
| `edit` | Edit a preset's entries, colleague-action allow-list and description in place |
| `delete` | Delete a preset — refused while anything still names it; a shipped one needs ``--confirm`` |
| `list` | List every preset with its scope, entry count, and the ACTIVE marker |
| `apply-shipped` | Set presets to what defaults.toml ships for them; a second run changes nothing |

## `loop_schedule`

Read and edit loop schedules and their slots.

| Subcommand | Description |
| --- | --- |
| `show` | Show a schedule's ordered slots (weekdays at a start time, then the preset) |
| `delete` | Delete a calendar and its slots — the ACTIVE one is refused; a shipped one needs ``--confirm`` |
| `list` | List every schedule with its timezone, slot count, and the ACTIVE marker |
| `set-active` | Activate *name* — the single ``active_loop_schedule`` write that switches calendars |
| `set-timezone` | Set *name*'s slot timezone — the lever that makes its wall-clock slots fire locally |
| `set-slot` | Create a schedule slot, or update the slot named by ``--slot-id`` |
| `delete-slot` | Delete one slot owned by a schedule |
| `clear-active` | Clear the active schedule so no L2 layer applies (presets only via override) |

## `loop_self_improve`

Run one schedule cycle of the self-improving monitor.

## `loop_slack_answer`

Run one reactive Slack-answer cycle (the third /loop slot).

## `loop_state`

Pause, resume, disable, or inspect a mini-loop's durable state.

| Subcommand | Description |
| --- | --- |
| `pause` | Move *name* into the reversible PAUSED hold |
| `resume` | Return *name* to ENABLED, clearing a pause OR a disable — both planes |
| `disable` | Move *name* into the durable DISABLED kill-switch — both planes |
| `override` | Set the MANUAL override for *name* — on/off beats the preset, clear hands it back |
| `status` | Read *name*'s durable state (ENABLED when no row exists) WITHOUT mutating it |

## `loops_list`

List DB-configured autonomous loops (read-only).

## `loops_tick`

Run ONE enabled, due DB Loop by name (--loop) — the per-loop primitive each worker `loop_timer` fires.

## `makemigrations`

Creates new migration(s) for apps.

## `measure_identity_read`

Measure the identity read side on this box: fingerprints and counts only, no login or setting written.

## `memory`

``t3 <overlay> memory`` group root.

| Subcommand | Description |
| --- | --- |
| `recall` | Print the cold-tier memory rules most relevant to *query* (top *limit*) |

## `mr_reminder`

| Subcommand | Description |
| --- | --- |
| `preview` | Assemble the per-channel reminder read-only (no Slack post) |
| `send` | Post the per-channel reminder to Slack (one message per routed channel) |

## `mutant_table`

Which tests a change adds that kill a source mutant no other test kills.

| Subcommand | Description |
| --- | --- |
| `measure` | Measure the head's added tests and keep the table |
| `show` | Print each mutant with its killing tests, then a verdict per added test |
| `justify` | Keep a listed test; editing the test voids this |
| `check` | Report mutation findings on stderr without blocking a push, as `t3 push` does before it pushes |

## `notify`

``t3 <overlay> notify`` group root.

| Subcommand | Description |
| --- | --- |
| `send` | Raise a STATUS SIGNAL for the owner (exit 0 on delivery, 1 otherwise) |
| `dm` | DM the owner something that was ASKED FOR (exit 0 on delivery, 1 otherwise) |
| `reply` | Post a deduped answer in the owner's existing Slack thread |
| `census` | Count bot messages in the owner DM by UTC day and ledger class |
| `digest` | Read the status signals the classifier kept off the DM channel |
| `post` | Post to a destination, token chosen by it: self-DM→bot, colleague/channel→xoxp (exit 0 on ``ok``) |
| `react` | React on a destination, token chosen by it: self-DM→bot, colleague/channel→xoxp (exit 0 on ``ok``) |

## `notion`

Group root — forces sub-commands to be addressed by name.

| Subcommand | Description |
| --- | --- |
| `snapshot` | Capture the page now and add it to the history |
| `diff` | Diff the page between the capture at ``--since`` and the newest one |
| `import-captures` | Seed the history from page fetches an interactive session already left on disk |

## `operator_role`

Change a registry person's role from an admin's own terminal; the row records who, when and from where.

## `operators`

Link a registry row to the person who signs in: invite <handle>.

| Subcommand | Description |
| --- | --- |
| `invite` | Create or update the user and its forge and Slack identities from the registry row; safe to repeat |
| `sign-in-link` | Print the path of a one-use sign-in link, good for two minutes: append it to the dashboard's address |
| `smoke` | Check one person's whole path, one line per check, and stop with a failing exit at the first that fails |

## `outlook`

Group root — the admin whose own mailbox the sub-command reads: the one named, else the pool's holder.

| Subcommand | Description |
| --- | --- |
| `messages` | List sent and received mail, newest first; drafts are never listed |
| `show` | Print one mail with its body as text |
| `events` | List calendar occurrences in a window, oldest first, times in UTC |

## `overlay`

| Subcommand | Description |
| --- | --- |
| `config` | Show overlay configuration |
| `info` | Show overlay class path |
| `contract-check` | Fail if compose templates reference keys with no declared producer |

## `pending_chat`

``t3 <overlay> pending_chat`` group root.

| Subcommand | Description |
| --- | --- |
| `list` | List inbound Slack-DM rows; the last hour by default |
| `mark-answered` | Stamp ``answered_at = now`` on rows matching ``slack_ts`` |

## `post`

``t3 <overlay> post`` group root.

| Subcommand | Description |
| --- | --- |
| `delete` | Delete one Slack message the factory bot posted (exit 0 when deleted or already gone) |
| `edit` | Replace the text of one Slack message the factory bot posted (exit 0 when edited) |
| `unreact` | Take back one reaction the factory placed (exit 0 when removed) |
| `review-sweep` | List the factory's review reactions that are false and the approvals owed; reads only, changes nothing |

## `pr`

Pull-request delivery: ship-gated creation, the pending-PR sweep, and test-plan posting.

| Subcommand | Description |
| --- | --- |
| `create` | Validate ship gates and trigger the ship transition |
| `merge` | Not available: refuses with a redirect to the §17.4 keystone |
| `sweep` | List all open PRs/MRs authored by the current user across the forge |
| `discharge-pending` | Drop a deferred-PR obligation the drain can never discharge |
| `request-void` | Ask the owner on Slack to approve a merge correction |
| `void-merge` | Void a merge the forge records but whose content never reached the default branch |
| `ensure-pr` | Create a PR for an orphan branch (idempotent, no-op when a PR already exists) |
| `publish-review` | Publish the current architectural review, or print its assigned branch with --branch-name |
| `ensure-remote-pr` | Open the PR for a branch that exists on the forge only (idempotent: an open PR is returned) |
| `check-gates` | Check whether session gates allow a phase transition (cross-session) |
| `fetch-issue` | Fetch issue details with embedded image URLs and external links |
| `detect-tenant` | Detect the current tenant variant from the overlay |
| `post-test-plan` | Post a test plan as a PR comment, and as a note on the ticket's issue when that issue is ours |

## `pr_chain`

Group root — forces sub-commands to be addressed by name.

| Subcommand | Description |
| --- | --- |
| `ensure-worktree` | Attach an orphan on-disk worktree to a terminal Ticket row |

## `prompts_list`

List reusable prompts: name, params, version, description (read-only).

## `prompts_render`

Render a reusable prompt by name with its declared params (read-only).

## `provision_declared_notion_routing`

Persist declared Notion pass-key routes without replacing database overrides.

## `publish`

``t3 <overlay> publish`` group root.

| Subcommand | Description |
| --- | --- |
| `comment` | Post BODY_FILE as a comment on a PR or issue, scanned before and after the write |
| `pr-body` | Replace a PR body with BODY_FILE under the PR's title, checked by its overlay, read back and rescanned |
| `pr-title` | Replace a PR title with TITLE, the body's first line with it, checked by its overlay and read back |
| `issue-body` | Replace an issue body with the scanned, read-back text of BODY_FILE |

## `questions`

``t3 teatree questions`` group root.

| Subcommand | Description |
| --- | --- |
| `coordinate` | Reuse an exact owner answer for the same architecture question from an operator session |
| `measure` | Count the owner cards that have a Slack mirror, grouped by creation day and kind |
| `record` | Record a question by hand — the agent-facing capture surface |
| `reachability` | Report which automated resolvers can decide each pending question |
| `answer` | Resolve pending internal questions; an owner question is answered in its Slack thread |
| `dismiss` | Dismiss pending questions without answering them; live owner limits require a direct owner command |
| `resurface` | Re-post the pending backlog to the user's Slack DM (away→present drain) |
| `apply-recorded` | Apply the owner's recorded rule to one owner card, from a person's own CLI session |
| `list` | List open questions, oldest first |
| `answer-as-owner` | Answer pending owner cards the owner is answering in their own session, never from a dispatched agent |

## `queue`

| Subcommand | Description |
| --- | --- |
| `status` | Print the queue breakdown by status, and READY jobs by task name |
| `expire-stale` | Retire stale READY jobs to FAILED so a drainer never runs them |

## `recipe`

``t3 <overlay> recipe`` group root.

| Subcommand | Description |
| --- | --- |
| `score` | Compute the recipe-weighted factory score over the trailing window |

## `recover`

Report (and optionally recover) work stranded by an outage.

## `repair_self_improve_wedges`

Preview or repair legacy self-improve planning wedges.

## `retention`

``t3 <overlay> retention`` group root.

| Subcommand | Description |
| --- | --- |
| `prune` | Prune old rows from the high-churn tables (dry-run unless --apply) |
| `artifacts` | Reclaim dormant rebuildable build artifacts from the checkout pool (dry-run unless --apply) |
| `scratch` | Reclaim stale agent scratch under the temp root or the workspace root (dry-run unless --apply) |

## `retire_foreign_review_requests`

Retire only explicitly listed rows whose forge author is proved non-owner.

## `retro`

``t3 <overlay> retro`` group root.

| Subcommand | Description |
| --- | --- |
| `finding` | Record one retro finding in the ledger and queue it for the backlog sweep |
| `gate-failures` | Extract a session's gate failures, classify them, and record them |

## `review`

``t3 <overlay> review`` group root.

| Subcommand | Description |
| --- | --- |
| `record` | Persist a cold-review verdict for a PR at an exact reviewed SHA |
| `status` | Report whether *mr_url* is safe to approve at its CURRENT head (read-only) |
| `findings` | Print the recorded findings for *mr_url* — the surface a HOLD is acted on through |
| `apply-reviewer-policy` | Put the overlay's configured reviewers on this repo's open bot-authored MRs |
| `hand-merge` | Record the verdict a reviewer returned as prose, refusing before any write |
| `record-evidence` | Record a review-evidence artifact for a ticket |
| `publish-findings` | Post a recorded verdict's findings to its PR, so the author sees them where the work is |
| `lock-acquire` | Acquire the per-MR review-dispatch lock BEFORE a manual Agent() reviewer dispatch |
| `lock-status` | Report the current :class:`MRReviewLock` state for *mr_url* (read-only) |

## `review_request_check`

Decide POST or SUPPRESS for a review-request message.

## `review_request_groups`

Print each work group's readiness, its blockers, and how to broadcast it.

## `review_request_post`

Post a review request after the factory's own review of the head + dedup + approval.

## `run`

| Subcommand | Description |
| --- | --- |
| `verify` | Check that dev services respond via HTTP, then advance FSM |
| `services` |  |
| `backend` | Start the backend via docker-compose. Host port is auto-mapped |
| `tests` | Run the project test suite |
| `e2e` | Run one targeted E2E spec through the overlay's configured runner |
| `lint` | Run the overlay's lint pipeline on this worktree |
| `build-frontend` | Build the frontend app for production/testing |

## `safe_kill`

Signal *pid* only if it maps to a dead target AND is confirmed non-live.

## `scorecard`

Scorecards: computed once when a merge request or ticket has merged, then only read.

| Subcommand | Description |
| --- | --- |
| `show` | Print one stored card; a card that was never computed is an error |
| `annotate` | Record a dated wait outside the factory (the owner paused the ticket) before the ticket merges |

## `secrets`

| Subcommand | Description |
| --- | --- |
| `ls` | List the entry names directly under PREFIX without reading a value |
| `rm` | Remove NAME from the secret store |
| `verify` | Print ok\|absent\|unreadable per referenced entry, never a value; exit 1 if any is unreadable |
| `get` | Print the first line of NAME from the active store; exit 1 absent, 2 unreadable, 3 on a terminal |
| `set` | Write a value read from stdin (or a hidden prompt) under NAME; a store that holds no such name refuses |
| `exec` | Run COMMAND with each --env VAR=<entry> value in the child's environment only |

## `seed_loops`

Idempotently seed the default loops + prompts + presets + schedules.

## `session`

Session-lifecycle operations.

| Subcommand | Description |
| --- | --- |
| `prepare-stop` | Refresh the durable recovery artifacts (idempotent, safe to re-run) |
| `todo-add` | Append an item to this session's durable working list |
| `todo-list` | List this session's working items, in working order |
| `todo-set` | Move one working item to *status* |

## `shipped_seed`

Audit the shipped loop/preset/schedule seed set, and delete from it with a typed confirm.

| Subcommand | Description |
| --- | --- |
| `audit` | Report every shipped definition missing, disabled, not ticking, or diverged from shipped |
| `delete-loop` | Delete a loop row — a shipped one needs ``--confirm stop-<name>`` |
| `delete-schedule` | Delete a calendar and its slots — a shipped one needs ``--confirm stop-<name>`` |
| `delete-preset` | Delete a preset — a shipped one needs ``--confirm stop-<name>`` |

## `signals`

Print the factory signals over the trailing window vs its baseline.

## `slack`

``t3 <overlay> slack`` group root.

| Subcommand | Description |
| --- | --- |
| `read` | Print a channel, DM or thread read with the user token (read-only; exit 1 when refused) |

## `smoke`

The factory smoke test: one real ticket that exercises every connector and phase.

| Subcommand | Description |
| --- | --- |
| `start` | File the smoke issue and start it at once: no start card and no intake slot |
| `short` | Run the short tier: scripted steps with no human and no merge, one fix ticket per step that failed |
| `status` | Name the open smoke run; writes nothing |

## `snapshot_settings_defaults`

Report which live global settings differ from the shipped defaults (writes nothing).

## `standing_goal`

Register, clear, or list standing verified-green goals.

| Subcommand | Description |
| --- | --- |
| `clear` | Delete one named standing goal, or every goal when no name is given |
| `set` | Register (or re-arm) a standing verified-green goal |
| `list` | List every registered standing goal and its active state |

## `standup`

| Subcommand | Description |
| --- | --- |
| `generate` | Generate the standup from existing transition + attempt data (read-only) |
| `stale` | List tickets with no activity past the threshold (read-only) |

## `started_tickets`

The started-ticket sweep: report, and the e2e run's publish of its own commits.

| Subcommand | Description |
| --- | --- |
| `report` | Classify every started ticket and name the action the next sweep takes; writes nothing |
| `publish` | Push the commits the ticket's checkouts hold on no remote, then read the merge request head back |
| `fetch-refs` | Fetch the named forge refs into the ticket's checkouts through the worker, as origin's tracking refs |

## `tasks`

| Subcommand | Description |
| --- | --- |
| `cancel` | Cancel a pending or (with --confirm) claimed task, driving it to FAILED |
| `split` | Split a ticket into parts: one coding task each, claimable at once, each in its own checkout |
| `integrate` | Merge a split ticket's finished parts into its one branch and move the ticket on |
| `create` | Enqueue the next-phase task for a ticket |
| `complete` | Mark a claimed or failed task COMPLETED for work finished out-of-band |
| `claim` |  |
| `retire-irrelevant` | Retire every open task the relevance rule rejects; a claimed row and unpushed coding work are kept |
| `record-attempt` | Record an in-session sub-agent's result back onto a Task (#loop INTERACTIVE path) |
| `list` | List the teatree tasks queue (not your harness TODO list) |
| `reconcile-checklist` | Emit the in-session harness-TODO reconciliation checklist (read-only) |
| `work-next` |  |

## `ticket`

Ticket lifecycle: transitions, CLEAR issuance, the merge keystone, and issue writes.

| Subcommand | Description |
| --- | --- |
| `comment` | Record a note on an issue, in the place its ``--purpose`` belongs |
| `close` | Close an issue the owner, an admin or the factory bot filed, its reason written into the description |
| `merge` | Execute the missing REVIEW_REQUESTED → MERGED keystone transition (BLUEPRINT §17.4) |
| `attachments` | Print (and with ``--fetch`` download) a ticket's referenced attachments |
| `fold` | Merge a member ticket's body into its host's, verbatim |
| `context` | Durable per-ticket knowledge store (repo-namespaced key) |
| `unsettle` | Reopen a settled ticket whose issue has an open remainder |
| `show` | Show a ticket's state plus the per-phase ``attempt N/max`` budget |
| `expedite` | Expedite a ticket by writing today as its issue's due date (``--off`` takes it off) |
| `plan` | Record a PlanArtifact and advance the ticket WORK_STARTED → PLAN_RECORDED |
| `transition` | Transition a ticket to a new state. Allowed transition names: scope, start, plan, code, code_direct, test, review, ship, request_review, mark_merged, retrospect, mark_delivered, rework, recode, address_self_review, retest_after_new_head, withdraw_ship, reopen, reopen_for_followup, mark_review_no_action, mark_reviewed_externally, reconcile_reviewed, reconcile_merged, reconcile_unmerged, ignore, unignore, put_on_hold, release_hold |
| `clear` | Issue a per-diff CLEAR — the orchestrator's only merge output (BLUEPRINT §17.4.2) |
| `wait` | Record a named, expiring wait without changing the ticket's phase |
| `settle-holds` | Check held no-diff reviews; --dry-run reads without writing |
| `record-hand-merge` | Enter a merge done by hand once the forge bears it out; run it again and nothing changes |
| `rework-hold` | Supersede the ticket's active tasks and queue one coding task carrying its held self-review's findings |
| `backfill-clears` | Recover the ticket link on consumed CLEARs issued without ``--ticket-id`` |
| `list-clears` | List every unconsumed merge authorisation, each with the standing that hides it |
| `reconcile-clears` | Consume every standing merge authorisation whose PR already merged or closed |
| `set-target-branch` | Point *repo*'s future PR at *branch* (its stack parent) instead of the repo default |
| `sync-completions` | Reconcile the ticket board against forge truth and advance what has landed |
| `sweep-begin` | Open a ticket-hygiene sweep run and print its id |
| `sweep-finish` | Close a sweep run, persisting its changed-ticket count — zero included |
| `sweep-trend` | Report the changed-ticket count series, the zero streak, and any unfinished runs |
| `reconcile-overlay` | Backfill ``overlay`` for rows whose attribution disagrees with inference |
| `pr-description` | Write the ticket's merge request description (and title) from the branch's whole change, and record it |
| `critic-findings` | Read stored critic findings and verdicts for the exact commit across tickets and transitions |
| `critic-record` | Record an independent merge critic for a dispatched or current owned PR head |
| `bulk-close` | Close (``ignore``) a batch of tickets, gated by the no-bulk-close guard |
| `return-gaps` | Return guarded legacy gap members to the dream umbrella |
| `fold-check` | Prove a host body still carries the folded member's substance |
| `attach-gaps` | Fold pending dream gaps into an existing host ticket, proved on the forge |
| `integration-review-override` | Record the audited escape hatch for the cross-repo integration-review gate |
| `fix-record-override` | Record the audited exception for the fix-ticket FixRecord DoD gate |
| `e2e-blocked` | Record that an e2e could not run, and for a cause outside the factory leave one note on the MR |
| `assess-e2e` | Record whether the ticket's change shows in the application, when its paths could not say |
| `partial-merge-report` | List settled tickets whose issue is still open |
| `dead-rows` | List every non-terminal ticket intake can never find, oldest lane first |
| `plan-bypass` | Record an audited PlanArtifact bypass and advance the ticket to PLAN_RECORDED |
| `skip-planning` | Mark a trivial ticket to skip planning and advance WORK_STARTED → PLAN_RECORDED |
| `plan-reconcile-inflight` | Retroactively advance WORK_STARTED tickets to PLAN_RECORDED after the gate was added |
| `plan-reaffirm` | Re-bind a plan to a new base — the plan-currency gate's never-lockout escape |
| `plan-amend` | Append one typed acceptance criterion to the ticket's recorded plan |
| `rubric-show` | Show a ticket's acceptance criteria, grades and graded commit SHA |
| `rubric-waive` | Waive one rubric criterion by its text hash; an owner identity and a reason are required |
| `merge-item-waive` | Request an owner button answer for one LLM merge item |
| `rubric-set` | Set a ticket's rubric from EXPLICIT JSON criteria, all PENDING |
| `rubric-grade` | Record a verifier's per-criterion PASS/FAIL on a ticket's rubric |
| `dod-override` | Ask the owner, on one card per head of the ticket, to waive its E2E run; only the owner's answer waives |
| `e2e-bypass` | Ask the owner on a card to waive the mandatory E2E at one head; only the owner's approval records it |
| `create-sub` | Create a child work item nested under a parent issue/work item |
| `list` | List tickets, optionally filtered by state and/or overlay |

## `ticket_backfill_titles`

Backfill Ticket.extra['issue_title'] from the forge for existing tickets.

## `ticket_short_describe`

Generate Ticket.short_description.

## `tokens`

Show per-account Anthropic 5h / weekly token utilization + status.

## `tool`

| Subcommand | Description |
| --- | --- |
| `run` | Run an overlay tool command by name |
| `list` | List available overlay tool commands |

## `waiting`

``t3 teatree waiting`` group root.

| Subcommand | Description |
| --- | --- |
| `list` | List owner decisions, or the full factory inventory with --all |
| `add` | Record a manual waiting item the live sources cannot see |
| `resolve` | Resolve a manual waiting item by id |

## `work`

Is this work lost, landed, or still relevant, and may it be removed? (read-only)

| Subcommand | Description |
| --- | --- |
| `status` | Judge branches or a checkout: verdict, safe_to_remove, proof and the evidence behind it |

## `worker`

Run the singleton loop-timer worker — K pinned executors, no OS scheduler.

## `worker_handover`

Control a prepared worker generation hand-over and refuse unsafe schema hand-back.

## `workspace`

| Subcommand | Description |
| --- | --- |
| `ticket` | Create or update a ticket, provision its worktrees, return its pk; a refusal exits nonzero |
| `provision` | Provision every worktree in the current ticket workspace, in parallel |
| `start` | Start docker for every worktree in the current ticket workspace |
| `ready` | Run readiness probes for every worktree in the ticket workspace |
| `teardown` | Tear down every worktree in the current ticket workspace |
| `finalize` | Squash worktree commits into one, then rebase on the default branch |
| `doctor` | Detect state drift across every store; optionally fix it |
| `landscape` | Survey what is already in flight or settled before planning |
| `relocate` | Move this overlay's teatree-managed worktrees under the per-overlay dir (regroup) |
| `emit` | Print the machine-readable JSON handoff for every NOT-auto-deleted item |
| `salvage` | Capture a branch's unique content to a PR, verify it landed, then delete the branch |
| `restore` | Apply a captured salvage bundle back into a checkout |
| `clean-merged` | Tear down every done worktree (analyze-then-wipe) on demand |
| `list-orphans` | List branch verdicts; orphans have unmerged work but no PR; ``[]`` means no branch |
| `branch-verdict` | Is this branch's work already on the default branch? The canonical answer |
| `stamp-owners` | Record which checkout owns each auto-isolated env dir THIS venue can see |
| `clean-all` | Reap every done+redundant worktree, then prune branches/stashes, orphan DBs/env-roots, DSLR |
| `release-dead-rows` | Release registered rows whose checkout is provably dead — ROWS ONLY (dry run unless --apply) |
| `repair-branch-upstreams` | Point every branch tracking someone else's ref back at its own, or untrack it |
| `prek-patches` | Which prek patches hold work that is nowhere else, and put one back |
| `repair-split` | Move a ticket's divergent worktrees into its canonical workspace dir |

## `worktree`

Per-worktree FSM operations.

| Subcommand | Description |
| --- | --- |
| `occupancy` | Show every checkout a live agent currently holds |
| `attest` | Removed with the checkout fence; exits 1 and records nothing |
| `adopt` | Register an existing on-disk checkout as a ``Worktree`` row |
| `provision` | Run DB import + env cache + direnv + prek + overlay setup steps for one worktree |
| `start` | Boot ``docker compose up`` for one worktree |
| `verify` | Run overlay health checks for one worktree |
| `ready` | Run runtime readiness probes for one worktree |
| `teardown` | Stop docker, drop DB, remove git worktree, delete row |
| `status` | Report FSM state, ports, the provision report, and the aggregate post-conditions |
| `diagnose` | Print a structured health checklist for one worktree |
| `diagram` | Print a state diagram as Mermaid. Models: worktree, ticket, task |
| `repair-container-paths` | Repoint rows whose checkout or clone is a directory holding other runs (home, a root); dry run by default |
| `claim-occupancy` | Claim a checkout for a hand-driven lane, or refuse naming who already holds it |
| `release-occupancy` | Hand a checkout back, naming whose claim was freed |
| `smoke-test` | Quick health check: overlay loads, CLI responds, imports OK |
