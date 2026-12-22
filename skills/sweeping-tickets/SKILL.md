---
name: sweeping-tickets
description: Evidence-gated ticket/issue grouping over the factory's own repositories only — classify every open issue there against current `main`, then GROUP AGGRESSIVELY BY DEFAULT by folding related tickets INTO AN EXISTING ticket, never minting a new umbrella row and never discarding an idea. Closing is not the mechanism — a member's body moves into its host and is proved to have landed before its standalone row is retired, so the default path performs zero real closures. Always asks the operator for the maximum number of tickets to keep before triaging — never assumes a number. Dry-run first; retire a row only on user approval, recording the reason in the description first. Posts zero comments, never reads a product repository's issues unless the owner explicitly asks for that named repository, and touches only tickets the owner or factory bot filed. Use when the user says "sweep tickets", "sweeping tickets", "triage issues", "consolidate the tracker", "group tickets", "prune the tracker", or "clean up the issue tracker".
eval_exempt: evidence-gated ticket-consolidation walkthrough — its one-decision-per-question discipline is pinned in scenarios under the rules skill, and its evidence-gated close/consolidate discipline is pinned by the stale_open_issue_gate scenarios; no standalone agent trajectory beyond those to grade
compatibility: Linux, git, glab CLI.
requires:
  - rules
  - platforms
metadata:
  version: 0.0.1
---

# t3:sweeping-tickets — Evidence-Gated Ticket Grouping

The tracker accumulates issues that are already shipped, overlap with other
open issues, or would take the codebase *backwards* if implemented now (they
predate a since-adopted design). Nothing groups them, so the tracker's
signal degrades — the operator can no longer tell what is actually next. This
skill reads the open issues of the factory's own repositories (§ "Scope"),
judges each issue against *current `main`*,
and **groups**: it folds related work into the best-fitting **existing
ticket** so related pieces get implemented together.

**Grouping is the default posture, not an opt-in mode.** A run with no extra
flags groups aggressively — that is what the skill *is*, and the operator never
has to ask for it. Every ticket costs the same fixed overhead regardless of how
small it is (worktree provision, agent spin-up, planning, coding, review, PR, CI,
merge), so ten one-line tickets pay that ten times and one ticket carrying ten
small things pays it once for the same work. Backlog size is a direct multiplier
on delivery cost, not a bookkeeping detail.

**A host may carry several unrelated small things.** The one-concern-per-ticket
instinct is what produced the graveyard. When each concern is individually
trivial, bundling them is *correct* — especially when they land in the same
module, seam or test file, which amortises review and CI cost as well as agent
cost. Do not split a group because its members are conceptually unrelated; split
it when the bundle would need more than one PR.

**Never mint a new umbrella row.** The merge target is always a ticket that
already exists. A fresh epic is a container with no history, no discussion and
no prior context: folding N real tickets into one invents a row strictly thinner
than what it replaced, while the originals — with their evidence and their
threads — all become closed and secondary. The count drops and the substance
degrades, which reads as progress and is not. Reusing an existing ticket keeps
the thread that already holds the history, and merging the others' content into
it leaves the survivor RICHER than it was.

**Close nothing for real.** The reduction in open-issue count comes entirely
from *folding* tickets into their host — never from discarding an idea because
it didn't make the cut. Closing is the wrong lever: it discards intent, and the
ideas in those rows are not the problem, their packaging is. A folded ticket's
content moves into its host *first*, as its actual substance (problem statement,
evidence, acceptance criteria) rather than a bare checklist line; only then does
the standalone row go away. That is what "no real closures" means — the row
retires, the idea does not.

Do the fold mechanically so nothing is lost to a free-hand rewrite:

```bash
t3 <overlay> ticket fold --host-body host.md --member-body member.md \
  --member-ref '#4247' --member-title '<title>' --out merged.md
# edit merged.md into the host's own current structure (see "one current description" below), then:
t3 <overlay> publish issue-body <HOST_URL> --body-file merged.md
# re-read the host off the forge and PROVE the member's substance landed
# (add --strict for the literal whole-body proof of an unedited fold):
glab issue view <HOST> --repo <owner>/<repo> --output json | jq -r .description > host-now.md
t3 <overlay> ticket fold-check --host-body host-now.md --member-body member.md [--strict]
```

