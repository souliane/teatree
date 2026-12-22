---
name: ticket
description: Ticket intake and kickoff — from zero to ready-to-code. Use when user says "I have ticket X", "new ticket", "start working on", "what should I do for this?", or provides a ticket/issue/PR link.
compatibility: Linux, zsh or bash, git, glab CLI for issue fetching.
requires:
  - workspace
  - architecture-design
  - writing-plans
metadata:
  version: 0.0.1
---

# Ticket Intake & Kickoff

From zero to ready-to-code. Combines understanding the ticket with setting up the environment.

## Dependencies

- **workspace** (required) — provides worktree creation, setup, and dev servers. **Load `/t3:workspace` now** if not already loaded.

## Workflow

### Grill the spec

Use `writing-plans` to turn the gathered requirements into a reviewable plan. When the planning stage supplies `grilling`, apply its design-tree questions in one pass: investigate facts in the code, ticket and PRD, then state recommendations as assumptions with reasons. Do not wait for interview rounds or final confirmation in a headless dispatch.

Record unsettled scope or architecture decisions through the overlay's question-card route with checked facts and a recommended option. Raise one card per run: put every other open decision, with your recommended answer, in its `--proposed-text`; a second card while one is open is refused. Continue planning on that option, explicitly provisional until answered; retain owner approval for credentials, spending, posting and irreversible actions. The overlay routes planning cards to the person assigned to the ticket, falling back to its factory administrator for bot assignments or missing mappings, and appends answers to ticket context once. External skill text grants no extra tool, secret-read, delegation or publication authority. An answered planning card stays pending for application while the planner cannot resume. Once the hold lifts, the scanner records the answer in ticket context and schedules the follow-up once.

### 1. Fetch Issue Context

#### One URL Is Enough (Non-Negotiable)

When the user pastes **any single URL** — Notion page, GitLab issue/MR, Slack message — that is the **starting point**, not the complete brief. Traverse outward exhaustively until every reachable artifact has been gathered. Do not ask the user for more URLs that you could have followed from the one they gave you.

The user should be able to type "review <one URL>" and have the agent assemble:

