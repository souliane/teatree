---
name: checking
description: The check-in surface — a SHORT "what did I miss" report, the session task/TODO lists, the pending deferred questions, and the daily follow-up routine (new tickets, ticket statuses, merge requests waiting for review; reminders are the review nag's, never posted by hand). Use when the user says "what did I miss", "checking", "catch me up", "what changed since", "ask me the questions", "task list", "todos", "what's on my list", "my tasks", "followup", "check status", "advance tickets", or "PR reminders".
compatibility: Linux
requires:
  - workspace
  - rules
  - platforms
metadata:
  version: 0.0.1
---

# Checking — the check-in surface

One skill for everything the user asks for when they check in: what changed while
they were away, what is on this session's plate, which questions are waiting, and
the daily follow-up routine over tickets and PRs.

## Catch-up — "what did I miss?"

A SHORT catch-up for when the user checks in while away during an autonomous loop. `/t3:checking` reconciles owner questions against recorded answers, runs `checking brief` for the one-screen status, and advances per-overlay markers. After the report, it shoots waiting owner questions to Slack and gives one thread link per posted card.

The user does NOT want a long report. Answer first; one idea per line.

## When to load

Load `/t3:checking` when the user wants a quick "what happened while I was away?" — phrasings like "what did I miss", "catch me up", "what changed since" — or when they want to answer the backlog from here ("ask me the questions", "shoot me the questions").

The report gatherer stays read-only; the command's prior reconciliation can write question and task rows. The walk-through may record a session-known wait or dismiss a stale card with evidence; it never answers an owner card through the internal question-answer command. `checking shoot` posts or nudges through the existing Slack drains.

## The general status update comes first

Checking means the owner wants to know everything that happened since the last time they talked: what is done, what blocks it and what comes next, per topic. A catch-up therefore opens with the general status update, and the waiting questions come after it.

- Group it by topic in plain words, such as the coordinator, webhooks, preventing rework, the merge request pile and the box. It is the `Status by feature` block, one line per topic.
- Each topic says three things in one sentence each: what is done, what blocks it and who must act, what comes next.
- Never a ticket, merge request, task or issue number inside a sentence. A clickable link labelled in words is fine. `StatusByFeature.render` refuses a bare number with `BareReferenceError`.
- At most 25 lines, then the waiting questions.
- When the last pass in the dream funnel is older than the staleness window, the first line says `The dream did not run for N hours.` (`dream_silence_line`).

## Walking the owner waits (no mode flip)

After the report, triage the live waits in `Needs you` and the owner cards together:

1. Record every wait already known in this session that lacks a row — a held pull request, a gate refusal that says to ask the owner, or an approval request. A wait that a recorded owner grant covers (`mcp__teatree__grant_list`) needs no row: follow the grant without a question. Use `mcp__teatree__question_record` (by hand `t3 <overlay> questions record`) with the real decision kind, checked facts and a plain-language card. Check the list first so an existing row is reused. A failed record is an explicit unresolved wait, never an empty list.
2. List cards with `mcp__teatree__question_list` (fallback: `t3 <overlay> questions list --json`, filtered to `owner_question`). The MCP list contains only owner-audience cards, oldest first. Read the complete non-row list with `t3 <overlay> waiting list --json` because the report caps its rows at five; exclude its `question` entries whose `row_id` is already in the card list, then join by age, oldest first. Internal escalations are a separate factory count, never questions for the owner.
3. Before each card say how many remain to triage (`N left`). Re-read the facts. If the underlying wait ended, dismiss with evidence. If a recorded rule or earlier answer settles it without crossing an owner-kept decision, take the sanctioned action and dismiss with `--resolver agent:interactive --reason '<facts and action>'`; report each automatic resolution in one line so the owner can overrule it.
4. Run `t3 <overlay> checking shoot --json`. It posts unmirrored cards and nudges mirrored cards on their existing schedule, then returns a Slack permalink for each mirrored card; print the word-labelled links, not the card texts. While its mode is `slack`, ask nothing through `AskUserQuestion`. Mode `dashboard` means no chat is set up: the cards wait in the dashboard inbox, which is normal, so name the inbox and ask nothing. Only when a set-up chat is broken and shoot returns `fallback`, state its one-line reason and raise one card at a time through `AskUserQuestion`. Spending money, irreversible deletion of work on no remote, widening security or credential use, and colleague-visible posts stay with the owner: never decide, dismiss, or act on these in the owner's place. The owner-only row remains pending until the authenticated Slack reply, or until a recorded owner grant covers its subject (`questions answer` and MCP `question_answer` settle it with the grant as the source; only the Slack listener records owner grants, from the verified owner's messages). Without a covering grant both refuse it. Say `awaiting your Slack reply` until that reply lands.
5. End with zero **untriaged** waits: name each still-open card and the count awaiting Slack, or say `No pending owner waits.` only when both cards and non-row waits are empty. Do not call an awaiting-reply card resolved.