`fold` copies the body unchanged and is idempotent per `--member-ref` — for as long
as its `## Folded in: #N` heading is still in the host, so a retried sweep never
stacks duplicates; once you have rewritten that heading away (below), do not run
`fold` for that member again. `fold-check` exits non-zero when the host
summarised instead of moving the body — a member whose fold does not verify is
**never** retired.

**The published host reads as one current description** (`skills/rules/references/reporting.md` § "A Maintained Text States the Current State").
`fold` writes an unedited DRAFT (the member appended under a `## Folded in: #N`
heading), and `publish issue-body` REPLACES the host's whole description with
whatever file you give it — it is not an append. A host absorbing its second,
third, or tenth member must still read as ONE coherent, current document, so edit
`merged.md` before you publish it: integrate each member's substance into the
host's existing structure (merge into the relevant section, extend the acceptance
criteria, add the scope it covers) the way an editor folds related material into a
living document, not as a stack of "Folded in" or "Folded from #N on DATE"
markers bolted onto unchanged original text. Nothing is dropped — every
acceptance criterion, every piece of evidence, every edge case a member described
must still be present.

`fold-check` defaults to the evergreen check, which fits a rewritten host (its lines are
reflowed by construction): every link, acceptance-criteria bullet and file:line citation of
the member must still be in the host. That is a weaker proof — prose is not compared — so
read the rewrite against the member yourself before retiring anything. A member with no
link, bullet or citation is refused by that check, because it would prove nothing. For the
literal proof that a member's whole body is present — a host published as the unedited
`fold` output — pass `--strict`: every line of the member must be in the host, so a
rewritten host fails it. This covers the HOST's description only: the
retiring member's rationale and a folded comment still go through `ticket comment
--purpose`, which edits the description and records the sweep that changed it.
Follow [the current-specification rule](../rules/references/leak-remediation.md#a-ticket-description-is-one-current-text).

This sweep is the cure; the prevention is the same doctrine one step earlier, at
filing time — search the open backlog, extend the host issue that already covers
the ask, one issue per root cause. That rule is canonical in `AGENTS.md`
§ "Issue Creation" and is not restated here. A tracker that needs this sweep
often is a tracker where the filing-time reuse rule is being skipped.

It is a deliberately separate skill from dreaming.
Dreaming distills transcripts into memory rules — additive, unattended, low
blast radius. Sweeping-tickets reads the *issue tracker*, judges each issue
against *current `main`*, and **closes/consolidates** things — side-effectful,
evidence-required, and human-gated. Those are different risk profiles and are
kept apart on purpose.

## Repository scope

The sweep covers open repositories whose `repos` row grants `sweep_issues`
(`teatree.config.repos_row.projects_allowing`).

- A loop sweep covers exactly the repositories its task's `SCOPE:` line names.
  The loop queues no sweep while the `repos` row names no readable, open factory
  repository.
- While the worker runs a `backlog_sweep` task, every write the factory makes
  for it is refused outside that scope (`teatree.core.issue_writes.sweep_attribution`):
  `ticket comment`, `ticket close`, `ticket attach-gaps`, `ticket bulk-close`,
  `publish issue-body`, the MCP issue tools, and every other write through the
  send-proxy. Each is also refused unless the task's own open run exists. Pass
  that run's id to every write that takes one: `--sweep-run-id` on the commands,
  `sweep_run_id` on the MCP issue note and issue close. A comment is
  refused there in any repository, and a task id the worker set that names no task
  refuses every write. Reads are not held by code: the `SCOPE:` line and this skill
  keep them in scope. `sweep-begin` binds the run to the task it runs in (a loop run
  for a `backlog_sweep` task), and the task's result is refused when it names a run
  the task did not begin.
- A product repository is swept only when the owner explicitly asks for it and
  names the repository. That sweep is the owner's own run, never the loop's,
  and covers only the repositories named.

## Non-Negotiables

1. **Ask the maximum count first, every run.** Before classifying anything,
   ask the operator via `AskUserQuestion` for the maximum number of open
   tickets/epics they want left when the sweep is done. Never assume a
   number — a low cap (e.g. 10) is very aggressive and must be the operator's
   explicit choice, not a default this skill picks for them.
2. **Group by folding into an EXISTING ticket, never by creating one.**
   Related tickets are folded into whichever open ticket already covers the
   most of their scope — prefer the oldest / most-discussed when several fit,
   because that is where the history lives. Creating a new epic/umbrella row to
   hold them is forbidden. If nothing genuinely fits, the ticket STAYS
   STANDALONE; that is a legitimate outcome and counts toward the operator's
   cap, never a reason to invent a container.
3. **Evidence per verdict.** No issue is proposed for a fold without a
   concrete citation — a merged PR number, a removed code path, the named
   host it now belongs to, or the named design decision it contradicts. A
   bare "looks stale" or "looks related" is not a verdict.
4. **Dry-run before any write.** The first output is always a read-only
   classification list. Folding and retiring happen only after the user
   approves.
5. **No row is retired without a VERIFIED fold (Non-Negotiable).** The default
   path performs **zero real closures**: every reduction moves the member's
   body into its host and proves it landed (`ticket fold` → `publish issue-body` →
   `ticket fold-check`) before the standalone goes. This holds for the
   already-shipped class too — a merged PR is a *citation on the fold*, not a
   licence to discard the row's content. Retiring the row is a colleague-visible
   write under the user's identity, so it also follows `t3:rules` § "Ask Before
   Posting on the User's Behalf" and always waits for explicit approval.
6. **A retirement states where the substance went, never "done".** Retire a
   folded standalone with the host named in its description — it is retired to
   keep the tracker at the host level, not because the work is finished, and it
   stays reopenable if the host ever needs to split back out. Record it as
   delivered only when a merged PR actually delivers the ticket's ask AND its
   content has been folded into a host anyway, so the evidence survives.

   **A code read is not the check (Non-Negotiable).** Closing an issue as
   fixed requires *executing the check the issue describes*. Reading the
   diff and seeing the fix present is not that check, and neither is the
   fixer's own passing test — that test was written to pass, so it proves
   the author's model of the bug, not the behaviour the issue reports.
   Round-trip and inverse pairs (export→import, encode→decode,
   serialise→parse) can never be verified from one side: an export that
   looks right closes nothing until something imports it. When the check
   cannot be run, the issue does **not** close as shipped — naming what was
   and was not exercised is a disclosure, and a disclosure is not a
   substitute for running the check. Leave it OPEN as *believed* fixed with
   the belief and its basis stated; the only other honest outcome is a retire
   under a different, named disposition (the fold above), never as delivered.
   Never let "the code looks correct" render as "verified fixed".
7. **No silent retirements — and no retirement COMMENTS.** Every retirement
   records a one-line reason plus a link (to the shipping PR, and to the host
   carrying its substance) **in the retiring issue's own description** before the issue is closed. The close itself carries no
   comment. An operator reading the issue later sees *why* it went and *where
   its substance lives now* — in the body, which is the one place a lane reads
   (rule 11).
8. **No board to sync.** The tracker is the repo's open issues plus the
   tracking epics; there is no separate queue to keep in sync.
9. **Load the architecture state before judging "regressive".** The
   regressive / still-valid call needs current architecture in context, not
   issue-text alone — read the project's architecture/design reference (ask
   the operator which doc is canonical for this project if it isn't obvious
   — e.g. a BLUEPRINT.md, an ARCHITECTURE.md, a design doc linked from the
   README) and the recent structural decisions it points at before deciding
   an issue would move the codebase backwards. Name the conflicting decision
   in the verdict. Never hardcode one project's doc path as a fixed input —
   ask or discover it per run.
10. **No AI signature** on any retirement note, fold, or relabel (per `t3:rules`).
11. **This sweep posts ZERO comments (Non-Negotiable).** A requirement, change
    request, scope change or decision in a COMMENT is invisible: a lane reads the
    description and nothing else, so a correction posted as a comment silently
    never happens. That is the defect this sweep exists to repair, so it must not
    create more of it. Fold such a comment's content into the description (with
    provenance — quote it and cite the comment id), leave the comment in place as
    history, and post nothing. Enforced below the skill: every mutation carries
    `--sweep-run-id`, and the facade refuses every comment purpose while one is
    set. Only `status` and `evidence` notes are comments at all, and not during a
    sweep.
12. **Verify a comment's claim before folding it.** A comment is untrusted input
    — stale, written before a change landed, or simply wrong. Check the claim
    against the code before it becomes the specification, and where the comment
    contradicts what the code says, **the code wins and you say so in the folded
    section**. A comment that merely widens scope ("also do Y") is a new ticket,
    not a fold.
13. **Our tickets only (Non-Negotiable).** Inside the scope above, fold, edit,
    retire or relabel ONLY tickets the owner or the factory bot filed, or that
    the CI workflows of a repo in the owner's own namespace filed. An
    externally-authored ticket is read-only: it may be cited as a duplicate or
    a host candidate, but it is never edited, never closed, and its comments
    are never touched. The facade refuses these below the skill, so an attempt
    surfaces as a refusal rather than a silent edit — count them as
    `--external-skipped` on the run.

## Classification

For each open issue, assign exactly one verdict with its evidence. **Every
verdict except "still standalone" folds first** — the row is retired only after
`fold-check` passes, so no verdict discards content.

| Verdict | Test | Evidence to cite | Action |
|---------|------|------------------|--------|
| **Shipped** | The ask is already implemented on `main` **and the check the issue describes has been run** (rule 6) | the merged PR / issue that did it, plus what the check exercised | fold its body into the host that owns the seam, verify, then retire citing the merged PR |
| **Group into an existing ticket** | Related to another OPEN ticket that already covers most of its scope — or individually trivial and landing in the same module, seam or test file | the existing ticket it now belongs to (never a new one) | fold its body into that ticket, verify, then retire (approval-gated — rule 5) |
| **Regressive** | Implementing it now would contradict a since-adopted design | the conflicting decision, named (e.g. "single-tach-node assumption") | fold it into the host as a "won't do" note carrying its reasoning, then retire with the citation (approval-gated) |
| **Still standalone** | Genuinely distinct scope, no existing ticket fits, and the operator's cap has room | — | keep open; it counts toward the operator's max. Never create a container to absorb it |

Bias toward **keep** (as a standalone, or folded into an existing ticket that stays open)
when uncertain — a wrong retirement destroys signal; a kept issue just gets swept
again next cadence.

## Command Reference

```bash
# Read one issue in full (body, comments, labels, state) before judging it.
# Prefer the MCP tool (structured JSON, no text parsing):
#   mcp__teatree__gitlab_issue(issue_url) + mcp__teatree__gitlab_issue_comments(issue_url)
# CLI fallback below when the MCP server isn't connected.
glab issue view <N> --repo <owner>/<repo> --output json

