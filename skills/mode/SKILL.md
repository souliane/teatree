---
name: mode
description: The operating mode — one of five named presets (present / afk / maintenance / token-outage / off) deciding which loops run. Use when switching mode for a holiday or an unattended run, configuring the weekly schedule, answering the deferred-question backlog, or debugging the mode resolver.
eval_exempt: thin chairside reference for the `t3 loop preset` and `t3 <overlay> questions` commands; behaviour is enforced by the PreToolUse question hook and pinned by scenarios/askuserquestion_slack_resolution.yaml, not by this skill's prose
compatibility: Linux
metadata:
  version: 0.0.3
requires:
  - rules
---

# Mode — the single operating posture

There is ONE concept. A `Mode` row is a pure per-loop on/off table; `resolve_active_mode()`
resolves the active one and every consumer reads it.
deleted the three intrinsic
posture booleans that survived the availability merge, so what a mode MEANS is exactly
which loops it admits — there is no second axis to drift from the mask.

The full spec lives in `BLUEPRINT.md` §5.6.3 + §17.1 invariant 9; this skill is a
chairside reference for the day-to-day commands.

## When to load

Load `/t3:mode` when the user wants to:

- See or change the active mode, or clear an override and return to the schedule.
- Configure the weekly schedule that picks a mode per time slot.
- Answer or dismiss the deferred-question backlog.
- Debug why the agent is or isn't intercepting `AskUserQuestion`.

## The five presets

| preset | what it admits |
|---|---|
| `present` | everything — deliver, interact, keep the improvement loops warm |
| `afk` | the daily job without colleague interaction: every loop but `directive_loop` works; only the colleague actions in its `allowed_actions` go out, as the factory bot, never in the owner's name (tune with `t3 loop preset edit afk --action <action>=allow\|hold`) |
| `maintenance` | self-repair only: keep the box healthy, drain the local queue, heal CI, back up, and finish the factory's own fixes — it follows up and ships our own open merge requests (fix rounds, reviews, review requests, evidence and merges: `colleague_actions.OWN_MR_ACTIONS`), takes no intake and reviews no colleague's merge request |
| `token-outage` | only the loops that call no model — the token-budget guard |
| `off` | completely off; the switch reports what it strands, because nothing reaps stacks and nothing answers Slack |

The postures are a CHAIN — `present` >= `afk` >= `maintenance` >= `off` — so stepping
down one can only ever remove work. `token-outage` sits outside it: it is defined by a
PROPERTY (no model call), not by a position, so a new AI loop lands outside it by
construction rather than by someone remembering to add it.

Every preset is TOTAL — it holds a `true`/`false` opinion on EVERY live loop, so what a
preset does is readable from the preset alone, and a loop added later is written `false`
into every one of them. A stored `offline` override / slot / setting migrates to `off`.

The names are operator-editable data, but an override naming a mode no row carries is
REFUSED rather than written — a dangling name would silently fall open to base config.

## Resolution — a single deterministic precedence

1. **A `LoopState` hold** — the emergency brake (`t3 loop pause` / `disable`). A held
   loop never runs, whatever anything below says.
2. **The manual override** — `Loop.enabled` as a TRI-STATE (`None` = no opinion, the
   normal state). It carries the REQUIRED reason it was set, nothing auto-clears it, and
   `t3 loop override <name> clear` is the only thing that lifts it.
3. **The manual preset override** — the `ModeOverride` row, set by
   `t3 loop preset use <mode> --reason "<why>"`. This is how an operator pins `off` or `token-outage`.
4. **The active schedule slot** — the `active_loop_schedule` calendar's governing slot.
5. **The configured `default_mode`** (`present` when unset).

A keystroke decides nothing here. Presence used to upgrade a schedule- or default-reached
mode, and it was the one arm that flipped with no observable event — raised by typing,
lowered by the mere absence of it — so a decision persisted under one side of it could
not be kept correct. It is still read for live-turn QUESTION routing; it no longer
decides which loops run.

Everything fails OPEN: an unreadable DB, a deleted mode, a malformed slot all resolve to
a mode that admits every loop, because a resolution that could not answer at all must not
mask the whole fleet.
Failing closed to the most restrictive posture is what muted the owner for a week; a
broken control plane must interrupt the user, not silence them.

## CLI surface

For deferred questions, prefer `mcp__teatree__question_list` (owner-audience pending cards, oldest first; page beyond the default 50 with `offset`) and `mcp__teatree__question_answer`; CLI works when MCP is unavailable; `--all` has no MCP filter.

```bash
# The active mode, the layer that decided it, and the per-loop verdict table.
t3 loop preset show

# Every mode, with the ACTIVE marker.
t3 loop preset list

# Hard hold — every work loop off (a holiday, or "nothing runs today").
t3 loop preset use off --reason "holiday"

# Drain-only — finish and merge what is in flight, take no new intake.
t3 loop preset use maintenance --reason "finish current work" --lift-by 2h

# Unattended run: keep taking new work, colleague-facing loop off.
t3 loop preset use afk --reason "background work"

# Back to the full table.
t3 loop preset use present --reason "normal operation"

# Overrides persist; --lift-by is a reminder. Clear to resume the schedule:
t3 loop preset auto

# Read the deferred-question backlog.
t3 <overlay> questions list          # pending only
t3 <overlay> questions list --all    # include answered/dismissed

# Resolve one — writes a `DeferredQuestionAudit` row.
t3 <overlay> questions answer 42 "yes, ship it"
t3 <overlay> questions dismiss 42 --reason "stale"

# Re-post the pending backlog to the user's Slack DM (idempotent).
t3 <overlay> questions resurface
```

The dashboard's `/dash/loops/` header offers the same switch, routed through the same
`set_mode_override` chokepoint so the two surfaces cannot diverge.

## How the question path works

Questions are never buffered on a mode — they are asked immediately.
The
`handle_mirror_question_to_slack` PreToolUse hook checks whether the current turn is
**user-driven**:

- **User-driven turn** — either the owner acted within `LIVE_TURN_FRESHNESS` = 90 s
  (`is_live_user_turn`: a typed prompt or an in-client answer), or the owner opened the turn
  (`owner_opened_turn`: the newest turn-opening prompt in this session's transcript is the
  owner's typed words or an in-client answer, however long ago): the question renders
  **in-client** and goes nowhere else — it is not posted to Slack and not recorded
  (a recorded row with no Slack ts
  is exactly what the tick drain re-posts). This is the
  escape that makes `/checking`
  work without a mode flip.
- **Autonomous / loop-driven turn** (a scheduled fire, a task notification, a bare loop
  tick, an unreadable transcript): the hook records an `INTERNAL` `DeferredQuestion` the
  owner never sees and emits `permissionDecision=deny` naming the row id — a suspended
  autonomous session has no path to receive a Slack reply in-band, so the agent decides it
  itself, or re-records a genuine owner decision with `questions record --decision --checked`.

Either way the `tool_use` block stays in the transcript, so the structured-question
Stop gate sees it and the turn completes — the deny is a *sanctioned destination* for
the same tool call, never a prose fallback.

## Statusline

The anchors zone shows the active mode and the pending-question backlog depth — so the
user sees both from any terminal consuming the statusline.

## Related

- BLUEPRINT.md §5.6.3 — the full spec.
- BLUEPRINT.md §17.1 invariant 9 — the every-user-directed-question-is-captured guarantee.
- `/t3:rules` § "How to Ask a Question" — the gate this composes with.
- `/t3:health` — the preset/schedule editing surface on `/dash/presets/` (the loop-by-preset matrix, **Manage presets**, schedules).
