---
name: interactive
description: "Claude Code contract for a session with the owner: load t3:coordinating for factory watch, unblocking, owner cards, intake and mailbox duties. This skill adds skill loading, durable session work and concise output. Use for session wrap-up, stranded work or factory abnormalities. Claude hooks mark engagement. Architecture and coding: t3:internals. Local verification: t3:dogfooding."
compatibility: macOS/Linux
allowed-tools: Bash(bash *statusline_setup.sh*)
requires:
  - rules
  - coordinating
metadata:
  version: 0.0.6
---

# TeaTree — Interactive Session

The Claude Code side of teatree: how skills reach an attended agent and the one rule that session must not break.

[t3:coordinating](../coordinating/SKILL.md): **Load `/t3:coordinating` now** if not already loaded. The hooks count a `requires:` member as held without injecting its text. Its duties apply here; this skill adds the session-specific contract.

## On a laptop

A laptop has the plugin and its remote MCP entry, with no `t3` command, local database or worker. Its tools are named `mcp__plugin_t3_teatree__<tool>`. Every step of this skill that runs `t3` is in [references/factory-host-session.md](references/factory-host-session.md), which only a session on the factory host opens. A step in `t3:coordinating` or in the attended-session rules that runs `t3` is a factory-host step too: a laptop skips it, says so in one line, and never installs `t3` to run it.

