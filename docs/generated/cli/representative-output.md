# Representative CLI output

Rendered `--help` output of the front-door `t3` commands, captured deterministically
and drift-checked in CI so it stays a current fixture. This is the short companion
to the full [CLI reference](../cli-reference.md); edit the CLI, not this file.

## `t3`

```
Usage: t3 [OPTIONS] COMMAND [ARGS]...

╭─ Options ────────────────────────────────────────────────────────────────────╮
│ --help          Show this message and exit.                                  │
╰──────────────────────────────────────────────────────────────────────────────╯
╭─ Commands ───────────────────────────────────────────────────────────────────╮
│ capabilities     List each command's --json support and exit-code contract   │
│                  (front-end discovery).                                      │
│ agent            Launch the configured agent with project context.           │
│ sessions         List recent Claude conversation sessions with resume        │
│                  commands.                                                   │
│ cost             Show cycle-to-date SDK-equivalent spend.                    │
│ cost-profile     Profile real dispatches: read share, resume-context cost    │
│                  and addressable upper bounds.                               │
│ tokens           Show per-account Anthropic 5h / weekly token utilization +  │
│                  status.                                                     │
│ push             Push a branch using the forge credential the loop already   │
│                  holds.                                                      │
│ fast-push        Stage, commit and push in one leak-gated step, and open the │
│                  PR when none is open; an open PR keeps its text.            │
│ ui               Browse and run every t3 command in an interactive terminal  │
│                  UI.                                                         │
│ admin            Run the Django admin for the teatree project under a local  │
│                  gunicorn server.                                            │
│ dashboard        Open the teatree dashboard, served by the same local        │
│                  gunicorn as the admin.                                      │
│ login                                                                        │
│ logout                                                                       │
│ info             Installation info (bare) and read-only per-ticket artifact  │
│                  discovery.                                                  │
│ config           Configuration and autoloading.                              │
│ ci               CI pipeline helpers.                                        │
│ review           Code review helpers.                                        │
│ review-request   Batch review requests.                                      │
│ eval             Behavioral eval harness — bare `t3 eval` runs the whole     │
│                  suite; subcommands target one lane.                         │
│ doctor           Smoke-test hooks, imports, services.                        │
│ tool             Standalone utilities.                                       │
│ setup            First-time setup and global skill management.               │
│ assess           Codebase health assessment.                                 │
│ loop             Manage the tick-driven autonomous loops. The singleton `t3  │
│                  worker` owns the per-loop tick cadence in its Kubernetes    │
│                  pod: it drains durable self-rescheduling loop-timer chains  │
│                  (django-tasks `run_after` rows), one per admitted DB `Loop` │
│                  row firing `loops_tick --loop <name>` on its own cadence —  │
│                  there is no master tick, and the DB loops run with no       │
│                  Claude session open. The active preset is the stop          │
│                  condition — one that admits zero loops stops them entirely  │
│                  (there is no fallback plane). The worker also drains the    │
│                  task queue, claiming each pending task headlessly. Check    │
│                  the worker with `t3 worker status`.                         │
│ goal             Standing verified-green goals.                              │
│ worker           The singleton loop-timer worker. Bare `t3 worker` runs it   │
│                  (the cadence owner). `status` reports the live holder + how │
│                  many loops the active preset admits + whether loops         │
│                  actually tick (it EXITS NON-ZERO on a stale fleet) + how    │
│                  the agent admission ceiling is derived; `drain` quiesces    │
│                  admission without stopping anything; `stop` ends the live   │
│                  worker and verifies it against the flock.                   │
│ loops            Manage DB-configured autonomous loops.                      │
│ mcp              MCP server exposing teatree's structured search and         │
│                  gate-preserving writes (stdio, or HTTPS with a sign-in).    │
│ browser          Drive a headless browser held open for this worktree        │
│                  (Playwright): open, act, inspect, close.                    │
│ notion           Headless Notion access (integration token) — read           │
│                  pages/comments/properties, write scoped.                    │
│ prompts          Manage and trigger reusable prompts.                        │
│ slack            Slack integration commands.                                 │
│ task             Alias for `t3 <overlay> tasks <sub>` (sub-agent-friendly    │
│                  short form).                                                │
│ recover          Find (and optionally recover) work stranded by a            │
│                  network-outage death.                                       │
│ dogfood          Overlay-smoke commands — exercise CLI paths so bugs surface │
│                  in the loop, not in E2E.                                    │
│ dream            Idle-time memory-consolidation (dreaming) cron. Distils     │
│                  recent session feedback into the ConsolidatedMemory DB      │
│                  ledger on a low-frequency schedule, decoupled from the live │
│                  work loop. `run` is the manual escape hatch; `tick` is the  │
│                  cadence-gated cron entry point.                             │
│ mutation         Scoped mutation testing over high-value safety modules.     │
│ directive        Directive-driven self-modification — capture and ask        │
│                  always-or-once → interpret → admit → implement → configure  │
│                  → verify → keep-or-revert. Ships TRIPLE-OFF (disabled loop  │
│                  row + off_live_tick + critic/signal code guards) — the      │
│                  master flag graduated default-ON, so the disabled loop row  │
│                  is what keeps a fresh install inert.                        │
│ hook             Run teatree's portable repo-quality hooks in any            │
│                  repository.                                                 │
│ teatree          Commands of this teatree instance.                          │
╰──────────────────────────────────────────────────────────────────────────────╯
```

