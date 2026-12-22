---
name: health
description: Read and act on the global operational-health chip — the green/yellow/red factory-health verdict and its known-issues registry. Use when the statusline health chip is yellow/red, or the user asks "what's wrong", "why is health red", "is the factory healthy", "known issues".
compatibility: Linux
requires:
  - rules
eval_exempt: thin detail/reference skill — points at the `health` CLI; no standalone agent behaviour to grade.
metadata:
  version: 0.0.1
---

# Health — Global Operational-Health Chip + Known-Issues Registry

The statusline anchors zone carries a `health: ●` chip: a single green / yellow / red verdict for "is the factory healthy right now", plus the count of open issues. This skill is how you read the detail behind that dot and act on it.

`operational_health` (the global aggregator) is NOT `core.health` (per-worktree readiness probes). This chip is the factory-wide verdict; those probes are one worktree's post-provision checks.

## The verdict

Computed from deterministic durable signals — stale loop ticks, failed tasks, a RUN of harness-fault deaths, and each overlay's `get_health_signals()` — each persisted as a `KnownIssue` row so the verdict survives compaction.

The failed-task signal collapses ANY number of failures into one **yellow**, so it alone can never redden. The harness-crash run is the sibling that can: three consecutive FINISHED tasks all dying in the harness (`harness_crash` / `harness_control_timeout`) is **critical** — a factory that dispatches and completes nothing must never read healthy. One completion anywhere in the run clears it.

- **red** — any critical signal, or three-or-more concurrent yellows.
- **yellow** — any non-critical signal.
- **green** — nothing open.

The chip is read-only (it never reconciles at render time). The loop tick reconciles the registry each beat, and `health show` reconciles before printing — so an auto-derived issue whose signal has cleared auto-resolves by construction; you never chase a stale entry.

**A tick that could not READ a signal source resolves nothing**. A collector whose read failed contributes the same empty slice as one reporting all-clear, and absence is what retires a row — so an unreadable source used to retire the CRITICAL it could no longer see and turn the chip green on an unchanged fault. Each unread source is now recorded as its own critical `health-collector-failed:<source>` row (the tick reads **red**, not green) and the auto-resolve pass is suspended until every source answers again. A `health-collector-failed:*` row on the chip means the verdict beside it is incomplete: fix the read, and it clears itself on the next healthy tick.

## The single command

```bash
t3 <overlay> health show                 # reconcile + print the verdict and every open KnownIssue row
t3 <overlay> health show --json          # structured payload instead of the table
t3 <overlay> health add "<text>"         # record a manual issue the signals cannot see (warning)
t3 <overlay> health add "<text>" --critical   # record it at critical severity
t3 <overlay> health dismiss <id>         # acknowledge and close an open issue by id
```

`show` lists each open issue with its severity, overlay, and a **clickable evidence link** (the jump-to-proof URL the signal carried). Auto-derived rows resolve themselves when their signal clears; manual rows only ever close via `dismiss`.

## When to load

Load `/t3:health` when the statusline health chip is yellow or red, or the user asks "what's wrong", "why is health red", "is the factory healthy", or "what are the known issues". Read the detail with `health show`, then act on the specific issue — the chip is a pointer, the row's evidence link is where you look.

## Reading vs acting

`health show` is the read surface — start there. Then:

- A **stale-tick** issue points at a wedged loop — the evidence is the loop, not this skill; go fix or restart it.
- A **failed-tasks** issue is the durable "something failed" proxy — triage the failing tasks.
- An **overlay-declared** issue carries the overlay's own summary + evidence — follow it.
- A **reclaim-stalled:disk** issue means the freeing pass keeps running below the critical free-disk floor (10 GB) and
  returning nothing — read `t3 loop status`'s persisted plan for the per-lever yield, and reclaim by
  hand if the levers are genuinely exhausted. It resolves itself once free space recovers.