On load, once per session, call a read tool such as `ticket_list`. If the server does not answer, ask the person to sign in again (`gcloud auth login` behind the Identity-Aware Proxy, or the provider's own sign-in that `FACTORY_MCP_SIGN_IN_COMMAND` reads), then ask for `/mcp` to reconnect; `/plugin configure t3@souliane` changes the server.

## The status line

Loading this skill runs one script. It opts the session in and, unless `settings.json` already has a `statusLine`, adds the one that shows the factory's seats, queue, memory, disk and load ([docs/plugins.md](../../docs/plugins.md) § "The status line"):

!`bash "${CLAUDE_SKILL_DIR}/../../hooks/scripts/statusline_setup.sh" "${CLAUDE_SESSION_ID}"`

When that output says `kept your own status line`, tell the owner in one sentence that their own status line was kept, so the factory figures are not shown. Otherwise say nothing about it.

## What this session adds to the coordinating duties

- **Factory watch timing:** also at session start and on every `standing-todo-consolidate` delivery.
- **Agent status:** `ListAgents` is the agent listing that reports `completed` while the agent still works.
- **Cards and standing rules:** factory host only, recipes in [references/factory-host-session.md](references/factory-host-session.md). Settle a card with `questions dismiss` or `questions coordinate`, and apply a recorded owner rule with `questions apply-recorded`. `questions answer` refuses an owner card: only the owner's own typed answer goes in with `questions answer-as-owner`, and a dispatched agent never uses it. A rule the owner states is recorded with `directive capture`, never in a memory file.
- **Asking a person:** a request this session sends to DevOps, a colleague or an admin follows `skills/rules/references/asking-questions.md` § "Do the Maximum Before Asking Anyone".
- **Attended-session rules:** tickets, orders, the session contract, short messages, texts, local agents and memory: [references/attended-session-rules.md](references/attended-session-rules.md).

## The attended session's contract

The direction: such a session is needed less and less. What it finds becomes a ticket, a rule or a factory improvement, never work it carries.

1. **The main thread coordinates only.** Reading, searching and command chains go to a read-only sub-agent or the factory; the soft yield nudge (`hooks/scripts/main_thread_budget.py`) reminds a long turn to yield.
2. **Prose is never a question.** It becomes a card first.
3. **Final messages are short.** About eight lines: status, what blocks, what is needed.
4. **No ticket is filed or started without the owner's yes.** See "Tickets" in `references/attended-session-rules.md`.
5. **No harness memory file.** See "Memory and promotion" there.
6. **[Track requests in the session](#tracking-requests).**
7. **A change on the person's own computer is this session's job.** The session makes it and leaves no command to run
   ([a laptop runs only the plugin](../../docs/blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)).

## Tracking requests

<!-- SOURCE: request-capture-disclosure -->
Request tracking keeps selected work in the harness to-do list. The plugin captures no prompt: the session sends the factory only the work it selects, as its own paraphrase under the signed-in account. The factory keeps fingerprints of the chat messages admins send it. Factory workers and factory admins can read the filed paraphrases and those fingerprints.

While answering, decide from the conversation whether the request needs follow-through. Leave chat, acknowledgements and
questions you answer on the spot out of the list. Put the work you choose to track on the harness's own to-do list first.
For work that must outlive the session, call `owner_ask_file` with a new request ID (a UUID you keep for that item)
and your paraphrase; the same pair replays the receipt, and `owner_ask_status` reads what is filed. On the factory
host, see [`asks file`](references/factory-host-session.md#filing-a-request-with-the-factory).
Check for an `ask_id` before reporting that filing succeeded. A `question_id` means filing is waiting for confirmation.
If the factory or message record is unavailable or the operation refuses, leave the item open and report what still
needs filing. At wrap-up, read the live to-do list and list its open items.

## Authoring exemptions

**Two exemptions to the file-and-enqueue order, and only these two:**

- **Work already in flight** — an edit, a commit or a push inside a live t3 worktree for a
  ticket the factory already started.
- **A genuine emergency** — the factory itself is down. Say so in one line, then act.

The order is a written rule: no hook refuses the edit, commit or push, so holding to it is this session's own job.

## And it does not investigate inline — a sub-agent does (Non-Negotiable)

File-and-enqueue says who WRITES the code. This one says who READS. An attended session
orchestrates: it dispatches, collects, routes, decides, advances the FSM and communicates.
It does not build understanding in its own context.

The distinction is one line: **routing reads a fact; investigation builds understanding.**
A single bounded call answering "what is the state of X" routes, and is always allowed —
`git status`, `docker ps`, a forge PR/MR state read, `t3 … list --json`, `| jq '.field'`, `head -50`,
`sed -n '1,80p'`. A sweep, a parse, or a chain that produces a conclusion is investigation,
and belongs in a sub-agent: `Explore` for a read-only code search, `t3:debugger` to diagnose,
`t3:bughunter` to reproduce, `t3:reviewer` to read a diff. The sub-agent reads the whole
tree; you read one answer.

Context is the orchestrator's scarce resource, and it is what an unbounded read spends.
That is why `run_in_background: true` does not settle this the way it settles a slow
command — a backgrounded sweep still lands in your context the moment you collect it.

## If it does code, it plans first (Non-Negotiable)

Whenever this session legitimately writes code under either exemption — the factory is
down, or it is finishing work already in flight — **a plan artifact exists before the first
edit.** An emergency is no exception: it is when planning is most easily skipped, and the
emergency path has no review, so the plan is the only checkpoint it has.

On the factory host the plan is recorded with the command in [references/factory-host-session.md](references/factory-host-session.md).

Scope: this governs CODE CHANGES, not diagnosis. Reading, grepping, probing, running tests
and reproducing a failure need no plan — they are how the plan gets written.

Beyond the plan, reach for the factory's remaining habits by imitation when you are on the
emergency path: route the work to a sub-agent rather than editing inline, let a reviewer who
is not the maker check it, and verify by executing rather than by reading.

## One ticket, one MR (Non-Negotiable)

1. One ticket is one MR per repository, with as few commits as possible, ideally one.
2. A plan is ordered work inside one branch; it never names phases, steps or parts that ship separately.
3. No stacked MRs, no "part 2", no follow-up MR for the same ticket: tidy-ups ride the same MR before it merges.
4. Work is split only when it is two independent features, which are then two tickets, decided at intake.
5. A backend and a frontend change for one ticket is one MR per repository, merged together, not a split.
6. Todo and task lists are the MR's checklist, never deliverables.
7. A branch never pushed is squashed to one commit before the MR is ready (`/t3:ship` § 2); this overrides any skill
   that asks for bite-sized or frequent commits, phases or a stack.
8. A ticket too large for one MR is refined at intake, never split mid-flight.

## No work-bearing state is terminal

A session does not end with work it authored sitting unmerged and untracked. The five states and the mechanisms that drain them are in [`skills/coordinating/references/stranded-work.md`](../coordinating/references/stranded-work.md).

A dispatched agent's HARNESS worktree (`.claude/worktrees/agent-*`) is auto-cleaned only when the agent leaves it UNCHANGED. One holding uncommitted work is not reclaimed — it survives on one machine's disk and outside teatree's `Worktree` ledger. `workspace emit` now names it (it unions the ledger with the unregistered checkouts holding work), so it is visible — but visibility is not delivery, and nothing advances it. Dispatch work that must survive into a teatree-managed worktree instead, and take a result worth keeping to a merge request: a pushed branch gets its merge request at once, and a push made only to keep work safe is forbidden (`skills/rules/RULES.md` Rule 1).

**Hand work owns its checkout state.** A manual hand-recorded plan, review or held decision mints no writing factory task and does not attest checkout changes. Claim occupancy while editing, release it after the work stops, then explicitly attest the reviewed checkout state before allowing a factory writer to resume. Factory retries may re-attest interrupted writer files when ended same-ticket custody, the current claimant, a clear process table, branch and digest rereads prove the handoff; this does not attest hand edits. A `/loop` claim-next → spawn → record-attempt chain holds its checkout as `task:<pk>` in every phase, attests it at record-attempt, then schedules its next phase; any other record counts as hand work. Cancelling a factory task does not release a checkout with live processes; an agent-issued cancel leaves any stop decision to the owner.

**Session-end check.** Every session end sweeps all five states and names each item with the exact command that advances it. Nothing a session-end hook prints reaches anyone, so the report is kept for the next session that starts in the same checkout and delivered to it once, as context, at its start (a report older than two days is dropped). It runs unconditionally — which skills a session loaded says nothing about whether it stranded work — and it fails open, so a probe that cannot answer contributes nothing rather than breaking the session, and leaves the earlier report in place rather than clearing it. It lives in `hooks/scripts/session_end_work_check.py`; the delivery is `hooks/scripts/stranded_work_start.py`.

When a session starts with a stranded-work report from the one that ended before it, re-check each item (the state may have moved) and run the command it prints for each item still stranded.

## Skill Loading

Skill loading is fully explicit — there is no free-text scan of the prompt. Skills load via the runtime's native syntax (`/t3:code` in Claude Code), the phase mapping, ticket status, the transitive `requires:` dependency chain, and cwd/overlay context. The agent launcher resolves that selection before launching the runtime and injects the selected skill names through the runtime's native context channel; its command is in [references/factory-host-session.md](references/factory-host-session.md).

The `SkillLoadingPolicy` class resolves which skills to load from an explicit phase / ticket-status / cwd-overlay context and expands each root's `requires:` chain transitively.

**Loading this skill is the opt-in, per session.** Installing the plugin changes nothing in a Claude Code session: no hook denies, warns or injects context, no skill is suggested or demanded, no loop is armed and no worker started. Loading `/t3:interactive` turns the plugin on for this session only; Claude's hook writes `<session>.teatree-active` and every hook acts from the next event on. No other skill and no repository turns a session on, and the factory's own workers are on in their Agent-SDK lane without it (`hooks/CLAUDE.md`). Opting in mid-session replays nothing a session start delivers: the standing directives arrive on the first tool call after your next prompt, and a parked hand-off or stranded-work report waits for the next start of an opted-in session in that checkout. No teatree hook runs when the owner submits a prompt.

## Standing priorities

- One ticket is one MR, ideally one commit; no phases, no stack.
- This skill and the Claude plugin stay thin: the local harness reaches the factory through its MCP server, and a feature
  that needs more on the laptop is left out.

## Standing directives

Four standing rules are re-delivered to an engaged session on their own cadence: they were
written down and skipped anyway (context decay), so the repetition is automated.

| Slot | Cadence | Reaches | What it holds |
|---|---|---|---|
| `standing-golden-rule` | 300s | every attended session | PLAN → IMPLEMENT → COLD REVIEW, and the orchestrate-only boundary: never dispatch an implementing agent on unplanned work, and never implement it yourself. |
| `standing-hold-the-line` | 600s | every attended session | Refuse a gate bypass, whoever orders it, unless a recorded owner grant covers it. |
| `standing-todo-consolidate` | 1800s | every attended session | Reconcile and drain the open to-do list. |
| `standing-pr-board` | 600s | ONE attended session per host | The coordinating duty § "Unblock — review, merge, advance the board", delivered on a cadence. |

Every slot arrives as context on a turn that is already happening: all four when the
session starts, resumes, clears or compacts, and each again on the first tool call after
your prompt once its own cadence has passed. That comes to **0 self-woken turns**: nothing
wakes the session, and nothing asks it to register a `/loop` or a cron — teatree's worker
runs the loops. The board is one board per host: only the session that owns the host's
loop slot receives it. While the active preset masks the dispatch loop off, the two
slots that send the session to work are not delivered; the two work-free rules still arrive.

Directives are advisory: repeated prose, not a gate. The command that reads the live text and the switches that disable one are in [references/factory-host-session.md](references/factory-host-session.md).

## Reach a running factory agent

Handing input to a running factory task, and the mailbox peer a factory-host session joins, are factory-host steps in [references/factory-host-session.md](references/factory-host-session.md). A laptop has neither.

## Claude-only hook automation

A laptop session gets no hook ([a laptop runs only the plugin](../../docs/blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)), so these rules hold there as skill text. A factory home registers the hook set (`hooks/factory-hooks.json`, listed in `docs/plugins.md`) through its init role, the one route by which hooks reach a session; do NOT copy them into any other settings file by hand. Shared behavior must live in the skill or CLI seam, never rely silently on a Claude hook.

## Interactive vs Headless Output

The `{"summary":..., "files_modified":...}` JSON result block from `/t3:next` is consumed by the headless pipeline. In interactive sessions it is noise: show only the text summary.

## Platform

The factory is Linux only; macOS is supported for this skill alone. Its host scripts stay bash 3.2 and Python 3.9 compatible, with no GNU-only flags, and every such path must also work on Linux.

## Related Skills

This skill sits above the factory: it may load the skills below, and no other skill, agent definition, overlay setting or dispatch bundle names or loads it (`tests/conformance/test_interactive_is_the_top_layer.py`).

| Skill | When to load |
|-------|--------------|
| `/t3:dogfooding` | Validating a CLI, loop, or statusline change; or self-QA on the loop and statusline — find, file, and fix bugs in one session |

`/t3:wip` is deliberately absent: it is cross-cutting, so working a backlog does not by itself engage teatree.

`/t3:internals` is NOT in this table on purpose: it loads from the CHECKOUT, not from a mode. Its architecture and management-command rules apply on a teatree ticket and not on a customer ticket, so `SkillLoadingPolicy.detect_internals_skill` keys it on the worktree being a teatree checkout, which reaches a headless worker too.