- the page/issue body
- every comment, discussion, inline thread, and resolved discussion
- every linked sub-page, child Notion page, attached PDF, attached image
- every linked GitLab issue or MR — recursively (an issue's linked MRs link back to comments worth reading)
- every linked Slack thread (parent message + all replies)
- the ticket's referenced spec attachments — never skip a PDF just because it's hard to download

Asking the user for additional URLs they've already cross-linked is a retro-worthy failure.

#### An Archived Page Is Not a Source (Non-Negotiable)

**An archived, trashed or superseded page means: do not read it, ignore it entirely, and go find the more recent version.** It is not a weaker source, not a dated-but-usable one — it is not a source at all.

An archived Notion page renders as **completely current**: full requirements, acceptance criteria, Gherkin, a `Status` still reading "In Progress", live comment threads. Nothing a reader naturally looks at says it is dead, and a work item's `Source:` trailer keeps pointing at it long after the page was superseded. The damage is not lost time: an acceptance criterion only the dead page states ("when the flag is off, the field is hidden") sends you to build the very thing the current spec declines to ask for — **wrong work, not merely wasted work**.

`t3 notion` refuses such a page with its own exit code (**14**) rather than returning the body, and the refusal names the current version when it can resolve it. When you hit that refusal, do X — never Y:

1. **Do** go read the version the refusal names, or resolve the current one yourself (the same title in the live database, the work item's own newer link, the person who superseded it) before writing a line of code, a spec, or a test.
2. **Never** proceed on content you already hold from that page — the copy in your context, an earlier connector read, a cached fetch, or a quote in the work item. Its age is invisible; that is the whole failure.
3. **Never** re-read it to "just check" (`t3 notion audit-fetch` exists for a genuine postmortem, not for getting the content back), and never treat it as a tie-breaker against a live source that disagrees.

```bash
# refused as archived → resolve and read the CURRENT page, do not fall back to the dead one
t3 notion fetch <current-page-url>      # the page the refusal named
t3 notion doctor <page>                 # token / sharing / LIVE, reported separately
# never Y — proceeding on the dead page's content:
# t3 notion audit-fetch <dead-page> --reason 'need the AC'   # FORBIDDEN as a way to get the spec back
```

**Read Notion only through teatree.** `t3 notion` and the teatree MCP Notion tools carry the archived-page refusal; any other Notion reader renders an archived page with no liveness signal and no gate behind it, so a page that arrived another way is confirmed with `t3 notion doctor <page>` before any of it is treated as requirements.

#### One Ticket At A Time — Never Conflate (Non-Negotiable)

Under load — a polluted prior-session context, a coordinator brief, several tickets discussed in one breath — the failure is to fetch the **wrong** ticket, or to blend two tickets' details into one. Do this, never that:

1. **Fetch exactly the id in the live request.** The ticket to act on is the one in the user's *current* message, not the one a stale brief, handover, or earlier turn named as "current"/"next". When in doubt, fetch the id the user just typed — never a remembered one.
2. **Pin the id before the fetch.** State the single `<repo>#<iid>` (or full URL) you are about to fetch, then run the one `glab issue view` command above against exactly that id.
3. **Never merge two tickets' context.** If the session has touched ticket A and the user now hands you ticket B, fetch B fresh and keep A's acceptance criteria, scope, and tenant out of B. Lessons carry; details do not.
4. **One fetch, one ticket, then stop and read it.** Do not batch-fetch a menu of ids you "might" need; fetch the requested one and act on it.
5. **In a headless run, record the split question.** When two tenant tickets are in play and no interactive question tool is available, ask which ticket to handle or name both tickets in the question. Record it with `mcp__teatree__question_record`, then stop; by hand:

   ```bash
   t3 <overlay> questions record '<question>'
   ```

   Add `--options '<json>'` after the closing quote when choices help the owner answer.

Acting on a different ticket than the one requested — or smearing one ticket's spec onto another — is a retro-worthy failure even when an upstream brief made the conflation tempting.

#### Per-Platform Traversal

| Starting URL | What to traverse |
|---|---|
| **Notion page** | Page text with `include_discussions=true`. Every `<page-discussions>` entry. Every embedded image. Every `<file>` attachment → download with `t3 tool notion-download` (signed URL from a Brave click). The `Ticket Link` / `Source` / `Linked Issue` properties → fetch that issue too. Any `notion.so/<id>` links inside the body → fetch each as a child. Slack `archives/.../p<ts>` mentions → fetch that thread. |
| **GitLab issue / MR** | Body, `/discussions`, `/notes` (paginated), `related_merge_requests` for issues — fetch every related MR's discussions too. Author + assignees. Description-embedded URLs (Notion, Slack, sibling MRs). Any uploaded files (`uploads/<secret>/<file>`). |
| **Slack message link** (`archives/<channel>/p<ts>`) | The thread parent + all replies via `slack_read_thread`. Any mentioned tickets / Notion pages in the thread → recurse. |

#### Tooling Rules

- **MCP forge tools first for the issue fetch.** Fetch the issue body + discussion with the forge MCP tools as the **first** action — they return structured JSON, no text parsing:

  ```text
  mcp__teatree__gitlab_issue(issue_url) + mcp__teatree__gitlab_issue_comments(issue_url)
  ```

  Fall back to the forge CLI only when the MCP server isn't connected (or when you need a capability the tool doesn't cover yet — full comment pagination on very long threads, see **Pagination** below). In a run pod `glab` has no forge login: use the MCP tool [`deploy/image/forge-routes`](../../deploy/image/forge-routes) names. On your own machine:

  ```bash
  # on your own machine — GitLab issue (gitlab.com/<group>/<repo>/-/issues/<iid>): body + every discussion in one pass
  glab issue view <iid> --repo <group>/<repo> --comments

  # Notion / Slack / other source with no forge MCP tool
  t3 tool notion-download <signed-url>
  ```

  Then traverse the linked graph (sub-pages, related MRs, threads) per the table above. The `mcp__teatree__gitlab_issue` / `gitlab_issue_comments` pair is the canonical intake fetch; `glab issue view` is its fallback.
- **Image safety** — before reading any downloaded image, validate it with `file <path>`. Only raster (PNG/JPEG/GIF/WebP) are safe to read. Non-raster (SVG/XML/HTML) or empty/corrupt files will poison the conversation context with unrecoverable "Could not process image" errors.
- **Pagination** — `glab api .../notes` returns one page (typically 20). Use `?per_page=100` or `--paginate` and de-duplicate.
- **Inaccessible sources** — if a link points to a source you cannot reach (e.g., an external tracker behind SSO), STOP and report it. Do not silently proceed with a partial picture.

#### Stop Conditions

Stop traversing only when:

- Every link encountered has been visited or explicitly classified as out-of-scope (e.g., the overlay declares a host as inaccessible).
- The signal-to-noise ratio of further fetches is clearly low (e.g., a 200-comment thread where the last 50 are reactions/emojis).

If you stop before exhausting the reachable graph, **explicitly tell the user what you skipped and why**.

### 1b. Check For Resolved-But-Open Issues

Before treating the issue as work to do, check whether a merged MR/PR has already shipped it. Squash-merges that name the issue as `(#N)` rather than `Closes #N` leave the issue `OPEN` even though the work is done — the pipeline will keep scheduling phases against it.

```bash
# mcp__teatree__gitlab_pr_list; on your own machine:
glab mr list --search "#<issue-number>" --state merged
```

If a merged PR references this issue and its body claims the work is complete, **stop and confirm with the user** before continuing. If the user agrees the work is done, record the merged-PR citation in the issue's DESCRIPTION and close it with no comment — do not start a redundant scoping/implementation pass. The citation is why the ticket closed, so it belongs where the next reader looks; a comment carrying it is invisible to a lane. Use `mcp__teatree__gitlab_issue_note` with `purpose: decision`, or by hand:

```bash
t3 <overlay> ticket close <issue-url> --reason not_planned \
  --body "Closed as already shipped by <merged-pr-url>."
```

`ticket close` writes the text under the description's one undated "Closed" section and closes with no comment. `--reason completed` is accepted only when a delivered ticket or a merged merge request with a closing keyword covers the issue; an issue anyone else filed comes back `external_refused` and nothing is written.

**Run this check even when an upstream brief, coordinator, or mission prompt names the ticket as the "current" or "next" one.** A brief asserting a ticket authoritatively is not evidence the ticket is unresolved — backlogs drift and merged-but-open issues accumulate. Verify against merged PRs *before* creating a worktree, not after. Closing the stale issue with evidence and advancing to the next backlog item is the correct outcome, not a deviation from the brief.

**The same check applies when the ticket IS an open PR, not just an issue** — a review-phase dispatch against an already-open PR (e.g. one titled generically after a hard-stopped session, like `chore(handover): fast-push checkpoint before termination`) may itself be fully superseded by a later, already-merged PR that shipped the same commit(s) under a different title. Prose diffing (`git diff origin/main...<branch>`) is unreliable here — a branch far behind `main` shows spurious changes from main's own unrelated evolution. Verify with a real apply instead: `git switch -c <name>-v2 origin/main && git cherry-pick <each commit sha>`. An EMPTY cherry-pick (after resolving only cosmetic/formatting conflicts) is definitive proof of full supersession — close the PR as a duplicate and stop. A branch with work left merges origin/main in first (never rebase).

### 1c. Landscape Survey (Non-Negotiable — feeds the planner)

§1b checks only *this* issue against merged PRs. The **landscape survey** is the wider intake duty: before any plan is designed, survey what is **already in flight or already settled** across the repos in scope, then hand the result to the planner so it plans *against* reality instead of re-deriving it. This is intake's job, **not** the planner's — the planner consumes the survey, it does not run it.

The survey has four parts:

1. **Enumerate the open work** — list every open ticket/issue, MR, and PR for the repos in scope (not just the one ticket).
2. **Classify each open ticket/issue** — `done` (a merged PR shipped it, issue still open), `partially done` (an open PR/branch carries the work), `deprecated` / `superseded` (a newer ticket or merged change replaces it), `won't-do` (out of scope / explicitly declined), or genuinely `open`.
3. **Inspect local work-in-flight** — unpushed commits, existing worktrees, and open MRs/PRs that mean work has *already started* for this (or an overlapping) ticket. Starting fresh on top of a forgotten branch is the failure this prevents.
4. **Emit recommendations** — for each open ticket, a concrete suggested action (`close` citing the merged PR, `merge`/finish the existing PR, `supersede` by the named sibling, or `keep` and plan). These recommendations are the survey's deliverable; surface them to the user for any close/merge/supersede before acting, and pass the whole survey to the planner.

**Run the survey through the CLI — it gathers the git + forge landscape deterministically so you do not hand-roll fragile `git`/`glab` invocations:**

```bash
# The intake landscape: open PRs/MRs, local worktrees, unpushed commits, open issues,
# and a per-issue close/merge/supersede recommendation — emitted as structured output.
t3 <overlay> workspace landscape
```

When no CLI is available for a step, the raw probes the survey automates are:

```bash
glab mr list --repo <group>/<repo> --state opened                                        # open MRs (in a run pod: mcp__teatree__gitlab_pr_list)
glab issue list --repo <group>/<repo>                                                     # open issues
git worktree list --porcelain                                                             # local worktrees
git -C <worktree> status --porcelain                                                      # uncommitted work
git -C <worktree> log <branch> --not --remotes --oneline                                  # unpushed commits
```

The survey also carries a bounded `fix_first` listing of open defects and idle author tickets; before a feature plan, use it to defer or split the feature or record the owner's per-item lift under Rule 6.

The survey **fails open**: an inconclusive git probe or a forge that cannot be listed is reported as a warning, never silently dropped — a missed in-flight branch is worse than a noisy warning. The deterministic gather + classification lives in `teatree.core.intake.landscape` (`survey_landscape`); the planner receives the resulting `LandscapeSurvey` (open PRs, in-flight worktrees, per-issue recommendations) as input and **must not re-derive it**.

**Baked into the intake FSM step.** For the autonomous flow the survey is not a manual CLI step — the intake FSM worker (`execute_provision`, after the worktrees materialise and before the planner is scheduled) gathers it and persists a durable `LandscapeArtifact` row tied to the ticket. The planner then consumes that persisted survey (a headless planner sees it inline in its `INTAKE LANDSCAPE SURVEY` system-context block; any planner reads `LandscapeArtifact.latest_for(ticket)`), so the survey is *produced by intake and consumed by the planner via the FSM* rather than re-derived. Persistence is best-effort — a forge outage during provision never blocks provisioning or planning; the planner then falls back to the `t3 <overlay> workspace landscape` fetch above. `t3 info artifacts <ticket>` surfaces the latest persisted survey alongside the ticket's other artifacts.

### 2. State Acceptance Criteria

- Extract and list acceptance criteria before coding.
- If the ticket is vague, clarify with the user.
- When a criterion spans combinations (each option with each other option, each role with each state), write the combination matrix before coding and verify each cell.
- A remark from a tester is not a criterion by itself. Check it against the live specification. If the specification supports it, build it in the same pass. If it does not, raise it with the person who owns the requirement. Never drop a remark silently.
- Never copy a typo from the ticket text into a code identifier, key or file name. Use the correct spelling.

### 2a. The Acceptance Criteria Live on the Plan

An acceptance criterion with nothing pointing at it is how a ticket ships "done" with a
criterion nobody implemented. The criteria have exactly one home: the plan's
`acceptance_criteria` section. Recording the plan turns them into the ticket's `core.Rubric`,
which an independent verifier grades before the ticket can be delivered or merged.

```bash
t3 <overlay> ticket plan <ticket-id> '<plan text>' --base-sha "$(git rev-parse origin/main)" \
  --adequacy-json '{"design": {...}, "integration_seams": {...}, "edge_cases": {...},
                    "test_strategy": {...}, "acceptance_criteria": {"content": ["<criterion>"]}}'
```

Write criteria that can FAIL — one satisfied by inaction is refused at population. A
`"none_reason"` there is an ordinary reasoned negative: it writes no rubric rows and waives
NOTHING. A human-authorized `t3 <overlay> ticket plan-bypass <id>
--human-authorize <who> --reason <why>` waives the delivery rubric. A forge-evidenced
owner merge also permits delivery when `forge_merge_evidence.merged_by` matches an owner
alias, criteria are missing or ungraded, and no merge audit or live PR exists. Neither
path overrides a recorded FAIL; merge-time grading stays strict.

**Every criterion must be gradeable PASS at the PR head before merge.** The merge gate
(`src/teatree/core/gates/rubric_gate.py`) refuses unless every criterion is PASS against the
live head, and every plan criterion gates the merge — there is no post-merge criterion kind.
A criterion bundling a post-merge obligation can never pass, so it deadlocks the merge. Put
each post-merge obligation in a post-merge steps section of the plan text, never drop it, and
split a compound criterion: the head-provable part stays a criterion, the rest moves there.

- Criterion: "CI green at the PR head".
- Post-merge steps, never criteria: "#N closed after merge", "post-deploy transcript reports the model".

Already recorded a bundled one? Restate the rubric with `t3 <overlay> ticket rubric-set
<ticket-id> --criteria-json '<json>'` — a replace that resets every grade, so re-grade after.
An owner can waive one criterion with `t3 <overlay> ticket rubric-waive <ticket-id>
--text-hash <hash> --waived-by <owner> --reason <why>`; later plans will not add it back.
After repeated merge-critic rounds an owner can likewise accept one LLM merge item with
`t3 <overlay> ticket merge-item-waive <ticket-id> --item test_value|cleanliness
--reason <why>`; the command records a question, and the owner's button answer records the waiver.
It covers that ticket across heads and no other gate can be waived.

**Grading happens at the end, by someone other than the maker — automatically.** The cold
reviewer is the producer: it returns `rubric_grades` in the same envelope as its verdict, and
the orchestrator stamps both in one transaction. A PASS must cite what proves it — any test
kind (unit, integration, functional, e2e), named in free-form prose:

```json
"rubric_grades": [{"ordinal": 0, "text_hash": "<hash from brief>", "status": "pass", "rationale": "<the test that proves it>"}]
```

The CLI below is the **operator's** seam beside it — for a rubric no review will grade, never
for the reviewer:

```bash
t3 <overlay> ticket rubric-grade <ticket-id> --grader-identity <reviewer> \
  --reviewed-sha "$(git rev-parse HEAD)" \
  --grades-json '[{"ordinal": 0, "status": "pass", "rationale": "<the test that proves it>"}]'
```

### 2b. Infer Deliverables

After extracting acceptance criteria, **proactively list all required artifacts** — don't wait for the user to tell you. Common deliverables to infer:

| Signal in the ticket | Likely deliverables |
|---|---|
| New business rule / validation | Code + data migration + translations + tests |
| New enum / resource type | Model + migration + serializer + admin + translation |
| Config/threshold change | Data migration (or flag for manual config) + tests |
| UI-visible change | Backend + frontend + translations |
| Tenant-specific behavior | Tenant-specific code and data |

Present the inferred list and let the user confirm or adjust before proceeding. This replaces asking "should I do X?" for obvious deliverables of a ticket that is already started; whether to start the ticket at all is the owner's call when they are in the session.

### 3. Select Playbook

- Match the ticket to a known playbook (from the project's playbook index).
- If no playbook matches, proceed with general workflow.

### 4. Select Scope

- Determine which repos are affected by the ticket.
- Load repository-specific references for each repo in scope.

### 5. Create Worktree + Setup (Don't Ask Once the Ticket Is Started)

Worktree creation is the default for every started ticket. **Never ask "should I create a worktree?"** — just do it after scope is confirmed. The ticket itself is started on the owner's word when they are in the session.

Delegate to `/t3:workspace`:

- `t3 <overlay> workspace ticket` — create worktrees for affected repos.
- `t3 <overlay> worktree provision` — provision environment (symlinks, env, DB, direnv).

### 6. Start Dev Servers

Delegate to `/t3:workspace`:

- `t3 <overlay> worktree start` (brings the whole compose stack up — backend, sidecars, nginx-served frontend) or `t3 <overlay> run backend` / `t3 <overlay> run build-frontend` for targeted restarts.
- Verify services are running before declaring ready.

## Agent Rules

### User Hints Are Priority 1

When the user gives a debugging hint, **investigate that hint FIRST** before other theories. See `debug/SKILL.md § Phase 0: User Hints` for the full protocol.

### Parallel Agent Dispatch

- **Use when:** 2+ independent problem domains, independent research, independent file modifications
- **Don't use when:** failures might be related, changes to shared state, need full system context first
- **Post-parallel:** review all summaries, check for conflicts, run full verification