- A **stack-skills-missing** issue names recent dispatches on a Python/Django repo whose recorded
  bundle (`TaskAttempt.skills_loaded`, else the skill receipt) lacks `ac-django` / `ac-python`, and
  finished runs that never loaded one their prompt told them to load — check that the host has both
  SKILL.md bodies, that the ticket's recorded worktree is a real checkout and its clone resolves, and
  that the lane can load or read the skill. It clears once the 6 h window holds none.
- Something the signals cannot see (a stale DB snapshot, a known-broken external dependency) → `health add` it so it is visible on the chip until resolved.
- An auto-derived issue you have chosen to live with → `health dismiss <id>`.

Resist building a dashboard. The chip + the `health show` table are the whole surface.

## Loop staleness — a health signal

The day's autonomous work is driven by **DB-configured loops**. Each `Loop` row is the durable definition of one autonomous loop — a unique name, exactly one of a `script` or a `Prompt` (the loop XOR), its cadence (`delay_seconds` interval or `daily_at` wall-clock), an `enabled` flag, and `last_run_at` (the cadence anchor). The DB `Loop` table is the **single source of truth** for which loops run and on whose cadence: the live tick reads the table, and so do the statusline and `t3 loop list`. The domain scanners under `teatree.loops` stay as the scan units a loop invokes — they are not separate loops.

**The `t3 worker` owns the per-loop tick cadence.** There is no single shared-tick cron and no master tick. The singleton `t3 worker` drains one self-rescheduling `loop_timer` chain per verdict-admitted `Loop` row, each firing `loops_tick --loop <name>` on that loop's own cadence — so the DB loops run with no Claude session open. There is no native Claude `/loop` cron mirror: enabling/disabling a loop is the DB toggle below (the reconciler adds/prunes that loop's timer at once); check the worker with `t3 worker status`. The worker runs only in a Kubernetes pod; no `t3` command starts a worker or ticks a loop from a laptop.

The [worker monitor](../../docs/blueprint/worker-monitor.md) can alert outside the factory when the supervisor stops checking in.

### When to load

Load `/t3:health` to read the live loop state ("which loops are running", "loop status", "loop health", "is the loop ticking") or to trigger the DB-configured loops ("trigger a loop", "run the loops").

### Reading status (read-only)

```bash
t3 loop list            # live loop status, computed from the DB Loop table
t3 loop list --json      # the same status as a machine-readable payload
t3 loops list            # the DB Loop rows directly: name, enabled, cadence, last run, next due
```

`t3 loop list` is the live glance — it recomputes on every call, unlike `t3 loop status` which prints the cached statusline written at the last tick (its countdowns go stale). Both `t3 loop list` and the statusline now read the `Loop` table, so they never drift.

#### Output contract (`t3 loop list`)

