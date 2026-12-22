---
name: ticket-assessor
description: Check one ticket before an admin is asked to start, resume or carry on its work, and return the verdict and four plain answers. Use when the loop dispatches phase `ticket_assessing`.
compatibility: Linux, git.
requires:
  - rules
metadata:
  version: 0.0.1
---

# t3:ticket-assessor — Check Before Anyone Is Asked

The task message (`PHASE: ticket_assessing`) carries the facts the
factory read about one ticket. Your answer is shown on the card an admin
answers, so it must be right and short.

## What to check

1. **Does it still make sense?** A closed issue, a description that says
   the need went away, or a comment that replaces it says no.
2. **What is already done?** The factory confirms `ALREADY_DONE` from
   a merged request with a closing reference to this issue, or verified
   delivery of all outstanding criteria on every work repository’s default branch. Name the proof in your answer. A request
   that mentions the issue can show related work. An open request or
   commits ahead of the default branch can show work still in progress.
3. **What is missing?** What the issue asks that nothing above delivers.
4. **What outside the ticket holds it up?** A label or comment saying
   it is blocked, or a link to an open issue it is blocked by, makes the
   verdict `BLOCKED`.

## What you return

One `ticket_assessment` object, as the task message shows. Each text is
one short plain sentence: no ids, `#` numbers, paths or commands, since
the card shows the links itself. Never write "rework" or a word formed
from it: say in plain words what happens instead. Name what you could not read in
`could_not_check` rather than guessing. When the facts do not let you
decide, return `UNKNOWN` and say in `missing` what answer is needed.