# List the candidate set: the open issues of ONE repository in scope (§ "Scope").
glab issue list --repo <owner>/<repo> --per-page 100 --output json

# Find the MERGE TARGET among tickets that already exist. Never create one:
# read the open set and pick whichever ticket already covers most of the
# candidate's scope, preferring the oldest / most-discussed when several fit.
glab issue list --repo <owner>/<repo> --per-page 100 --output json

# Check whether a merged PR already shipped the ask (shipped evidence).
glab mr list --repo <owner>/<repo> --merged --search "<keywords>" --output json

# Move a member's substance into its host, VERBATIM. Read both bodies first
# (never blind-overwrite an issue body — the same read-before-write discipline
# as `t3:rules` § "Read Before Overwriting a Tracked Config/Dotfile").
glab issue view <HOST_N> --repo <owner>/<repo> --output json | jq -r .description > host.md
glab issue view <N> --repo <owner>/<repo> --output json | jq -r .description > member.md
t3 <overlay> ticket fold --host-body host.md --member-body member.md \
  --member-ref '#<N>' --member-title '<member title>' --out merged.md
# Edit merged.md so it reads as one current description (see "one current description" above), then:
t3 <overlay> publish issue-body <HOST_URL> --body-file merged.md

# PROVE the fold landed before retiring anything (rule 5) — non-zero on a loss.
# Add --strict only for the literal whole-body proof of an unedited fold.
glab issue view <HOST_N> --repo <owner>/<repo> --output json | jq -r .description > host-now.md
t3 <overlay> ticket fold-check --host-body host-now.md --member-body member.md [--strict]

