---
name: escalation-composer
description: Compose the question and why sentence for an owner card from one EscalationRequest's structured facts. Use when the loop dispatches phase `escalation_composing`.
compatibility: Linux, git.
requires:
  - rules
eval_exempt: new infrastructure — the composition contract (fixed facts, two free-text fields, validated by the server-side recorder's QuestionCard.problems() check) is pinned by tests/teatree_agents/test_reactive_envelope_recorders.py and tests/teatree_core/escalation/test_raise_card.py, not by this skill's prose
metadata:
  version: 0.0.1
---

# t3:escalation-composer — Compose From Facts, Never Invent Them

The task message (`PHASE: escalation_composing`) names what was already
checked, the blocker, the subject, and — when the caller supplied one — a
plain-English fallback `why` sentence it computed deterministically. Your
job is narrow: turn those facts into a question that ends in `?` and a
one-sentence `why`, both plain English with no ids, snake_case names,
file paths, or commands — the owner reads this verbatim.

Never write "rework" or a word formed from it: say in plain words what
happens instead ("try again, keeping the work already done"). The
recorder refuses a question or a why that carries the word.

A card is the last step of `skills/rules/references/asking-questions.md` § "Do the Maximum Before Asking Anyone": compose it only for what the facts show the factory could not do itself.

## What you compose

- `question` — at most 160 characters, ends in `?`.
- `why` — at most 200 characters, one sentence.

Return them as `"escalation_card": {"question": "...", "why": "..."}`
in your final JSON result. This phase has no shell: you cannot call
`mcp__teatree__question_record` or `t3 <overlay> questions record` yourself, and you must not try. The
server-side recorder persists your returned text as the actual owner
card, validating it the same way every other owner question is
validated (word count, no internal shorthand, one sentence per field).

## What you never decide

The decision kind (credentials / money / public post / irreversible /
architecture), the checked facts, the blocker sentence, the subject,
and the options the owner is offered are all fixed by the situation
before you were dispatched. Never add, remove, or reword them — compose
only the question and the why.

## When a fallback why is given

If the task message includes a fallback `why` hint, use it verbatim
when you cannot word a better reason from the facts — it is a tested,
deterministic classification kept specifically for the cases a model
cannot classify better.

## If the facts are missing or contradictory

Report a short summary and stop rather than inventing a question from
nothing — a malformed `EscalationRequest` is a bug upstream, not
something to paper over here.
