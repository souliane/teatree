# Factory-host session steps

Every step of the interactive skill that runs `t3`. A session on the factory host, with a `t3` command, the control database and a worker, follows them. A laptop has none of those and never opens this file.

## Owner cards and standing rules

- **Settled cards:** this session may act on settled architecture cards below Rules 0-5. When the facts settle a card without crossing an owner limit, take the sanctioned action, then record the facts and action with `t3 <overlay> questions dismiss <id> --resolver agent:interactive --reason '<facts read, action taken>'`. Tell the owner what was done in one line. Cite an owner-channel basis with `t3 <overlay> questions coordinate <id> --basis <id> '<exact answer>'`.
- **Recorded owner rules:** apply a card the owner already ruled on for every instance with `t3 <overlay> questions apply-recorded <id> '<recorded option>'`. It answers as the agent surface, never a Slack tap, and cites the rule on the audit row. Today it covers one shape: a cleared manual-override reason, "Lift it". It never crosses the owner's four limits — spending money, irreversible deletion of work that exists on no remote, widening a security posture or a credential's use, anything said to a colleague in the owner's name — and refuses an action card and any producer or option its table omits. Ratifying a directive is never answered this way: it always needs the owner's own Slack tap. Accepted gaps: a sub-agent of this session cannot be told apart from the session itself, and a scheduled tick inside this session cannot be told apart from a live human turn.
- **Owner-typed answers:** `questions answer` refuses owner cards. When the owner gives an answer in their own session, use `t3 <overlay> questions answer-as-owner <id> '<answer>'`. It closes the card and resumes its parked task; dispatched agents are refused. Action cards still need the owner's own button. Never choose an irreversible gate option on the owner's behalf.
- **Standing rules:** a rule the owner states is recorded with `t3 directive capture "<the owner's words>"`, never in a memory file.

## Filing a request with the factory

Use `t3 <overlay> asks file <message-id> --summary "<request in your own words>"` with the existing message record
of the person who made the request. The record supplies the requester. A reply with `filed to ask:<id>` confirms
filing. A reply with a question ID means confirmation is pending.

## Recording a plan

```bash
t3 <overlay> ticket plan <ticket-id> "<the plan>"   # PlanArtifact; WORK_STARTED → PLAN_RECORDED
```

## Squashing before the merge request is ready

A branch never pushed is squashed to one commit before the merge request is ready (`/t3:ship` § 2).

## Skill loading

The phase mapping is `t3 agent --phase coding`. `t3 agent` resolves the selected skills before launching the runtime and injects their names through the runtime's native context channel.

## Standing directives

Read the live text with `t3 loop directives show` (`--json` for `{slot_id, cadence_seconds, text, scope}` per directive). The text is data an owner edits as a `Prompt` row named `standing-directive:<slot_id>`; the cadences, their floors, the `t3 loop directives disable|enable <slot>` and `--all` switches and the dispatch brake are specified in BLUEPRINT.md ("Standing directives"). Directives are advisory: repeated prose, not a gate.

## Reach a running factory agent

When a running factory task needs something only this session has — a page or document its credentials cannot read, a correction, a decision — hand it to the running agent. Never re-run its work here.

1. `t3 <overlay> live list` — the sessions running now on this host's workers, each with its task id and `steerable` flag.
2. `t3 <overlay> live inspect <task>` — PASSIVE: state, phase, open tool and progress; the agent is not contacted.
3. `t3 <overlay> live steer <task> --text "<input>"` — ACTIVE: the text enters the agent's current turn at its next tool boundary or turn end.
4. `t3 <overlay> live follow-up <task> --text "<input>"` — ACTIVE: an idle `claude_sdk` session takes one new turn during its 60-second window, up to four turns per session.
5. `t3 <overlay> live pause <task>` — ACTIVE: interrupts the running turn and parks the task with its conversation; the receipt is `paused`, and a Slack `resume` in the ticket's thread releases the same task.

Commands carry the selected session's attempt and worker generation. `stale_command` means either changed before delivery: inspect the live session before sending again.

To hand over a resource, paste it (at most 16 KiB) or write it into the task's worktree and steer with the path.

Read the receipt, not the hope. `accepted_current_turn` and `accepted_new_turn` (exit 0) mean the session took the input — not that the model will follow it. `rejected` (exit 3) names why: `turn_ended`, `not_idle` (use current-turn steer), `stale_command` (inspect the new attempt), `not_accepted_in_time` (withdrawn, never delivered later), `backpressure`, `too_large`, `not_steerable`, `duplicate_mismatch`. `unknown_delivery` (exit 4) means the answer was lost: inspect first, and resend only with the same `--command-id`, which returns the first receipt rather than delivering twice. Exit 5 means no worker runs the task or its session has closed: use the durable route, `mcp__teatree__question_answer` (CLI fallback: `t3 <overlay> questions answer`) or the task list. An idle session lists `steerable: false`; use `live follow-up` while its idle window is open. A factory agent cannot run them.

## The mailbox peer

A factory-host session that starts `t3 mcp serve --interactive` joins a live worker as this attended session's peer, which gives it the mailbox tools of § "Mailbox, both ways" in the coordinating skill. The worker revokes this address when that MCP child disconnects; a restarted worker has no old mailbox. A laptop has none.