A Slack-given answer is read on demand with `questions list --all`; the walk-through does not flip the user's mode or start ticket work.

## The single command

```bash
t3 <overlay> checking brief                # one-screen report for ALL overlays; advance each marker
t3 <overlay> checking show                 # detailed report with the original groups
t3 <overlay> checking show --this-overlay  # scope to the current overlay only (backward-compat)
t3 <overlay> checking show --since 2026-05-30T08:00:00   # explicit window start (does NOT advance the marker)
t3 <overlay> checking show --no-advance     # read without moving the last-checked markers
t3 <overlay> checking show --json           # structured payload instead of the terse view
t3 <overlay> checking shoot --json          # post or nudge owner questions on Slack; return thread links
```

The default path aggregates **all configured overlays** into one report. Each overlay's marker advances independently after the gather, so an immediate second run has an empty change window while current feature status remains visible. `--this-overlay` restores the old single-overlay scope. `--since` and `--no-advance` leave markers untouched.

## Output contract

- **All-overlays (default):** The detailed view has a `Since <local HH:MM> · all overlays` header. Overlay-scoped detail carries an `[overlay]` tag.
- **Single-overlay (`--this-overlay`):** The detailed view has a `Since <local HH:MM> · <overlay>` header.
- The general status update opens the one-screen report, number-free and topic-first (see above). `Status by feature` is that block: one short block per active lane, at most eight, with merged/live, what is left, and who acts next. Owner waits, red PRs, and undeployed merges precede other lanes; newer tickets break ties. A `lane:<name>` issue label names the lane; the owner-named multi-user, agent communication, coordinator, webhooks, and evals lanes are inferred from issue titles when no label exists; other issues use their title. A completed, live block has no link; a named open problem has a word-labelled link. No two-digit run appears in a visible heading, sentence, or link label.
- With `checking brief`, the human view contains active status plus up to two linked held pull requests (the count of further held ones is appended to the last), or one line when no lane is active; `checking show --json` and the default detailed view retain all groups.
- Groups in fixed order in the detailed view — `Merged`, `In-flight`, `Needs you`, `Triage suggestions`, `Metered`, `Remaining`.
- Every linked PR / issue / ticket reference in the feature status uses a markdown link `[label](url)` with a label in words.
- Each group caps at 5 items; beyond that, append `…and X more`.
- Empty groups are omitted. If everything is empty, say so in one line: `Nothing since <local time>.`
- No preamble, no "Here is your report."

## Sources (all read-only)

- **Merged** — `MergeAudit` joined to `MergeClear`, merged inside the window, overlay-scoped. URL prefers the exact stored `pr_urls`, else a host-aware builder.
- **Feature delivery** — a merged ticket still awaiting deployment remains in the feature status and `Not yet deployed` after its merge leaves the checkpoint window. Fresh, verified PR inventory supplies GitLab CI and branch-update words; the recorded PR state and ticket cache remain the fallback when that inventory is absent or stale.
- **In-flight** — latest `TicketTransition` per ticket in the window, plus completed background `TaskAttempt` runs.
- **Needs you** — unresolved cards for the four owner limits or an architecture decision, oldest first and not window-bounded. Question items carry their row id and subject link; each carries its age in days and owner-only flag. Failed runs, review waits, merge waits, manual waits and internal escalations stay in the factory inventory. The owner waiting gather runs once for the whole default report, so a global question never appears twice.
- **Triage suggestions** — PENDING recommendations from the assessor, shown for review without adding owner decisions to Needs you.
- **Metered** — one row per ticket with metered attempts inside the window, overlay-scoped, with attempt count and total cost labelled as an estimate (`estimated $N.NN`, or `estimated cost unavailable`).
- **Remaining** — live PR and active pre-PR steps, a global queue by phase with oldest pending age and phase and admission seats, held tickets with reasons, and per-item and total ETA ranges. Rows run Total, Queue, open PRs, pre-PR tickets, then held tickets. A dormant count alone still renders Total and Queue. The range sums median and p80 of completed-task durations (`Task.admitted_at` to the last real `TaskAttempt.ended_at`), merge CLEAR-to-audit spans, and merge-to-delivered spans. Each duration names its source, sample count, and 24h or 7d window. Sparse steps use the slowest measured median and p80 sources as named defaults; fewer than five samples in every source yield `ETA unknown` with no numeric default. Running steps use only samples that outlast elapsed time, widening from 24h to 7d for the same measured step when recent samples have no survivors; sparse defaults are reselected after that filter and name their window. Total and Queue are fixed meta rows, so the cap and `total` count only work rows. A merge-safe pass is compared with the newest recorded review head, not the PR live head: a later push without a new verdict can make Remaining omit review steps. Remaining is a snapshot, independent of `--since` and checkpoints, and never enters the `--notify` recap hash or DM. `--json` carries the same item details and figures.