- Two labeled sections in fixed order — **`infra slots:`** first, then **`mini-loops:`** — never merged. The mini-loop rows reflect the `Loop` table (each row's `enabled`, cadence, `last_run_at`, next-due).
- Each loop line is `<name>  <enabled|disabled>  cadence <dur>  last <age>  next <when>`; infra-slot lines append `held` or `idle`.
- `next` reads `overdue` when the next fire is in the past and `—` when the loop has never fired (`last` is also `—`).
- One **t3-master** line: the owning session id, its `owner_pid`, whether that pid is `alive` or `dead/unknown`, and whether the claim is `live` or `stale`; `unclaimed` when no session holds it.
- A **STALL** line appears only when the most recent tick is older than twice the tick cadence: `STALLED — last tick <age> ago`, followed by a one-line remediation hint.
- No preamble, no "Here is the loop status."

### Triggering loops

The worker's timer chain fires `loops_tick --loop <name>` in its pod — there is no `t3` command that ticks a loop, and there is no master tick. The one preview that stays is the followup dry run, run in the worker pod:

```bash
python -m teatree loops_tick --loop followup --dry-run          # preview the colleague-facing posts, post NOTHING
python -m teatree loops_tick --loop followup --dry-run --json --overlay <name>   # same, scoped to one overlay
```

**`--dry-run` (followup only) — verify a posting change without firing it at real people.** Runs the
real built-in followup scanners inside a database transaction that is never committed and swaps ONLY the final Slack call, so every
live read, gate and decision still runs and there is no second decision surface to drift. It emits one row per
candidate — target, author, the self/foreign/unreadable authorship verdict, the action it would have taken, the
channel/thread, the live outcome and the refusal reason — and writes nothing: no post, no reaction, no
`DeferredQuestion`, no `ReviewRequestPost` claim, no `OnBehalfAudit`, no `LoopLease`, and no `Loop.last_run_at`
bump. Overridden overlay hooks are omitted and listed as not previewed because they may write to the forge.

Selection deliberately bypasses the live admission gate, because `followup` is previewed precisely while it is
masked off — a gated preview would answer "0 candidates" and read as a clean bill of health for a scan that
never ran. The live verdict is reported in the header instead (`live tick would be: blocked — <reason>`).

It is a gate, not only a report:

| exit | meaning |
| --- | --- |
| 0 | complete — every candidate the guard cleared is self-authored and no overlay hook was omitted |
| 1 | BREACH — a candidate would be acted on that the authorship guard does not class as the owner's |
| 2 | usage — `--dry-run` was passed with a loop other than `followup` |
| 3 | INCOMPLETE — no scanner was selected, or an overridden overlay hook was omitted and could not be certified |

A foreign or unreadable candidate the guard REFUSED is the guard working: it is listed as refused and exits 0.

Each per-loop tick claims that loop's `loop:<name>` lease; a non-owner session SKIPs. A loop runs only when its `Loop` row is `enabled` AND `is_due` AND the unified `LoopState` verdict (`loop_state_admits`) admits — a disabled or cooling row is skipped, AND a loop held by a `LoopState` pause/disable (`t3 loop pause`/`disable`) is skipped too (the unified verdict), so triggering a loop never runs a held loop and never bumps a held loop's cadence anchor. Loop control is `/loops` (`t3 loop resume`/`disable`/`pause`) + the DB `LoopState` tier only — there is no env kill-switch. Each script-backed `Loop` row carries its OWN on-disk entry point `src/teatree/loops/<name>/loop.py` (the module exposing that loop's `MINI_LOOP`) — the `script` column is per-loop and load-bearing; there is no shared runner. The live tick reads each admitted row's column to decide what to dispatch, and the worker's per-loop runner (which scopes `dispatch_loop_table` to that one row) honours the SAME enabled / due / unified-verdict gates; a row whose `script` does not resolve to a real registered loop module raises loudly rather than silently running nothing. A prompt-backed row dispatches its own registered mini-loop's `build_jobs`: `arch_review`, the one prompt-backed default, runs `ArchitecturalReviewScanner`, which takes the skill from `ARCHITECTURAL_REVIEW_SKILL`, so editing the stored `Prompt.body` does not change periodic dispatch.

### Enabling / disabling a loop

```bash
t3 loop resume <name> --emergency   # lift a pause or disable hold and reconcile its timer
t3 loop disable <name> --emergency  # hold a loop in DISABLED state
t3 loop pause <name> --emergency    # reversible hold (LoopState only) — does NOT flip the durable Loop.enabled row
t3 loop loop-state <name> # read the durable LoopState status (ENABLED when never touched)
```

`disable` and `resume` change the durable `LoopState` hold. The row-level `Loop.enabled` manual override is separate; use `t3 loop override` to change it with a reason. A loop's **cadence** is edited from the dashboard's unified loop table (`/dash/loops/`, validated by `teatree.loops.loop_cadence_editing`), and the Django admin (`Loop` rows) remains the place to edit prompt-vs-script. `pause` is a reversible hold; `resume` lifts either hold and leaves any manual override intact.

#### The toggle IS the whole job

The DB toggle is the whole job. The enable/disable chokepoint runs the reconciler, which adds a `loop_timer` chain head for a newly-enabled loop and prunes the timers of a disabled one at once — so the worker starts/stops driving that loop with no `CronCreate`/`CronDelete` step. There is no `claude-spec` to read and no cron to register.

- **Resume a loop `X`:** `t3 loop resume X --emergency` — clears its hold; the reconciler heads its timer chain when the other admission layers allow it.
- **Disable a loop `X`:** `t3 loop disable X --emergency` — sets its hold to DISABLED; the reconciler prunes its queued timers.
- **Confirm the worker is running:** `t3 worker status` (the live flock holder + what the active preset admits + per-loop timer counts). If the preset admits work but no worker runs, the worker pod is down. A preset admitting ZERO loops stops the loops entirely and is the ONLY stop — it quiesces the worker's executors and leaves the process alive, so the next schedule boundary still lands. `/dash/loops/` shows that verdict read-only; the posture itself is switched there or with `t3 loop preset use <name> --reason "<why>"`.
- **Stop or recycle the worker:** `t3 worker stop` drains, SIGINTs the flock holder (a SIGTERM instead parks every run in progress first, as a container stop does), and verifies the flock was released (non-zero, with the pid, when it did not exit). `t3 worker drain` on its own quiesces admission and leaves the worker running, but every in-flight worker run checkpoints at its next heartbeat (it parks with its session id and resumes once the gate clears; `stop` with a drain and a manual `worker_quiescing=true` do the same) — the box then admits ZERO work until `worker_quiescing` goes back to `false` — prefer the `mcp__teatree__config_setting_set` MCP tool, falling back to `t3 <overlay> config_setting set worker_quiescing false` when the MCP server isn't connected — or a fresh pod boot clears the gate.

### Presets & weekly schedules (mode switching)

`t3 loop <disable|pause|resume>` are per-loop. **Presets** switch many loops at once as a read-time MASK above the base config and below a `LoopState` hold — no rows are rewritten on a switch. A preset's `entries` are **tri-state** per loop (`on` / `off` / *absent = inherit* the base `Loop.enabled`). Resolution order (first opinion wins): L4 `LoopState` hold → L3 manual override → L2 active-schedule slot → L1 `Loop.enabled`.

```bash
t3 loop preset list                      # every preset + the ACTIVE marker
t3 loop preset show                      # active preset + WHY + per-loop effective verdict (deciding layer)
t3 loop preset show maintenance          # a named preset's entries
t3 loop preset use maintenance --reason "<why>"  # holds until cleared; --reason is required
t3 loop preset use afk --reason "<why>" --lift-by 2h  # --lift-by (2h/30m/1d or ISO-8601) is shown, never a TTL
t3 loop preset auto                      # clear the override — the schedule decides again
t3 loop preset create|edit <name> --set review=off --set dispatch=on [--scope <overlay>]
t3 loop preset delete <name>

t3 loop schedule list | show [<name>]    # the weekly calendars + their slots
t3 loop schedule set-active standard     # one write switches calendars (e.g. flip to a holiday one)
t3 loop schedule clear-active            # no L2 layer — presets apply only via a manual override
t3 loop schedule set-slot standard 0,1,2,3,4 19:00 afk
t3 loop schedule set-slot standard 0,1,2,3,4 20:00 maintenance --slot-id <id>
t3 loop schedule delete-slot standard <id>
```

`set-slot` creates a slot without `--slot-id`; with one, it updates that slot's days, start time, and preset. `show` renders every slot ID in brackets (and as `id` with `--json`); use that ID for an update or `delete-slot`.

Seeded defaults (owner-editable DB data, never clobbered by re-seeding): presets `present` / `afk` / `maintenance` / `token-outage` / `off`, and schedules `standard` / `always-afk`. A fresh install seeds everything and PINS `active_loop_schedule` to `standard`, so a fresh box runs a sample weekday calendar (`present` in the day, `afk` at every other hour, in the schedule's zone or the project's `TIME_ZONE` until you set one); the provenance-aware seed never overrides an operator who switched calendars or cleared the pin. Everything fails OPEN: a deleted preset/loop/schedule resolves with a WARNING + a `t3 doctor` finding — a broken schedule can never brick the fleet. A preset is a TOTAL per-loop on/off table (activated through the one `set_mode_override` chokepoint behind `t3 loop preset use`) plus one setting-shaped opinion, `allowed_actions` (the colleague actions it lets out, `*` for all), read at SELECTION time so a loop whose output a posture holds is never dispatched to produce it. Which overlays the full-fleet scanners sweep is NOT a preset fact — it is the active overlay's `scanned_overlays` declaration, because it answers whose repos this box looks after, which does not change when the operator goes AFK. `token-outage` auto-engages while a usage window is parked.

The dashboard's **`/dash/presets/`** page is the same control surface with a UI: switch the active schedule and the active preset, set each preset's `on` / `off` for every loop in the loop-by-preset matrix, create / rename / delete a preset and edit its description under **Manage presets**, and add or remove schedule slots. Every write goes through the `teatree.loops.preset_editing` / `preset_admin` / `schedule_editing` seams — the same ones the CLI verbs above call — so the two surfaces cannot diverge. A rename re-points every by-name referrer (the override row, schedule slots, and the settings that select a preset) in one transaction, and a delete is refused while any of them still names the preset. The switch refuses a preset name no row carries rather than writing an override that would silently fall open to base config.

To read what the box is currently configured to DO — model and reasoning effort per tier, credential entry names and whether each resolves, the kill switches, the concurrency and memory caps, and any config self-repairs that were applied — open **`/dash/settings/`**, the ONE settings page (`/dash/config/` redirects there). The resolved readouts sit at the top; below them every config key is listed and EDITABLE, grouped by the declaration it belongs to, so nothing is hidden. It is composed from the same resolvers the CLI reads (`get_effective_settings()`, `resolve_agent_config()`), so it cannot disagree with the `mcp__teatree__config_setting_get` MCP tool — which returns one key's effective value, source and scope, with `t3 <overlay> config_setting get` as the fallback when the MCP server isn't connected — and it never renders a secret value — a credential row shows the entry NAME plus a resolves yes/no, and a secret setting's value is masked to `***`.

### Reactive infra loops (not DB `Loop` rows)

Three tight-cadence reactive slots run separately from the DB-configured domain loops above — self-contained cycle commands, not scanner ticks. **All three are worker maintenance chains** (`teatree.loops.timer_reconciler`: `run_slack_answer`, `run_self_improve`, `drain_chain`), so the `t3 worker` pod drives them with NO Claude session open, and a session registers nothing. Registering one of these as a cron/`/loop` is refused by the `block-cron-loop-shell` PreToolUse gate (`/t3:rules` § "Never Cron a `t3 loop` Command From a Session"). `t3 loop slack-answer status`, `t3 loop self-improve status` and `t3 loop drain-queue status` read each queue; their cadence is env-overridable on the worker (`T3_SLACK_ANSWER_CADENCE`, floor 15s; `T3_SELF_IMPROVE_CHEAP_CADENCE`; `T3_QUEUE_DRAIN_CADENCE`, floor 10s).

Each acquires its own dedicated `LoopLease` slot (`loop-slack-answer` / `loop-self-improve` / `loop-drain-queue`), which is what lets the worker chain and an owner session share a slot without ever running two cycles at once — and stops a slow cycle blocking another. They stay off the DB `Loop` table because their sub-minute cadence cannot be expressed as a minute-granular `Loop` row, not because a session has to drive them.

For ownership hand-off, claiming, the lease/owner machinery, and how the cron drives the tick, see `t3:internals`.