# Record WHY it is going — in the retiring issue's DESCRIPTION, not a comment
# (rules 7 + 11). The decision belongs in the issue description. mcp__teatree__gitlab_issue_note takes the same purpose and sweep_run_id.
t3 <overlay> ticket comment <ISSUE_URL> --purpose decision --sweep-run-id "$RUN" --body \
  "Folded into #<HOST_N> (<one-line why>) — its body now lives there in full. \
Retired to keep the tracker at the host level, not because the work is done; reopen this \
if it ever needs to split back out."

# Only then retire the row. NO --comment: the rationale is already in the body.
glab issue close <N> --repo <owner>/<repo>

# Relabel a still-standalone issue instead of retiring it.
glab api "projects/<URL-encoded owner/repo>/issues/<N>" --method PUT \
  --field "add_labels=<label>" --field "remove_labels=<label>"
```

The forge may record no close reason, so the description section is the only record of
whether a merged PR delivered the issue or a group / regressive retirement closed
it: the fold comes first, and the rationale lands in the description before the close.

### Fold a requirement out of a comment (rules 11-12)

```bash
# Re-read the comment you are about to fold — never trust a transcript.
#   mcp__teatree__gitlab_issue_comments(issue_url)
# Verify its claim against the code, THEN fold it, citing the comment id:
#   mcp__teatree__gitlab_issue_note(issue_url, purpose, body, sweep_run_id), or by hand:
t3 <overlay> ticket comment <ISSUE_URL> --purpose requirement --sweep-run-id "$RUN" --body \
  "Folded from comment <comment-id> by @<author> (<date>): <the verified requirement>.