Resist adding a dashboard. The terse text IS the surface.

## The session lists — todos

### Canonical glossary — TODO vs task (Non-Negotiable)

Two words, two stores. They are routinely conflated; keep them strictly apart in every identifier, docstring, log line, config key, and prose surface:

- **TODO** = the **harness** ("Claude") task list — the `TaskCreate` / `TaskList` / `TaskUpdate` tools. Live, in-memory, harness-owned. Never persisted by teatree.
- **task** = a teatree **`Task` DB row** — a claimable lifecycle work unit with a phase, lease, and ticket (read via the `mcp__teatree__task_list` MCP tool, or the `t3 <overlay> tasks list` CLI). DB-backed, teatree-owned.

There is **no such thing** as a "teatree todo". A loop unit, setting, or signal that acts on `Task` rows is named `task_*` / `task.*`, never `todo_*` / `todo.*` — e.g. the `task_sweep` scanner (`TaskSweepScanner`, settings `task_sweep_*`, signals `task.completion_detected` / `task.orphaned`, handler `task_completion`) reconciles teatree `Task` rows, **not** the harness TODO list. Cross-ref: `BLUEPRINT.md` § "Loop scanners" (`TaskSweepScanner` row).

A SHORT, read-only view of everything on the current harness session's plate. `/t3:checking` never starts work, never transitions a ticket, never posts — it prints the session's lists grouped by status and stops.

There are **two distinct stores**, and they are built two different ways — never conflate them:

- **harness TODO** — the agent harness's own working list (the `TaskCreate` / `TaskUpdate` items). This is the agent's **live, in-memory** session list. Build it **dynamically from the `TaskList` harness tool** — see below.
- **teatree task** — a row in teatree's DB-backed `Task` model: a claimable lifecycle work unit with a phase, lease, and ticket. Read it with the `mcp__teatree__task_list` MCP tool (structured JSON — no text parsing), or the `t3 <overlay> tasks list` CLI.

There is no such thing as a "teatree todo" — use **teatree task** for the DB model and **harness TODO** for the harness list.

### When to load

Load `/t3:checking` when the user wants to see what is on their list — phrasings like "task list", "todos", "what's on my list", "where is the task list", "my tasks".

### Build the harness TODO list DYNAMICALLY from the live `TaskList` tool (Non-Negotiable)

The harness TODO list lives **only** in the harness's live, in-memory session state. The Task tools (`TaskCreate` / `TaskUpdate` / `TaskList`) bypass `PreToolUse` / `PostToolUse` hooks (a known harness regression), so teatree has **no hook keeping a copy in sync**. A `t3` CLI subprocess therefore cannot read your live harness list — at best it reads a stale on-disk snapshot (`~/.claude/tasks/<session>/*.json`) that lags the live session and is never reliably in sync. That stale-disk read is exactly why an older `t3 ... tasks list --session` view was always out of date.

So, to show the harness TODO list, **call the live `TaskList` harness tool yourself and render its result** — do X, never Y:

1. **Do** issue the harness `TaskList` tool call (the live, in-memory list). It returns the current session's tasks with `id`, `subject`, `status`, `owner`, `blockedBy`. Render them grouped by status (`pending`, `in_progress`, `completed`). To narrow, pass the `status` filter the tool accepts.

   ```text
   # the ONE tool call that reads the LIVE session list — render its result grouped by status:
   TaskList()                  # all items; or TaskList(status="in_progress") to narrow
   ```

2. **Never** shell out to a `t3` CLI to render the live harness list. The CLI runs in a subprocess that cannot see your in-memory `TaskList` — it can only read the lagging disk snapshot, so its output is the stale list the user is complaining about.

   ```text
   # FORBIDDEN as the source of the live session list — it reads a stale on-disk snapshot:
   t3 <overlay> tasks list --session   # FORBIDDEN here
   ```

If you genuinely cannot sync a file, the list must be built dynamically — and you can: `TaskList` gives you the live list directly. There is no excuse to render the stale store.

### Harness-TODO maintenance — reconcile the live list against the conversation EACH TURN (Non-Negotiable)

`/t3:checking` (above) *shows* the harness TODO list. This section is the other half: *keeping it clean and current*. The harness TODO list is a faithful, live view of everything still on your plate — or it is noise. It only stays faithful if **you, the in-session agent, maintain it**, because nothing else can.

**Why it has to be you, not a background job.** The Task tools (`TaskCreate` / `TaskUpdate` / `TaskList`) bypass `PreToolUse` / `PostToolUse` hooks (the same harness regression), so teatree has no hook that can write the live list and a background loop has no way to reach it. Only the in-session agent — you, holding those tools — can read and write it. There is no teatree-written mirror file to lean on. The maintenance is an in-session discipline, full stop.

**The discipline — run it EVERY turn that touched the list's truth** (the user added or dropped an ask, you finished a step, you started a new one, or you are about to wrap up):

1. **Reconcile against the conversation.** Call `TaskList`, then apply the attended session's Tracking requests rule to the conversation since the last reconciliation. Use `TaskCreate` for any selected items missing from the list.
2. **Consolidate / dedupe.** Collapse duplicate or overlapping items into one with `TaskUpdate`. Three half-stated items for one piece of work is worse than one faithful item — it hides the real state. Merge them.
3. **Mark completed items done.** Every finished item moves to `completed` (`TaskUpdate`); the one you are actively on moves to `in_progress`. Never leave a done item sitting `pending`, and never leave a stale `in_progress` lingering after you moved on. A list where status lies is noise.

**Do X, never Y:**

```text
## do X — reconcile with your OWN tools each turn (the only path that reaches the live list):
TaskList()                                  # read the live list
TaskCreate(subject="<missing selected item>")
TaskUpdate(id=<n>, status="completed")      # mark finished work done
## never Y — do NOT expect a background job / CLI / hook to maintain it; none can reach the live list.
```

**Deterministic helper — the reconcile-checklist emitter.** Because teatree cannot write the live list, the strongest deterministic aid it can give is to *emit the checklist for you to apply*. Run it when you want the reconcile steps spelled out alongside this session's open teatree tasks (the loop-tracked work that may correspond to TODOs you should mark done):

```bash
t3 <overlay> tasks reconcile-checklist       # prints the reconcile/dedupe/complete steps + this session's open teatree tasks
```

It is a read-only emitter — it makes no reconciliation writes (it never creates, completes, or transitions a task for you; the live list is unreachable from a subprocess). The one write it shares with every `tasks` read is the standard stale-claim reaper, which only fails a task whose lease is already expired. You then apply each step with your own `TaskList` / `TaskUpdate` / `TaskCreate` tools; it makes sure you do not forget a step and surfaces the teatree tasks worth cross-checking.

**Wall / harness-support note.** Full automation — a background process that keeps the live harness TODO list reconciled without the in-session agent — is **not feasible today**: the Task tools bypass `PreToolUse`/`PostToolUse`, so neither a hook nor a `t3` subprocess can read or write the live, in-memory list. Only the in-session agent holding the tools can. The harness support that would unblock real automation is a hook event that fires on `TaskCreate`/`TaskUpdate`/`TaskList` (or a documented writable store the harness keeps in sync), comparable to the `TaskCreated` event teatree already rides for the task-list quote gate — that one fires on creation only, and is not a read/write surface. Until that exists, this in-session discipline plus the `reconcile-checklist` emitter is the best feasible mechanism.

