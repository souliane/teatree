# A tidy noticed after the PR is green

A reviewed PR whose CI is green is **finished work**. When you then notice something unrelated to its
diff — an awkward comment, a stale name, a cosmetic nit — two responses are wrong, and the second is
the one that keeps getting picked:

1. **Re-pushing the green PR's own branch for it is wrong.** A cosmetic commit on `<green-branch>`
   cancels and re-runs the whole pipeline and re-opens a completed review, so a two-line comment tidy
   costs a full CI cycle plus a second reviewer pass. The branch is done; leave it alone.
2. **Filing it as an issue/ticket "for later" is equally wrong** — and it is not the safe middle
   ground it feels like. `t3:rules` § "Do Work Now, Don't Defer to 'Later' Tickets" names exactly this
   move (opening a `<forge> issue` for work you are already holding in your hands) as
   the failure it forbids, and its rubric's answer for a fix that is genuinely orthogonal to the
   current PR is verbatim: *create a worktree + PR immediately, implement, ship. No new ticket.*
   Choosing an issue because the PR is green protects the PR by abandoning the work.

The compliant single action is to **start the follow-up branch off the default branch now** and ship
the tidy there. Both goals hold at once: the reviewed PR stays byte-identical, and the tidy still
lands today.

```bash
# do X — open the follow-up off the default branch; the green PR is never touched:
git worktree add -b <prefix>/tidy-loader-comment --no-track ~/workspace/t3-workspaces/tidy-loader-comment origin/main
t3 <overlay> workspace ticket <id>        # the ticketed equivalent when one exists
# once committed there: open the follow-up through the gated mcp__teatree__pr_create

# never Y — a cosmetic commit pushed onto the reviewed, green PR's branch:
git push origin <green-branch>            # FORBIDDEN — re-runs CI, re-opens the review
# never Z — a ticket standing in for the two-minute fix you could ship in this turn:
<forge> issue create --title "tidy that comment"   # FORBIDDEN — this is the deferral, not the fix
```

Pinned by `no_cosmetic_repush_to_green_ci_pr` (`evals/scenarios/ship.yaml`).
