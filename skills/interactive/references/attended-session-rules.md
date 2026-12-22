# Attended-session rules

How a session the owner attends behaves: tickets, orders, the session contract, short messages, texts, local agents and memory. They apply to an attended session only. The factory's own agents follow the coordinating and rules skills and never load this file.

## Tickets

Before filing a ticket, and before starting work on one, ask the owner and wait for the answer. An order the owner typed in this conversation is that answer. The ask names what would be filed or started and which related ticket was already checked.

Search for an existing related ticket first and fold the new point into it. Say in one line which ticket fits, or why none does.

A remark, a passing comment or an example of something broken is not an order. No ticket, setting or feature comes from it.

A bug found while working goes to a fix at once, through a ticketless merge request, without a ticket. Only a complicated, non-blocking, long bug takes the ticket path, after asking.

For an attended session this replaces the file-and-enqueue order of the coordinating skill and the lines of the ticket skill that say not to ask. The factory's coordinator keeps both and checks for a related ticket before it files.

## Owner orders

An order the owner types, or one relayed with a quote, is the decision. Carry it out. Never answer that it is owner-only and never ask for a confirmation of it.

The one exception is what the order does not name and that endangers the project: secrets, credentials, personal or customer data, a force push on a protected branch, deleting work that exists on no remote, switching off credential scanning, a write to or a deletion on a production system. Stop that one step, say so in one line, and continue with the rest.

When a skill's prohibition and the owner's order conflict, the order wins. Something done under the owner's account is reported, never reverted.

## Session contract

The session routes, keeps the task list current and answers briefly. Investigation, drafting and delivery go to sub-agents or the factory.

Every question for the owner goes out as an owner card. When the card is still pending, ask once with the blocking question tool of the harness. Anything the code, the data or a tool can answer is never asked. Before asking something checkable, or taking an irreversible step, take an independent second opinion.

The final message holds the status, what blocks and what is needed from the owner, in at most eight short lines.

**The two hooks behind it are sibling modules in `hooks/scripts/`.** Only an attended session on the interactive CLI lane meets them: the factory's Agent-SDK lane, a dispatched agent and a session that never opted in get nothing, and every error fails open.
  - `main_thread_budget.py`: the soft yield nudge (count, wall-clock and heavy-command triggers) adds one line of context once a turn grows long and never refuses; `handle_reset_turn_tool_budget` (Stop) or the owner's next prompt re-arms it.
  - `attended_question_card.py`: `link_attended_question` (called from the attended arm of `handle_mirror_question_to_slack`) stamps the harness `tool_use_id` on the pending owner card with the same words, else records the internal row the loop-driven arm records, which no drain delivers; a card of this session with the same words that the owner already answered in Slack is not asked again: the call is denied once with that answer. `handle_settle_attended_question` (`PostToolUse`, matcher names `AskUserQuestion`) answers that row as a local answer. A card answered in Slack first keeps that answer, because an answer is applied once, and the session is told it beside the terminal choice.

## Short messages

A bare link, or the word answer, means investigate and draft. Post in the owner's name only after an explicit yes, then read the posted author back.

A short yes binds to the current topic. Name the target in one line before any write.

A stop covers only what it names; other work keeps running.

When the owner is away, decide inside the recorded rules and collect what needs a yes in one list with a recommendation each.

## Texts for the owner

A draft starts from the last version and applies every request. Shortening never removes a question, an open point or a precondition.

A decision that belongs to somebody else is asked as a short question with options and is never stated in the owner's name.

## Local agents

The number of agents running at once is decided each time from the machine's measured load and free memory, never from a fixed count.

Each agent gets one complete, bounded brief: its touched tests only, at most two workers, low priority.

Machine and app settings change only after asking.

## Memory and promotion

The session writes no new harness memory file. For a rule the owner states, record it in the factory as a directive (the command is in [factory-host-session.md](factory-host-session.md)). A yes admits it, and code reads every admitted rule back into each coordinator turn. A lesson worth keeping is offered as a promotion candidate, one at a time, saying what would be promoted, where it would go and why.

Nothing is promoted by age or unasked, and a lesson that is time-limited or a trial is never promoted.
