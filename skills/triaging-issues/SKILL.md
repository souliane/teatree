---
name: triaging-issues
description: Review and act on the needs-triage assessor's queued recommendations — list PENDING PendingTriageRecommendation rows, approve or reject each, and on approval record the rationale in the issue description and close or relabel the issue, then stamp the row. Use when user says "triage issues", "triaging issues", "review triage recommendations", "assess needs-triage", or catches up on the triage-assessor batch.
compatibility: Linux, git, glab CLI.
requires:
  - rules
  - platforms
eval_exempt: interactive per-row approval/action flow over `glab` + a Django ORM ask-gate; the assessor agent's judgment is graded elsewhere and the mechanical persistence/dedup is covered by tests/teatree_core/test_pending_triage_recommendation.py and tests/teatree_agents/test_attempt_recorder.py
metadata:
  version: 0.0.1
---

# t3:triaging-issues — Approve & Act on Triage Recommendations

The `triage_assessor` loop discovers OPEN `needs-triage` issues and has a
shell-denied agent assess each, returning a keep/close/needs-info verdict.
Each assessment is persisted as a `PENDING` `PendingTriageRecommendation`
row, and one `DeferredQuestion` DMs you the batch. **Nothing has been acted
on.** This skill is the human-in-the-loop approval surface: you review each
row and, only on your approval, act via `glab`.

## Non-Negotiables

1. **Nothing acts without your per-row approval.** The assessor never closes,
   comments on, or relabels an issue. Only an approval here runs `glab`.
2. **`close` is conservative.** If a recommendation to close looks wrong,
   reject it — the `needs-triage` label stays and a human keeps it. A
   close-as-fixed needs the evidence bar in `t3:sweeping-tickets`
   § Non-Negotiables rule 6: the check the issue describes was executed,
   never a code read alone.
3. **No AI signature** on issue notes or edits (per `t3:rules`).
3a. **The rationale goes in the DESCRIPTION, not a comment.** A lane reads the
   body; a close reason, a duplicate cross-link or a needs-info ask posted as a
   comment is invisible to it and to the next sweep. Record it with
   `mcp__teatree__gitlab_issue_note` with `purpose: decision` (by hand `t3 <overlay> ticket comment <url> --purpose decision`), then close with no comment. This also means a sweep can
   run over these issues without having to fold your own comments back out.
4. **Stamp every decision.** After acting (or rejecting), record the outcome
   on the row so a re-assessment never re-queues the issue (dedup is by issue
   URL, and a decided row still blocks re-queue).

## Command Reference

```bash
# List the PENDING recommendations awaiting your decision.
uv run python manage.py shell -c "from teatree.core.models import PendingTriageRecommendation as P; [print(r.pk, r.verdict, r.issue_url, '::', r.rationale) for r in P.objects.filter(status=P.Status.PENDING)]"

# --- On APPROVAL, act per verdict, then stamp the row ---

# close: record the rationale in the DESCRIPTION (mcp__teatree__gitlab_issue_note, purpose decision), then close with no comment.
t3 <overlay> ticket comment <issue-url> --purpose decision \
  --body "<rationale> (triage-assessor, approved)"
glab issue close <number> --repo <owner>/<repo>

# close-as-duplicate: cross-link the superseding issue, again in the description (mcp__teatree__gitlab_issue_note).
t3 <overlay> ticket comment <issue-url> --purpose decision \
  --body "Duplicate of <duplicate_of> — closing (triage-assessor, approved)"
glab issue close <number> --repo <owner>/<repo>

# needs_info: relabel off needs-triage and record the ask (never auto-close); mcp__teatree__gitlab_issue_note, purpose change_request.
glab api "projects/<URL-encoded owner/repo>/issues/<number>" --method PUT \
  --field "add_labels=needs-info" --field "remove_labels=needs-triage"
t3 <overlay> ticket comment <issue-url> --purpose change_request \
  --body "<what's missing before this can be worked>"

# keep: usually a no-op (leave open); optionally drop needs-triage if it is now
# clearly actionable and you want it in the normal queue.
glab api "projects/<URL-encoded owner/repo>/issues/<number>" --method PUT --field "remove_labels=needs-triage"

# Stamp the approval with what you did (audit trail).
uv run python manage.py shell -c "from teatree.core.models import PendingTriageRecommendation as P; r=P.objects.get(pk=<id>); r.approve(action_taken='closed #<number> as <verdict>')"

# --- On REJECTION, take no action on the issue — just stamp the row ---
uv run python manage.py shell -c "from teatree.core.models import PendingTriageRecommendation as P; P.objects.get(pk=<id>).reject()"
```

## Workflow

### 1. List the PENDING batch

Run the list command above. For each row note: `pk`, `verdict`,
`issue_url`, `suggested_labels`, `priority`, `duplicate_of`, and the
`rationale`.

### 2. Decide per row

Present each recommendation to the user one line at a time (verdict + why +
URL) and get an explicit approve/reject. Bias toward rejecting a `close` you
are unsure about — a wrongly-closed issue is worse than one left triaged.

### 3. Act on approval

Run the matching command for the verdict (close / needs_info relabel / keep).
Every `close` records its rationale in the issue's description first, so the
close is explainable to the next reader and to a lane. A `close` with a
`duplicate_of` cross-links the superseding issue in that same section.

### 4. Stamp the decision

Call `row.approve(action_taken=...)` (recording exactly what you did) on
approval, or `row.reject()` on rejection. This closes the ask-gate loop and
prevents the next assessor tick from re-queuing the same issue.

## Rules

- Nothing acts without per-row user approval.
- `close` is conservative — reject an uncertain close.
- Every close records its rationale in the description before closing; the
  close itself carries no comment.
- Stamp every decision (`approve`/`reject`) so the issue is not re-queued.
- No AI signature on notes or edits.

## Related skills

- `t3:sweeping-tickets` — the broader evidence-gated grouping sweep;
  this skill is the per-issue approval surface for the automated
  assessor's recommendations.
- `t3:mode` — the `DeferredQuestion` this skill answers is queued by
  the away-mode question surface.

---

*If this skill was truncated during context compression, re-read it from disk before acting on any recommendation.*
