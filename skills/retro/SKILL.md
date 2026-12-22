---
name: retro
description: Record at most five lessons from this session on the dream ledger. Use when the owner or the coordinator asks for a retro or a retrospective, never on your own initiative.
requires:
  - rules
compatibility: Linux, any project with teatree skills.
metadata:
  version: 0.0.1
---

# Retro — at most five lessons on the dream ledger

Retro runs only when the owner or the coordinator asks for it. It is how an attended session's lessons reach the factory, because the factory never reads that session by itself. A sub-agent or a headless run never starts it.

## Steps

1. List at most five lessons from this session. Each has a rule, a citation of the mistake that carries its cost, and a destination under `skills/`, `src/teatree/`, `scripts/` or `BLUEPRINT.md`. Every waste is recorded with its cost before it becomes a fix.
2. Dry-run each lesson with `t3 <overlay> retro finding --rule "<rule>" --citation "<citation>" --destination "<destination>" --dry-run`. Skip a lesson that comes back `withheld`, and skip one already folded into an open ticket.
3. Run the same command without `--dry-run` for each remaining lesson. The ledger dedupes on the rule's text, so a lesson already queued is not queued twice.
4. Print each rule, its destination, and whether it came back `queued` or `withheld`.

## What retro never does

Retro never files a ticket, never writes a memory file, never edits a skill and never commits. If the owner answers "fix them", that is normal ticket work in one merge request.