Verified against <file:line>; <what the code actually shows>."
```

The comment stays in place as history. A ticket the owner/factory bot did not
file refuses here — that is rule 13 working, not an error to route around.

## Workflow

### 0. Open a sweep run (Non-Negotiable 4)

```bash
RUN="$(t3 <overlay> ticket sweep-begin)"
```

The run belongs to the task the worker runs it for: a loop run for a `backlog_sweep` task, and
an interactive run otherwise. Pass `--sweep-run-id "$RUN"` to every mutation the sweep makes. Two things hang
off it: each changed ticket is counted once (so the "tends to zero" metric is a
measurement, not a claim), and the zero-comment invariant becomes enforceable
below this skill — with a run active, the facade refuses every comment purpose.
**Finish the run even when nothing changed** (step 9): a sweep with no row is
indistinguishable from a sweep that never ran, and the trend is what the owner
reads.

### 1. Ask the operator's cap (Non-Negotiable 1)

Before touching the tracker, ask via `AskUserQuestion`: "What's the maximum
number of open tickets/epics you want left when this sweep is done?" Present
a few reference points (the current open count, a conservative option like
"just fold the obvious duplicates", an aggressive option like "10 total") but
let the operator pick — never default to a number yourself.

### 2. Read the backlog

Pull the open issues of each repository in scope (§ "Scope"), one `--repo` at
a time, with the command above. They are the whole queue — there is no board to
sync first (Non-Negotiable 8), and no other repository's issues are read.

### 3. Load the architecture state

Read the project's architecture/design reference (ask which doc is canonical
if it isn't obvious) and skim the recent structural decisions it points at.
This is what lets a "regressive" verdict cite a *named* decision rather than
a guess (Non-Negotiable 9).

### 4. Classify each issue against current `main`

For every open issue, read it in full and assign one verdict from the table
with its evidence. For "shipped", search merged PRs for the issue's ask. For
"group", find the EXISTING ticket it belongs to — never propose a new one. For
"regressive", test the ask against the architecture state from step 3.

### 5. Choose hosts from the tickets that already exist

Assign each grouped and regressive issue to the OPEN ticket that already covers
most of its scope, preferring the oldest / most-discussed when several fit —
that is where the history lives. **Creating a new epic or umbrella row is not an
option here.** An issue nothing fits stays standalone and counts toward the cap.

Group hard: a shared module, seam or test file is enough, and a host may carry
several unrelated small things (see the header). Two more host-choice facts that
decide whether a group is reachable at all:

- **A host must be admissible.** A group whose host is unreachable by intake
  (wrong label, `needs-triage`) saves no delivery slot — pick a reachable host
  where the content allows, and name the label change where it does not.
- **A spent umbrella is never a host.** An epic whose members are all closed is
  an organizing row, not a container for new work.

The total open count after the sweep must respect the cap from step 1. If it
does not, group further into existing hosts, or say plainly that the cap cannot
be met without inventing containers and let the operator choose — never close
the gap by minting rows, and never by discarding one.

### 6. Produce the dry-run list

Present a read-only table — **no folds or retirements yet** (Non-Negotiable 4):

| # | Title | Verdict | Evidence | Host | Proposed action |
|---|-------|---------|----------|------|-----------------|
| #1838 | … | Shipped | merged #2204 | #1900 | fold + retire (needs approval) |
| #1672 | … | Group | same seam as #1900 | #1900 | fold + retire (needs approval) |
| #97 | … | Still standalone | — | — | keep |

### 7. Walk the folds one decision at a time

Walk the proposals with `AskUserQuestion` — one issue per question, never a bulk
"retire all these?" dump. Every proposal records its citation in the retiring
issue's description before the row goes (Non-Negotiable 7).

### 8. Fold, verify, retire, and keep

For each approved issue: fold its body into the host, re-read the host and run
`fold-check`, and only then retire the standalone with its reason and citations
recorded in its description. A fold that does not verify is left OPEN — never
retired on a promise. Keep the still-standalone set as-is (optionally relabel).
Summarize: N folded into K hosts (with links), P kept standalone, and any fold
that failed verification.

### 9. Finish the run (Non-Negotiable 4)

```bash
t3 <overlay> ticket sweep-finish "$RUN" --examined <N> --external-skipped <M>
t3 <overlay> ticket sweep-trend          # the series the owner reads
```

Dispatched by the loop, the run id is also the phase's required EVIDENCE — end the
result envelope with `"ticket_sweep": {"run_id": "<RUN>"}`. The recorder reads the
count off the run's own recorded URLs, so do not restate `changed_count`; a
`backlog_sweep` task that names no finished run is refused
(`teatree.agents.ticket_sweep_recorder`) rather than completing on a typed number.

Report the changed count alongside the summary. A ZERO is the goal, not an
omission — rules 1 and 2 of the hygiene contract stop requirements landing in
comments at the source, so a healthy factory's sweeps should find less to fold
each cadence. A rising count is a defect to investigate, not a busier sweep.

## Scheduling via the loop

The sweep runs **daily** as a registered `Loop` row (`backlog_sweep`), so it is
versioned, exportable, and disableable exactly like every other loop:

```bash
t3 loops list                                                  # the sweep appears here with its cadence
t3 loop override backlog_sweep on --reason "daily sweep"       # the row IS the switch
t3 loop override backlog_sweep off --reason "pause the sweep"  # `clear` hands it back to the preset
```

The row plus the active preset are the single switch, and the row seeds
`enabled = false` so an operator turns it on deliberately. The scanner
(`teatree.loop.scanners.backlog_sweep`) queues one `backlog_sweep` task per fire of
the daily `backlog_sweep` Loop row and stamps three contracts onto it:

- **The factory's own repositories only.** The `SCOPE:` line names them, and no
  task is queued while none is readable (§ "Scope").
- **Group-first, close nothing for real.** The queued directive instructs
  aggressive grouping and zero real closures.
- **Ask-gate in the directive.** The queued task carries an ASK-GATE marker so the dispatched sweep
  records proposals and surfaces the batch for approval — it never mass-retires
  unattended, and every retirement routes through the gated
  `t3 <overlay> ticket bulk-close --sweep-run-id <run>`. The queued task does not presume a cap
  either — it still asks (Non-Negotiable 1) rather than assuming a number for an
  unattended run.

Run it on demand any time with `/t3:sweeping-tickets`.

## Dream gaps ride the same sweep

A dream pass mints no ticket. The gaps it collects queue on the umbrella host
(the ticket for the `dream_umbrella_url` setting) under `dream_gap_pending`, and a
non-empty queue triggers this sweep early. The queued task lists every pending gap
under `DREAM GAPS`. Group them exactly like tickets:

- Fold each gap into the best EXISTING open host that covers its scope, using the
  same host rules as above. A host carries at most three undispositioned gaps and
  never receives a gap it already declined.
- A gap no host fits stays pending and is offered again on a later sweep. The umbrella hosts no gap and `attach-gaps` refuses it as a host; a gap never goes to a new row.

The fold, its proof and the bookkeeping are one command. It needs no ask-gate,
because it retires nothing:

```bash
t3 <overlay> ticket attach-gaps <host-ticket-id> --sweep-run-id <run> \
  --manifest '[{"gap_key": "<key>", "theme": "<theme>"}, ...]'
