# Skills and loops

Generated from the shipped definitions by `scripts/hooks/update_readme_skills.py`: the skills
from each `skills/*/SKILL.md` frontmatter, the loops from `teatree.loops.seed`. Do not edit the
tables by hand. On a running box, `t3 loops list` shows which loops are on and when they run.

## Skills

<!-- BEGIN SKILLS -->
| Skill | Phase |
|-------|-------|
| `answerer` | Draft a reply to an inbound question, DM the user for approval, post on confirmation |
| `architectural-review` | Periodic holistic architectural review — the third of teatree's three review tiers (design-time `architecture-design`, per-PR deterministic `check_antipatterns.py`, periodic holistic `architectural-review`). Walks the whole tree for judgement-tier anti-patterns and BLUEPRINT.md staleness that no single diff can catch, implements what it finds, and pushes one PR. Dispatched automatically by `ArchitecturalReviewScanner` on a time or merge-count cadence — not user-invoked. |
| `architecture-design` | Architecture pre-check companion. Loaded transitively by implementation skills (code, ticket-for-features) to force an architecture pass — BLUEPRINT alignment, FSM phase boundaries, extension-point contracts, component boundaries, dependency direction, test surface, resilience invariants, removability — BEFORE any code is written. |
| `checking` | The check-in surface — a SHORT "what did I miss" report, the session task/TODO lists, the pending deferred questions, and the daily follow-up routine (new tickets, ticket statuses, merge requests waiting for review; reminders are the review nag's, never posted by hand) |
| `code` | Writing code with TDD methodology |
| `coordinating` | Operating instructions for the coordinator, the agent that keeps the TeaTree factory moving on any harness with no chat needed: watch the factory and handle BLOCKING abnormalities first, unblock by review and merge, drain stranded work, answer owner cards and agent asks from recorded decisions inside the owner's four limits, file and enqueue what it finds instead of implementing, and reach other agents over the mailbox both ways. Load it when checking the factory for abnormalities such as agents run without their skills, missing skills or failing tasks, when a PR or task is stuck, when work sits uncommitted, unpushed or unmerged, or when a request must be filed rather than built. |
| `debug` | Troubleshooting and fixing — something is broken, find and fix it |
| `directive` | Submit a plain-English directive about how teatree itself should behave — asked once whether it is for always or just this once, then on an always answer interpreted into a typed mechanism sketch and implemented through the gated pipeline |
| `dogfooding` | Dogfooding teatree's own CLI, loop, and statusline — two modes sharing one mechanics section for reading a tick and the rendered statusline. "Verify a change" is the run-it-yourself checklist applied after modifying CLI/loop/statusline code, before declaring it done. "Hunt for bugs" is proactive self-QA — dogfood the deployed loop, find/dedupe/confirm real bugs, file them, then fix them in worktrees |
| `dreaming` | Runs the idle-time "dreaming" memory-consolidation pipeline end to end with one command — replay recent transcripts + curated memories, distil drift into the ConsolidatedMemory ledger, cross-link / re-index / decay the memory files, run the §4 acceptance gates, triage each row into keep-as-memory vs core-gap → drive each core gap to a MERGED fix under the standing umbrella issue, and promote/stage eval candidates |
| `e2e` | End-to-end testing with Playwright — writing tests, running them, visual snapshots, writing the test plan into the e2e repo, and the pre-push visual QA gate |
| `e2e-review` | Reviewer-side quality gate for Playwright end-to-end specs. Load when reviewing a new or changed E2E test, deciding whether a spec is ready to land, or adopting an outside Playwright suite. Judges specs against Playwright's published best practices — user-visible behaviour over implementation, test-id-first locators, web-first auto-retrying assertions instead of hard waits, per-test isolation, page-object structure, runnable evidence, and the four rules every spec meets — and tells the implementer what to fix before approval. |
| `escalation-composer` | Compose the question and why sentence for an owner card from one EscalationRequest's structured facts |
| `finishing-a-development-branch` | Finish verified branch work through the repository delivery workflow while preserving unshipped work and requiring authorization for destructive cleanup. |
| `handover` | Use when the user wants to hand all current work from one Claude session to another (or to a not-yet-existing session) with a single command, or to transfer an in-flight TeaTree task from Claude to another runtime, or asks whether it is time to switch because Claude usage is getting high. |
| `health` | Read and act on the global operational-health chip — the green/yellow/red factory-health verdict and its known-issues registry |
| `interactive` | Claude Code contract for a session with the owner: load t3:coordinating for factory watch, unblocking, owner cards, intake and mailbox duties. This skill adds skill loading, durable session work and concise output. Use for session wrap-up, stranded work or factory abnormalities. Claude hooks mark engagement. Architecture and coding: t3:internals. Local verification: t3:dogfooding. |
| `internals` | How teatree is BUILT and how to change it safely — architecture, lifecycle phases, key models, the overlay API, the `t3` CLI reference, and the management-command rules whose violation fails SILENTLY (a `typer.Exit` under `call_command` exits 0, so CI reports green on a real failure). Load it when writing or reviewing teatree's own code, or when building an overlay on it. Carries no harness wiring and no dogfooding procedure — that is `/t3:dogfooding`. |
| `mode` | The operating mode — one of five named presets (present / afk / maintenance / token-outage / off) deciding which loops run |
| `next` | Wrap up the current session — structured result and pipeline handoff. |
| `platforms` | Platform-specific API recipes for GitLab, GitHub, Slack and X (Twitter). Auto-loaded as a dependency by skills that interact with these platforms. |
| `prompts` | Trigger and manage reusable prompts — list the prompts in the DB, render one by name with its templated params, and point to the admin for authoring + version history |
| `receiving-code-review` | Evaluate review feedback against the code and requirements before changing behavior; verify accepted fixes and explain evidence-based disagreement. |
| `requesting-code-review` | Prepare an independent review of an implemented change with exact base and head, requirements, verification evidence, and unresolved risks. |
| `retro` | Record at most five lessons from this session on the dream ledger |
| `review` | Code review — code review before finalization, giving review, receiving review feedback |
| `review-request` | Batch review requests — discover open PRs, validate metadata, check for duplicates, post to review channels |
| `rules` | Cross-cutting agent safety rules — the always-embedded core carrying every non-negotiable's trigger and verdict, each naming the skills/rules/references/ file with its full text. Auto-loaded as a dependency by other skills. |
| `running-evals` | Single in-session entrypoint that auto-orchestrates the whole eval picture — model-free deterministic lanes (the eval-coverage gate `t3 eval coverage`, pinned-regressions) plus the transcript AI/trajectory lane (prepare → produce transcripts in-session → grade) — and prints one unified results table |
| `scanning-news` | Scans today's AI news for scoped teatree improvements, checks backlog fit and duplicates, and returns scoped proposals for an admin to consider |
| `setup` | How a person gets TeaTree (the plugin, nothing else) and how the factory provisions its own agent home — plugin install, the remote MCP server, Slack provisioning on the worker, declared dependencies, and recommended auto-mode authorizations |
| `ship` | Delivery — committing, pushing, creating MR/PR, pipeline monitoring, review requests |
| `slack-formatting` | Rendering tables and formatting messages for Slack — the native Block Kit table block, the monospace fence fallback, and the mrkdwn gotchas (no pipe tables, single-asterisk bold, angle-bracket links). Auto-loaded as an overlay companion for work that posts to Slack. |
| `sweeping-prs` | Maintenance sweep across all your open PRs/PRs — merge the default branch, fix conflicts, monitor CI, push, and (per-repo policy) optionally squash-merge each PR before moving to the next. Never rebases |
| `sweeping-tickets` | Evidence-gated ticket/issue grouping over the factory's own repositories only — classify every open issue there against current `main`, then GROUP AGGRESSIVELY BY DEFAULT by folding related tickets INTO AN EXISTING ticket, never minting a new umbrella row and never discarding an idea. Closing is not the mechanism — a member's body moves into its host and is proved to have landed before its standalone row is retired, so the default path performs zero real closures. Always asks the operator for the maximum number of tickets to keep before triaging — never assumes a number. Dry-run first; retire a row only on user approval, recording the reason in the description first. Posts zero comments, never reads a product repository's issues unless the owner explicitly asks for that named repository, and touches only tickets the owner or factory bot filed |
| `sweeping-worktrees` | Use when sweeping stale, lost, or abandoned worktrees, branches, or stashes that are NOT actively being worked — deciding per item whether to salvage unmerged work to a fresh PR, delete a shipped/superseded/redundant item, push post-merge commits to a new PR, or keep an uncertain one. The judgment layer over `t3 <overlay> workspace emit` / `salvage` / `clean-all` (the mechanical reaper is `/t3:workspace`) |
| `systematic-debugging` | Investigate a failure or unexpected behavior by reproducing it, tracing its cause, testing one hypothesis, and verifying the repair. |
| `test` | Testing, QA, and CI — running tests, analyzing failures, quality checks, CI interaction, test plans, and posting testing evidence |
| `test-driven-development` | Implement or fix observable behavior with a regression observed failing before the change and passing afterward. |
| `ticket` | Ticket intake and kickoff — from zero to ready-to-code |
| `ticket-assessor` | Check one ticket before an admin is asked to start, resume or carry on its work, and return the verdict and four plain answers |
| `triaging-issues` | Review and act on the needs-triage assessor's queued recommendations — list PENDING PendingTriageRecommendation rows, approve or reject each, and on approval record the rationale in the issue description and close or relabel the issue, then stamp the row |
| `verification-before-completion` | Verify a completion, fix, passing check, or review-ready claim against fresh evidence before reporting or publishing it. |
| `wip` | Use when inspecting the work scheduling posture, driving the backlog, or working unattended. The posture is fixed at boost; measured admission owns task counts. |
| `work-disposition` | Use before removing, pruning, sweeping, salvaging, pushing or re-opening any branch, worktree, run pod checkout, scratch clone or stash, and whenever someone asks "is this work lost, landed, or still relevant, and can it be removed?". One read-only verb, `t3 <overlay> work status`, answers with a verdict, a safe_to_remove flag and the evidence behind it, including work that landed through a squash, a grouping (landing) merge request, a rebase or a cherry-pick. Covers the AI investigation for the ambiguous verdicts and how to act on each verdict without losing anything. |
| `workspace` | Environment and workspace lifecycle — worktree creation, setup, DB provisioning, dev servers, cleanup |
| `writing-docs` | Derive or refresh one mechanism documentation page from its mapped source and report the claims checked. Used by documentation authors and the weekly documentation refresh. |
| `writing-plans` | Plan a change with multiple steps before implementation: scope, files, integration seams, acceptance scenarios, verification, and handoff. |
<!-- END SKILLS -->

## Loops

The control database backup loop gives each writer a private staging directory. PostgreSQL must read the entire archive and find a migration ledger before the loop replaces a published copy. An interrupted or unreadable dump leaves the previous copy in place.


<!-- BEGIN LOOPS -->
| Loop | Purpose |
|------|---------|
| `inbox` | Drains inbound Slack mentions, DMs, review-intent and RED-CARD reactions (plus the Notion view) into the DB every 1m and routes them |
| `resource_pressure` | Auto-frees host disk and RAM when they cross the pressure threshold; checks every 1m on its own ~5m internal cadence |
| `snapshot_warmer` | Refreshes each overlay-declared reference DB's DSLR snapshot out-of-band once a day so a ticket-critical-path provision never pays the slow restore+migrate path |
| `dispatch` | Runs the always-on global scanners every 15m: dispatches pending headless Tasks to phase sub-agents, ingests incoming events, redelivers undelivered notifies, and posts owner questions |
| `tickets` | Scans the local Ticket DB and each code host hourly — surfacing active and stale tickets, dispositioning issues, and marking completed ones |
| `review` | Reviews open PRs every 15m and posts inline findings via t3:reviewer — your OWN PRs always (per-SHA deduped), plus colleague-authored PRs |
| `ship` | Sweeps your own-authored + same-repo open PRs every 15m: folds in approvals/CI, arms the cold review, and executes the keystone merge (consumes the control plane's MergeClear) |
| `followup` | Intakes newly-assigned issues (auto-starting ready ones) and fires the review-request nag every 30m |
| `issue_implementer` | Discovers and claims admitted backlog issues to auto-implement, kicking off the maker pipeline; every 30m |
| `housekeeping` | Hourly: pulls each overlay's main clone, reconciles the ticket board against forge truth and reads the core clone for loose reference-ratchet pins; every 2h it also resolves the owner's DM threads that no longer need them |
| `arch_review` | Dispatches a sub-agent at 04:00 to run a holistic, codebase-wide architectural review via the architectural-review skill; the scanner enforces a 168-hour cadence and a 25-merge backstop, so this row is only how often that gate is CHECKED — and, because a failed review leaves that clock untouched, how soon a failed one retries |
| `dogfood` | Runs the overlay provisioning smoke test once a day to catch broken worktree setup |
| `db_backup` | Backs up teatree's own control DB at 02:00 and prunes past the keep-last-N-days retention; this row IS the cadence |
| `backlog_sweep` | Daily backlog work: groups related issues into an existing host (closes nothing for real, and a close always asks first); auto-closes high-confidence DEAD backlog issues (already-shipped / duplicate / obsolete), only for t3-teatree owned repos, bounded per tick; and assesses open needs-triage issues into keep/close/needs-info cards that act only on a per-item answer |
| `news` | Fires the daily news-scan task at 08:00 to surface relevant external releases and improvement ideas |
| `dream` | Runs the nightly memory-consolidation pass at 03:00 — cross-link, merge, reindex MEMORY.md, decay — off the live tick |
| `directive_loop` | Hourly, off the live tick: interprets up to 25 captured owner directives per pass once they answered always, admits them on that answer, then advances one admitted directive one step (implement, configure, verify, keep-only-if-verified, else human-asked revert); the execution arc additionally needs trusted score signals |
| `docs_refresh` | Refreshes at most five possibly stale documentation pages through writing-docs and the normal draft PR path; an empty stale set runs no model |
| `evals` | Runs the behavioral evals at 05:00 on the factory, never in a CI job: the full baseline on Mondays, the clean-room smoke shard the other days; results go to the eval history, and a red or empty run is reported once to the admin channel |
| `smoke_short` | Runs the short smoke tier at 01:00: scripted steps with no person and no merge, rolled back so they keep no row; a failed step files one fix ticket that says it ran on a schedule |
<!-- END LOOPS -->
