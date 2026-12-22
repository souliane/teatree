---
name: directive
description: Submit a plain-English directive about how teatree itself should behave — asked once whether it is for always or just this once, then on an always answer interpreted into a typed mechanism sketch and implemented through the gated pipeline. Use when the user says "/t3:directive ...", "directive:", "from now on teatree should...", "teatree must always/never...", or asks to change teatree's own behavior in natural language.
compatibility: Linux
requires:
  - rules
metadata:
  version: 0.0.1
---

# Directive — Capture a Plain-English Self-Modification Request

`/t3:directive <plain English>` is the session's door into teatree's self-modification
loop; an admin's chat message the coordinator reads as a standing rule is the other door.
Both record the words **verbatim** with `t3 directive capture` and ask ONE question before
anything is interpreted or done: always and to the current work, always for new work, or
just this once. Everything after an always answer (interpret into a typed mechanism
sketch, implement through the gates) runs headless on the directive loop and is out of
this skill's scope.

Capture is **always live**, even while the directive loop is dark: the row and its
question are recorded regardless of loop state. Only the downstream processing waits.

## The one action

```bash
t3 directive capture "<verbatim directive text>" [--scope <overlay>]
```

1. **Treat `$ARGUMENTS` as the VERBATIM directive text.** The ledger stores the
   user's own words (`raw_text` verbatim is a model invariant) — never paraphrase,
   summarize, or "clean up" the text before capture. Pass it through unchanged.
2. **Empty args → one-line refusal.** If there is no directive text, respond in one
   line asking for it (e.g. `Give me the directive text — what should teatree do?`)
   and run no command.
3. **Scope defaults to global.** Pass `--scope <overlay>` ONLY when the user names an
   overlay or the text unambiguously targets one; when in doubt, capture global.
4. **Ask the printed question once, in the session.** The command prints
   `captured directive #<id> (state=captured); question #<qid> asks whether it is for always or just this once.`
   Ask the owner that question with ONE `AskUserQuestion` whose options are the card's
   labels verbatim: `Always, and to the current work`, `Always, for new work`,
   `Just this once`. Put anything about the words that is unclear for applying them now
   into the same question.
5. **Record the owner's answer on the card**, never from a dispatched agent: the
   `mcp__teatree__question_answer` tool from their own signed-in session, or by hand
   `t3 <overlay> questions answer-as-owner <qid> "<chosen label>"` (add
   `--owner-words "<their words>"` when the owner typed their own). If they answer on Slack first,
   that answer stands.
6. **Apply it to the current work** yourself when the owner chose `Just this once` or
   `Always, and to the current work`. `Just this once` records no rule: the row closes
   with that reason.

## Set expectations (≤3 lines, after the owner's answer)

- On an always answer the loop interprets the words headless and admits them on that
  same answer; no second question follows, only clarifications the words need.
- Only the owner decides: a Slack reply, or their own session through
  `mcp__teatree__question_answer` or `questions answer-as-owner`. An answer from a
  headless agent decides nothing and is asked again.
- A clarification question that is dismissed, or the question the owner dismisses or
  the age ceiling retires unanswered, ends that directive; the question another
  automated sweep closed is asked again. An ignored mechanism ticket ends its
  implementation attempt.

If the directive loop is dark (its `Loop` row disabled — visible as a `SKIP` in the
loop's tick), still capture and record the owner's answer, and add ONE line: interpretation waits
in the ledger until the loop is enabled.

## HARD boundaries

This skill NEVER:

- interprets the directive or writes a mechanism sketch,
- answers the question for the owner (maker≠checker),
- runs `t3 directive tick` (the worker's off-live-tick driver chain advances the FSM, not you).

## Read-backs (on request)

```bash
t3 directive status <id>   # one directive's state, sketch, and the owner's answer
t3 directive list          # recent ledger (id, state, scope, text)
t3 directive history       # recent ledger with decisions
```