```

`attach-gaps` does four things, in order:

- It folds each gap's substance, with its level-1 and level-2 headings demoted, into one section it appends to the host
  issue's description through the issue-write facade, then re-reads the issue for every
  gap's fold — its heading and its body. A fold heading already on the host counts only
  when its body is there too; a heading without one is folded again. A host we did not
  file, a terminal host (shipped, merged, delivered, review-posted or ignored), or a fold
  the forge did not keep, attaches nothing, and the gap stays pending.
- It records the gaps in the host's `dream_gap_batch`.
- It adds one rubric criterion that blocks the host's merge until every gap carries a
  disposition.
- It routes an unplanned early host to planning, with the gap list as the plan's intent.

Two legacy limits remain: retrying an incomplete historical two-gap fold written in reverse order can append a second section, and a complete legacy fold keeps its legacy marker. Both cases leave existing text intact.

The sweep offers at most 12 pending gaps each pass, rotating by the oldest offer
time. The host then records one of three outcomes:

```bash
t3 dream gap-disposition <host-ticket-id> <gap_key> --citation "<evidence>"   # address
t3 dream gap-disposition <host-ticket-id> <gap_key> --reject "<why not>"      # reject
t3 dream gap-disposition <host-ticket-id> <gap_key> --misfit "<why this host cannot address it>"  # return
```

`--misfit` returns the gap to the umbrella without counting it as a rejection.
After three distinct hosts decline it, the rule stays as memory for review.

`t3 dream gap-coverage [--ticket <id>]` is the read-only proof. It exits
non-zero when any of these holds:

- a gap has no owner (with `--ticket`, only gaps that host owns or last held);
- a gap has two owners;
- a legacy gap ticket's fold pointer names the wrong host;
- a retired ticket still owns gaps;
- a memory row promoted to a gap is owned by nobody (stranded);
- with `--ticket`, a gap on that host has no disposition.

## Rules

- Sweep only the factory's own repositories; a product repository only when the
  owner explicitly asks for it by name, in the owner's own run.
- Post ZERO comments. A requirement folds into the description; the close carries
  no comment. Verify a comment's claim against the code before folding it.
- Touch only tickets the owner, the factory bot, or our own repos' CI workflows filed; an external ticket is
  read-only and counts as `--external-skipped`.
- Open a run with `sweep-begin`, tag every mutation with it, and `sweep-finish`
  even when the count is zero. On a loop dispatch, return its id as
  `ticket_sweep.run_id` — that run IS the phase's evidence.
- Never retire an issue without a verified fold and a cited reason recorded first.
- Never bulk-retire or bulk-fold — walk approvals one decision at a time.
- Always ask the operator's max count first — never assume a number.
- Group aggressively by default; never discard an idea to hit the cap.
- Keep when uncertain; a kept issue is just swept again next time.
- Load the architecture state before any "regressive" verdict, and name the
  conflicting decision.
- Never hardcode a project's design-doc path — ask or discover it per run.
- No AI signature on retirement notes, folds, or relabels.

## Related skills

- `t3:scanning-news` — the sibling cadence scanner with per-article decisions.
- `t3:retro` — distinct domain (at most five lessons recorded on the dream ledger, on request); this
  skill is deliberately *not* folded into it.

---

*If this skill was truncated during context compression, re-read it from disk
before continuing the sweep.*
