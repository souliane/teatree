---
name: next
description: Wrap up the current session — structured result and pipeline handoff.
compatibility: Linux, git, the `t3` CLI on PATH.
requires:
  - rules
metadata:
  version: 0.0.1
---

# t3:next — Session Wrap-Up & Pipeline Handoff

Run this before ending any session. It reports what happened and lets the pipeline schedule the next step.

## When to Run

- User says "done", "next", "wrap up", "finish"
- Session is about to end (context getting long, user switching tasks)
- Headless agent is about to output its final result

## Workflow

### 1. Auto-Enqueue the Next-Phase Task

**When:** the current task is an interactive phase task (`scoping`, `coding`, `testing`, `reviewing`, `shipping`) with a clear outcome that does **not** require further user input. Skip when the user hasn't confirmed the outcome, or when you'll set `needs_user_input: true` below. **Also skip when the work has already shipped** — the issue is closed, the PR is merged, and you ran the phase as a post-merge audit. Enqueueing a `reviewing` task for a closed ticket creates a no-op headless run; record the audit outcome in the structured result and stop.

**Why:** the `next_steps` JSON field is descriptive — the pipeline does NOT parse it to create follow-up tasks. Interactive task completion does NOT record a `TaskAttempt`, so `_advance_ticket()` never fires and the ticket is orphaned. The next pending task the worker picks up will be for a different ticket, and the just-completed phase stalls.

**What to do:** prefer the `mcp__teatree__task_create` MCP tool to enqueue the next-phase Task as `HEADLESS` (so a worker claims it immediately) — fall back to `t3 <overlay> tasks create` when the MCP server isn't connected. The `--reason` body is the prompt the headless worker will see — include the locked decision from this session and the concrete implementation task list.

```bash
# CLI fallback (MCP server not connected)
t3 <overlay> tasks create <TICKET_PK> \
  --phase <next phase> \
  --reason-file <path-to-prompt>.md
```

For short prompts, pass `--reason "<text>"` directly. For multiline prompts, write them to a tempfile and use `--reason-file`, or pipe via `--reason -` (stdin).

**Phase transitions:** `scoping → coding`, `coding → testing`, `testing → reviewing`, `reviewing → shipping`.

**Gotcha:** the `<TICKET_PK>` argument takes the teatree **ticket PK** (visible as `ticket_id` in the `mcp__teatree__task_list` MCP tool, or `t3 <overlay> tasks list`), NOT the external issue number — they differ. Confirm via the returned `ticket_id`, not by guessing.

### 2. Emit Structured Result

Output a JSON block on the **last line** of the session. **When step 1 enqueued a next-phase task, include its `task_id` in `next_steps`** so the user can trace the handoff.

```json
{
  "summary": "one-line description of what was accomplished",
  "needs_user_input": false,
  "user_input_reason": "",
  "files_modified": [{"path": "src/acme/foo.py", "action": "modified"}],
  "next_steps": ["run e2e tests", "update docs"],
  "notes_for_next_phase": ["the slow test needs the e2e stack up; it is not flaky"]
}
```

`notes_for_next_phase` is optional, at most 5 short items: facts you verified and traps you hit that the next phase on this ticket will need and that the code, the ticket and the diff do not already show. The next phase reads them first and re-checks each. Write them there, never in your own memory.

Set `needs_user_input: true` if the next step requires human judgment. The system will create a new interactive task for it.

`next_steps` is a contract field for downstream tooling and the user. Each entry must describe action that will be taken (by a queued task, the next pipeline step, or the user explicitly). Items prefixed with "follow-up:" or "worth doing later" indicate the writer punted — these are not next steps, they are deferrals, and they belong fixed/bundled/asked-about, not listed.

### 3. Display Summary

Before ending, show the user what happened:

```text
════════════════════════════════════════════════════════════════
  SESSION COMPLETE

  Summary: <what was done>
  Ticket:  <ticket number> — <current state> → <next state>
  Next:    <what the pipeline will do next, or "pipeline complete">
════════════════════════════════════════════════════════════════
```

This is non-negotiable — the user must see what `/t3:next` did.

## What NOT to Do

- Do not end without displaying the summary
- Do not manually advance the ticket **state** — the FSM transitions are owned by `_advance_ticket()`. Step 1 creates the next-phase **Task** (which is different) so the headless worker has something to claim.
- Do not skip step 1 with "the pipeline will pick it up." A session that locked a phase decision but left no follow-up Task orphans the ticket — the pipeline picks unrelated pending tasks instead.
- Do not list unaddressed session findings (operational notes, bugs raised, unfixed lapses) as `next_steps` items. `next_steps` describes legitimate forward-looking work the pipeline will do — NOT a dumping ground for things you noticed but didn't address. Apply `t3:rules § Do Work Now` to each finding before listing it: fix in this session, bundle into the next-phase task, or use `AskUserQuestion` to choose a lane. If a finding ends up in `next_steps`, it must be a deliberate handoff (e.g., "task TODO-88 ships teatree#23 + bundled proxy parity fix"), not a deferral.