## `t3 loop`

```
Usage: t3 loop [OPTIONS] COMMAND [ARGS]...

 Manage the tick-driven autonomous loops. The singleton `t3 worker` owns the
 per-loop tick cadence in its Kubernetes pod: it drains durable
 self-rescheduling loop-timer chains (django-tasks `run_after` rows), one per
 admitted DB `Loop` row firing `loops_tick --loop <name>` on its own cadence —
 there is no master tick, and the DB loops run with no Claude session open. The
 active preset is the stop condition — one that admits zero loops stops them
 entirely (there is no fallback plane). The worker also drains the task queue,
 claiming each pending task headlessly. Check the worker with `t3 worker
 status`.

╭─ Options ────────────────────────────────────────────────────────────────────╮
│ --help          Show this message and exit.                                  │
╰──────────────────────────────────────────────────────────────────────────────╯
╭─ Commands ───────────────────────────────────────────────────────────────────╮
│ status            Show the loop's last-rendered statusline.                  │
│ stop              Print how to stop the durable, worker-driven loops.        │
│ claim             Claim the session-scoped t3-master slot for this Claude    │
│                   session.                                                   │
│ owner             Show which session owns the t3-master slot AND this        │
│                   session's own id.                                          │
│ whoami            Print this Claude session's own id — what a hand-off       │
│                   ``--to`` targets.                                          │
│ release           Release this session's t3-master claim.                    │
│ claim-next        Atomically claim the oldest pending dispatchable Task,     │
│                   then emit it.                                              │
│ list              Print LIVE loop status: each loop's enabled state,         │
│                   cadence, last fire, and next tick.                         │
│ reclaim-markers   Release non-terminal markers whose ticket is terminal,     │
│                   gone, or stalled, freeing intake budget.                   │
│ pause             Pause a mini-loop durably — EMERGENCY-only; prefer         │
│                   presets/schedules or `loop override`.                      │
│ resume            Resume a paused OR disabled mini-loop — EMERGENCY-only;    │
│                   prefer presets/schedules or `loop override`.               │
│ disable           Disable a mini-loop durably — EMERGENCY-only; prefer       │
│                   presets/schedules or `loop override`.                      │
│ override          Set the MANUAL per-loop override (on/off/clear) — the one  │
│                   handle that beats the preset.                              │
│ loop-state        Read a known mini-loop's durable state, read-only (ENABLED │
│                   when never touched; refuses an unknown name).              │
│ self-improve      Self-improving monitor — scheduled smell detection with a  │
│                   tiered action ladder. The worker runs it on a separate     │
│                   `loop-self-improve` LoopLease so a long self-improve cycle │
│                   never blocks a fast per-loop tick (BLUEPRINT § 5.7).       │
│ slack-answer      Reactive, token-cheap Slack-answer loop. The inbound-event │
│                   wake is the primary drain (~1s); the worker's timer is the │
│                   fallback safety net on a 5m default cadence, on a separate │
│                   LoopLease so a long answer cycle never blocks a fast       │
│                   regular tick.                                              │
│ drain-queue       Reactive DB-queue drain loop — keeps the django-tasks DB   │
│                   queue advancing without an always-on `db_worker`. Runs on  │
│                   a tight cadence (default 30s) on the `loop-drain-queue`    │
│                   LoopLease: it retires stale READY jobs, then drains a      │
│                   bounded batch of the fresh remainder, and stands down      │
│                   while a live worker holds either worker singleton.         │
│ directives        Read the standing directives, or switch a slot off and     │
│                   back on.                                                   │
│ preset            Named loop-state presets — mode switching.                 │
│ cadence           How often each loop runs.                                  │
│ schedule          Weekly preset schedules — the L2 calendar.                 │
╰──────────────────────────────────────────────────────────────────────────────╯
```