### The teatree-tasks half (a separate, DB-backed concern)

The teatree `Task` rows (the loop's claimable lifecycle work units) are a **separate** store — DB-backed, not your harness list. Prefer the `mcp__teatree__task_list` MCP tool for the overlay-wide queue — it returns structured JSON (filter by `status` / `phase` / `ticket` / `overlay`); read its fields directly, no CLI text parsing (`mcp__teatree__loop_stats` gives the per-status counts). Fall back to the CLI when the MCP server isn't connected:

```bash
t3 <overlay> tasks list                      # CLI fallback: the teatree-tasks queue across every ticket (MCP: mcp__teatree__task_list)
t3 <overlay> tasks list --session            # CLI-only: teatree tasks scoped to THIS harness session
```

`--session` scopes **only the teatree `Task` rows** to the current harness session (resolved via `current_session_id()` — `CLAUDE_SESSION_ID`, the loop-session override, then the loop registry) and is CLI-only — the MCP tool serves the overlay-wide queue, not the per-harness-session view. It renders a single `teatree tasks` section — it does **not** print a harness-TODO section, because the CLI cannot read your live harness list. Add `--status` / `--execution-target` to filter the teatree-tasks view.

When the user asks "show my task list", render both halves: the live harness TODOs (from `TaskList`) under a `harness TODOs` heading, then the teatree tasks (from `t3 ... tasks list --session`) under a `teatree tasks` heading.

### Resolving a single `TODO-<n>` id (not the same as listing)

Looking up *what one task id is* is a different operation from listing the live list. A bare numeric id or a `TODO-<n>` id is a **harness task id**, not a forge issue — resolve it against the harness task store (`~/.claude/tasks/<session-id>/*.json`, override the root with `CLAUDE_TASKS_DIR`) or via the `mcp__teatree__task_list` MCP tool (or the `t3 <overlay> tasks list` CLI), never by querying the issue tracker (`glab issue view <n>`). That store is **not** `~/.claude/todos.json` (no such file exists). For the *live current list*, still use `TaskList` — the store read is only for resolving an individual id reference.

### Output contract

- Two labeled sections, never merged: **`harness TODOs`** (from the live `TaskList` tool) first, then **`teatree tasks`** (from the CLI). Each section header carries its total count; an empty section is omitted entirely.
- Within each section, groups in fixed order — `pending`, `in_progress`, `completed` — each with its own count; an empty group is omitted.
- A teatree-task line is `task TODO-<id> (ticket #<n> (<short title>) <phase>): <reason>`; a harness-TODO line is `todo: <text>`. The task id carries the `TODO-` prefix and the ticket carries a namespace-qualified `#<n>` plus its short title inline so the reader knows *what* `#<n>` is — never a bare/title-less id — and the two id namespaces never collide when both are the same number (a harness/teatree **task id** is a different namespace from a **forge ticket id**). The inline title comes from the single `teatree.core.ref_render.render_ref` chokepoint every id-listing surface shares; a ticket with no known title degrades to the plain `#<n>` (no empty parens). See `/t3:rules` § "ID Namespace Disambiguation".
- `claimed` teatree tasks show under `in_progress`; `failed` show under `completed` (both states the user reads as "done with for now").
- No active harness session → one line saying so (an anonymous caller has no session-scoped list).
- Nothing in either store → one line: `No todos for this session.`
- No preamble, no "Here is your list."

Keep references clickable when surfacing them to the user — link a ticket/PR id, never paste a bare number.

## The daily follow-up routine

Fetch all "Not started" issues assigned to the current user, then implement each one sequentially in the main conversation using the full delivery cycle (code, test, push, PR) in [`../wip/SKILL.md`](../wip/SKILL.md) § Workflow. See § Rules for the sequential-only constraint and the batch-mode singleton sub-agent exception.

### Periodic Mode

When invoked with `--periodic` (e.g., from a cron job or scheduler), run in **non-interactive mode**:

- **Report status — never start work.** Periodic mode reads ticket status and lists merge requests waiting for review; it posts nothing to a review channel and does **not** create a worktree, check out a branch, provision an environment, or write code. The one command to read in-flight status — copy-paste, no narration:

  ```bash
  # Periodic status read — refresh the followup cache (PRs, pipelines, approvals, merges) in one pass.
  t3 <overlay> followup sync

  # Or the one-shot variant:
  t3 <overlay> daily
  ```

  Never follow a status read with `git worktree add`, `git checkout -b`, or `t3 <overlay> worktree provision`/`start` in periodic mode — those start work, which periodic mode must not do.

- **Skip ticket implementation** (§3–§8) — periodic mode only checks status, it never starts new work.
- **Automatic steps:** § 9 (ticket transitions), § 10 (status check), § 11 (list of merge requests waiting for review).
- **No user confirmation** — execute safe actions (status checks, cache updates) silently. For actions that modify external state (transitions, chat posts), respect existing safeguards:
  - **Ticket transitions:** execute automatically (idempotent, gate-checked).
- **Output a summary** to stdout (for cron email).

**Cron setup** (add to `crontab -e`):

```bash
## Run t3:checking every 2 hours during work hours (Mon-Fri, 9-18)
0 9-18/2 * * 1-5 <agent-cli-command> "/t3:checking --periodic" >> $T3_DATA_DIR/followup.log 2>&1
```

> **Note:** Replace `<agent-cli-command>` with the CLI invocation for your agent platform.

### Dependencies

- **t3:workspace** (required) — provides worktree creation, setup, and dev servers. **Load `/t3:workspace` now** if not already loaded.

### Platform Note

The workflow below is platform-neutral. Platform-specific recipes (CLI commands, API calls, GraphQL mutations) are in [`../platforms/references/`](../platforms/references/). The default implementation uses GitLab (`glab` CLI). **Project overlays can override** the tracker-specific parts via extension points (`ticket_update_external_tracker`, `ticket_get_mrs`, `ticket_check_deployed`). If your project uses Jira, Linear, or another tracker, implement these extension points in your project overlay.

### Workflow

#### 1. Detect Username

Prefer the `mcp__teatree__gitlab_current_user` MCP tool (the forge group registered for the active overlay) — it returns the authenticated handle directly, no text parsing. Fall back to the tracker CLI (`glab auth status`) when the MCP server isn't connected, extracting the username field.

#### 2. Fetch "Not Started" Issues

Query the issue tracker for all open issues assigned to the user with "Not started" status. See your [issue tracker platform reference](../platforms/references/) § "List Issues by Label" for the CLI recipe.

Parse the response to extract: issue ID, project ID, title, URL, and project path.

#### 3. Present Confirmation Table

| # | IID | Project | Title | URL |
|---|-----|---------|-------|-----|
| 1 | 12 | backend-repo | Sample widget export | ... |
| 2 | 13 | frontend-repo | Sample form tweak | ... |

**The project where the issue is filed does NOT determine where the implementation happens.** Tickets may require work in any combination of repos.

Ask the user to pick "All" or specific ticket numbers. Use the agent platform's native question UI if it has one; otherwise ask plainly in the conversation. **Never start without explicit user approval.**

#### 4. Pre-Fetch External Context

For each confirmed ticket:

**a.** Extract external links from the issue description (external tracker URLs, chat links, etc.)

**b.** Fetch each external page (Notion, Confluence, Linear, etc.) using the appropriate integration. Save the full content.

**c.** Download any embedded images from issues or external pages.

#### 5. Scope Analysis

For each confirmed ticket, analyze the external spec + issue description to determine:

- **Which repos need changes.** Common patterns:
  - API field → backend and frontend
  - UI-only change → frontend
- **Primary repo** for worktree creation (most significant changes).
- **Whether backend is in scope** → load the project's backend convention references.

#### 6. Execute Tickets Sequentially

For each confirmed ticket, in order:

**a. Update ticket status** across the issue tracker and external tracker:

Move the issue label/status from "Not started" to "Ongoing" / "In progress". See your [issue tracker platform reference](../platforms/references/) § "Transition Logic" for the CLI recipe.

**External tracker — update status** (if configured by the project skill):

If the project uses an external tracker (e.g., Notion), update the ticket status to "In progress" there too. The project skill's references should document the tracker's data source ID, status options, and API calls. If no external tracker is configured, skip this step.

If not found in the external tracker, log a warning but continue — not all tickets have an entry.

**b. Run the full per-ticket delivery cycle.** The delivery cycle (intake → implementation → testing → delivery) is documented once in [`../wip/SKILL.md`](../wip/SKILL.md) § Workflow and is not restated here — followup runs the same cycle. The two skills differ only in how the cycle is hosted: batch mode delegates each ticket to a singleton delivery sub-agent (its § Rules "Singleton delivery sub-agent" exception), whereas interactive followup runs the cycle in the main conversation per the constraint in § Rules below.

**c. Report result** before moving to the next ticket:

```text
✓ #{IID} — {TITLE}
  PRs: !123 (backend-repo), !456 (frontend-repo)
```

**d. Proceed to next ticket.** Lessons from one ticket carry into the next.

#### 7. Summary

After all tickets are processed, present:

| Ticket | Status | PR URLs | Errors |
|--------|--------|---------|--------|
| #12 | Done | !14, !15 | — |
| #13 | Failed | — | Test failure in test_address.py |

#### 8. Post-Delivery

- For successful tickets: suggest `/t3:review-request` for batch review notifications.
- For failed tickets: report the phase, error, and worktree path so the user can investigate or switch to `/t3:debug`.

#### 8b. Auto-Discover In-Flight Tickets (Cache Bootstrap)

Before running transition checks (§9) or status check mode (§10), ensure `$T3_DATA_DIR/tickets/` is populated. If the cache is empty or missing tickets, **auto-discover from open PRs:**

1. **Detect repos.** List repos the user works in — scan `$T3_WORKSPACE_DIR` for known repo directories (e.g., `backend-api`, `frontend-app`), or use a configured repo list from the project overlay.

2. **List open PRs.** For each repo, list all open, non-draft PRs authored by the current user (see [issue tracker platform reference](../platforms/references/) § "List PRs").

3. **Extract ticket IID.** Parse the source branch name for the ticket number (first `\d+` match after the branch prefix). Skip PRs with no extractable ticket number.

4. **Bootstrap cache per ticket.** For each discovered ticket IID where `$T3_DATA_DIR/tickets/<iid>/` does not yet exist:
    - `mkdir -p $T3_DATA_DIR/tickets/<iid>/`
    - Fetch the issue's current label/status from the issue tracker CLI.
    - Write `status.json`: `{"label": "<status label>", "last_checked": "<ISO timestamp>", "discovered_from": "open_mrs", "mrs": ["<mr_url>"]}`
    - No review-message cache file is created: "review requested?" is resolved live — prefer the `mcp__teatree__review_request_check` MCP tool, which returns the dedup verdict plus any existing permalink, and fall back to `t3 review-request check`/`discover` when the MCP server isn't connected — against the channel + the `ReviewRequestPost` DB row, never a JSON oracle.

5. **Merge, don't overwrite.** If the ticket directory already exists, only add newly discovered PR URLs to `status.json.mrs` — never overwrite existing cache data (review messages, transition history).

6. **Report discoveries.** Log each newly cached ticket: `Discovered ticket #<IID> (<status>) from <N> open PR(s)`.

This step is **idempotent** — running it multiple times only adds missing entries. It runs automatically before §9 and §10, so the user never needs to manually populate the cache.

#### 9. Check Ticket Transitions

After all tickets are processed (or when invoked in "check status" mode), scan in-flight tickets for possible status transitions. This covers tickets discovered by §8b as well as any ticket with prior state in `$T3_DATA_DIR/tickets/`.

Run these gate checks for each in-flight ticket:

- **Ongoing → In review:** all PRs have review request messages cached
- **In review → In test:** all PRs merged AND deployed

Each transition updates the issue tracker and calls `ticket_update_external_tracker`. The tracker CLI recipe is in your [issue tracker platform reference](../platforms/references/) § "Transition Logic".

#### 10. Status Check Mode

When invoked with "check status", "check tickets", or "advance tickets" (without batch-implementing):

0. Run §8b (auto-discover) to ensure the cache is populated from open PRs.
1. Scan `$T3_DATA_DIR/tickets/` for tickets with cached state.
2. For each, fetch current issue label/status to determine current state.
3. Run the appropriate gate check (§9a or §9b).
4. Present a summary table:

| Ticket | Current Status | Gate | Ready? | Action |
|--------|---------------|------|--------|--------|
| #12 | Ongoing | All PRs reviewed? | Yes (2/2) | → In review |
| #13 | In review | Merged + deployed? | Partial (merged, not deployed) | Waiting |

5. Ask user confirmation before executing transitions.

#### 11. PR Review Reminders

Review reminders are sent only by the factory's review nag, through `teatree.core.review.review_channel`. Never post one by hand, with `notify post` or any other command: the Slack wire refuses a review-channel post that module did not send.

The rule the module keeps (the admin's):

- A reminder waits Fibonacci days from the previous one: 1, 2, 3, 5, 8, 13, 21. After that the owner is asked about the merge request instead.
- A thread gets at most one message from the factory or the owner in 24 hours.
- A person is named only after they started reviewing that merge request on the forge (a review note or an approval). A Slack reply or reaction does not count. Until then the review group is mentioned.

What this step does: list the owner's open, non-draft, unapproved merge requests that were sent for review, with their pipeline state and the permalink of the original request (prefer the `mcp__teatree__review_request_check` MCP tool, else `t3 review-request check --mr-url <url>`). Report the list. Whether anything more is needed is the owner's decision on Slack; nothing is posted in the owner's name.

#### 12. Data Sync (First Action on Every Load)

**Execute immediately when the skill is loaded** — before responding to the user, before asking what they want, before anything else. This is the first thing followup does on every invocation (both interactive and periodic). The user should never have to ask for a data refresh.

**Always use `t3 <overlay> followup sync`** (or `t3 <overlay> daily` as a one-shot shortcut that also processes reminders) to collect data. This command handles PR discovery, pipeline status, approvals, merge detection, and cache cleanup in one deterministic pass. Never manually call issue tracker APIs to build followup data — the CLI command is the single entry point.

The command discovers open PRs from the repos returned by the overlay's `get_followup_repos()` method. Overlays can return a static list or query the GitLab group API dynamically. The legacy `T3_FOLLOWUP_REPOS` env var is not read by the code — configure the overlay instead.

Internally the command:

1. Discovers open PRs across all configured repos.
2. Enriches each entry with pipeline status, approvals, and colleague comments.
3. Fetches issue labels for linked tickets.
4. Detects PRs merged since the last run and logs them.
5. Cleans review tracking entries for merged PRs.

**During long sessions:** Also re-run data sync after significant events (ticket completed, PR pushed, context switch) — don't wait for the next explicit `/t3:checking` invocation.

### Rules

#### Interactive mode (default)

- **Sequential only.** Interactive followup runs each ticket's delivery cycle in the main conversation and does not delegate ticket implementation to sub-agents — the [`../rules/SKILL.md`](../rules/SKILL.md) § "Sub-Agent Limitations" default applies here. The batch-mode singleton delivery sub-agent (the explicit exception documented in that same section and in [`../wip/SKILL.md`](../wip/SKILL.md) § Rules) is the deliberate carve-out for unattended batch runs, not for interactive followup; the two are not in conflict because they apply to different hosting modes.
- **Never start without user approval.** Always show the confirmation table first.
- **Always pre-fetch external context.** Read all specs before starting implementation.
- **Always run scope analysis.** The issue tracker project ≠ the implementation repo.
- **`t3 <overlay> worktree provision` is mandatory for every ticket.** Never skip it (see `/t3:workspace` § Never Hand-Edit Generated Files).
- **Confirm before transitioning.** In status check mode, always present the table and wait for user approval before executing transitions.
- **Never post review reminders.** The review nag sends them (§ 11).

#### Both modes

- **Label transitions are best-effort.** If the API call fails, log a warning but continue.
- **Transition checks are idempotent.** Running them multiple times is safe — they only transition if the gate is satisfied and the ticket isn't already at the target status.
- **Resolve "review requested?" live, never from a JSON cache.** Prefer the `mcp__teatree__review_request_check` MCP tool — same live read, structured verdict; fall back to `t3 review-request check`/`discover` when the MCP server isn't connected. Both read the channel + the `ReviewRequestPost` DB row; a stale or deleted cache must never cause a duplicate post.

#### Periodic mode only

- **Never implement tickets.** Periodic mode is read-only + status transitions. It never creates worktrees, writes code, or pushes.
- **Auto-execute safe actions.** Ticket transitions (idempotent, gate-checked) proceed without confirmation.
- **Log everything.** Write a timestamped summary to `$T3_DATA_DIR/followup.log` for auditability.
- **Fail silently on auth issues.** If the forge CLI or chat integration is not authenticated, log the error and exit 0 — don't block the cron job.
