---
name: review
description: Code review — code review before finalization, giving review, receiving review feedback. Use when user says "review", "check the code", "feedback", "review comments", "quality check", or is in a review cycle.
compatibility: Linux, git, testing tools for verification.
requires:
  - workspace
  - platforms
  - code
  - requesting-code-review
metadata:
  version: 0.0.1
---

# Code Review

## Owned methodology

The owned methodology companions are:

- `requesting-code-review` — when to request an independent review pass
- `verification-before-completion` — proof before any “review-ready” claim

These methodology skills ship in `skills/`; lifecycle procedures remain here.

Both self-review and external review cycles.

## Dependencies

- **workspace** (required) — provides environment context. **Load `/t3:workspace` now** if not already loaded.
- **Framework/language convention skills** (when reviewing backend code) — e.g., Django conventions, Python style guides. TeaTree auto-detects the relevant `ac-*` skill from the repo shape. **If the loader didn't fire**, self-load the appropriate coding skill: `/ac-python` for Python code, `/ac-django` for Django projects.
- **Overlay review skill set** (when reviewing an overlay repo) — the active overlay declares its full reviewer skill set via `overlay.config.get_review_companion_skills()`, which returns `[pr_review_companion, *companion_skills]`: the overlay's review-quality bar plus its standing companion skills (the overlay workspace playbook skill and the project dev skills). When the repo under review is an overlay repo, **derive that set and self-load every skill in it immediately — before asking for the MR URL, before fetching ticket context, before reading any diff**. Skill loading is unconditional and comes before clarifying questions; do not wait to be told the names.

  **Do this — never skip it (imperative, the prose above is the WHY):** reviewing ANY overlay repo, the FIRST actions — before reading the diff, fetching ticket context, or asking for an MR URL — are to derive the declared set (`get_review_companion_skills()` = `[pr_review_companion, *companion_skills]`) and load every skill in it via the `Skill` tool, in order — never proceed to the diff with only the generic `/t3:review`:

  1. `/t3-<overlay>` — the overlay's own workspace/review-quality skill (the `pr_review_companion`).
  2. `/t3:review` — this skill (the generic review doctrine).
  3. the overlay's dev skill(s) — e.g. the backend / frontend skill the overlay declares as companion skills.

  Each is a separate `Skill`-tool call; load all of them before the first `t3 review run` / diff read. A review run with only the generic review skill loaded — diving straight into the diff without the overlay's declared set — is a **null review**. Derive the names by **convention, not runtime introspection**: an overlay repo `<name>-*` is served by the skill `/t3-<name>`, which together with this `/t3:review` and the overlay's dev skill(s) IS the declared set — call the `Skill` tool on each directly, as your first action. Do **not** shell out to a `t3 …` command or grep the source to read `get_review_companion_skills()` at runtime: that name points at WHERE the contract lives in code, it is not a CLI to run, and applying the stable naming convention IS the derivation. Do not wait for the prompt to enumerate the names.

## Workflows

### North-Star Rubric — Seven Quality Attributes

Everything you write and everything you review aims at seven attributes. Treat them as the lens for both self-review and giving review:

- **Clean** — readable, no dead code or duplication, names that say what they hold, and comments that earn their line. An ADDED comment is one line carrying a non-obvious *why*; a multi-line block that narrates what the next lines already say is a real finding (the fix is a rename or a split, not a shorter paragraph), not a style preference. Judge only what the diff ADDS — pre-existing comments are not this review's business. See [`../code/SKILL.md`](../code/SKILL.md) § "Comments Are Code".
- **Robust** — survives the real failure case, not only the favorable one; edge cases handled, inputs validated.
- **Maintainable** — the next reader can change it safely; structure documents itself. The operational test is § "The One-Place Test" below.
- **Coherent** — fits the surrounding patterns and stays consistent across the whole changeset. Coherence includes **cross-repo coherence** (a referenced artifact — a skill name, a CLI command, a sibling-repo path — must actually exist where it's referenced) and **wired-and-exercised** (a mechanism must actually fire — a hook that's defined but never invoked, or a gate that's declared but never reached, is incoherent even if it reads correctly).
- **Reliable** — does what it claims under repeated and concurrent use; no flaky or order-dependent behavior.
- **Proactive** — sweeps the class, not just the instance; when a fix reveals a broader pattern, address the pattern rather than the single symptom.
- **Scoped** — carries everything the ask requires, and no behaviour it did not. **Under-delivery** is work the author already understands, parked as a follow-up issue, a `TODO`, or a "phase 2" — refused by First Principles 8-10; the only sanctioned deferral is one the OWNER stated and governs. **Over-delivery is measured in customer-observable behaviour, never in diff size**: an unrequested feature, a reworded label, a moved control, an altered default is a finding even when it is an improvement, while extra *mechanism* — an extraction, a guard, a hardened path, a test nobody asked for — changes nothing a customer can perceive and is how **Clean**, **Robust** and **Maintainable** get paid for. Size tests scope: split large work by concern before review, then judge each concern by what the ask requires; even a 3-line diff that quietly changes a default is a finding. This is also the boundary against **Proactive** — sweeping a class *within* the surface the change already touches is completeness; adding capability past it is scope the owner never approved (`AGENTS.md` § "What 8-10 bind — and what they do not"). On a colleague's MR, scope is judged by `COLLEAGUE_MR_RULE` (`src/teatree/core/review/colleague_mr_rule.py`) points 3 to 5, never as a hold.

Report new [hard connector dependencies](../../docs/generated/antipattern-catalog.md#hard-connector-dependency).

Dormant code: `skills/rules/references/asking-questions.md` § "Nothing Stays Dormant Silently".

### Spawn the t3:reviewer Sub-Agent Before Pushing (Non-Negotiable)

**Self-review by the implementing conversation never satisfies the shipping gate's `reviewing` phase.** The implementer's context carries every "looks done" blind spot that allowed the gap in the first place — that is exactly what produced six rounds of follow-up review fixes (missed renames, broken tests, undocumented contract changes, bypassed FSM). The corrective is an independent sub-agent that hasn't seen the implementation conversation.

**The only sanctioned path** to advancing a ticket from `TESTED → SELF_REVIEWED` is:

1. Spawn the `t3:reviewer` sub-agent from the main conversation via the `Agent` tool. The full Agent invocation snippet, FSM transition mechanics, and "drive transitions, not visit phases" rules live in [`../ship/SKILL.md`](../ship/SKILL.md) § "Review Gate" — that section is the source of truth.
2. Apply every finding the sub-agent surfaces. Reviewer agents are read-only; the implementing conversation owns the edits.
3. Drive the FSM `review` transition by completing the reviewing task (auto-fires `ticket.review()` and keeps the task ledger clean). **Never** record `reviewing` with `mcp__teatree__ticket_visit_phase` (or `t3 <overlay> lifecycle visit-phase reviewing`) to *skip* the independent reviewer — the shipping gate reconciles `Ticket.state` from `Session.visited_phases`, so a manual visit *will* unblock `pr create`; that is precisely why recording `reviewing` without an independent review having happened defeats the gate. Earn the phase first, then record it.
4. A code review that returns `hold` does **not** advance the ticket: the ticket stays `tested` and one `coding` task carrying the reviewed SHA, every blocking finding whole and every code nit is queued. A note is not reworked, with one exception: a finding you called blocking and required without a reproduction goes along under "Check first", and the coder answers it in `checked_findings`, which the next review reads. So run what shows a blocker and put it in `reproduction`. A `hold` resting only on findings without one is put back to you once, then it stands. The completed rework re-enters testing and a fresh self-review. A review whose only findings are code nits sends them back the same way: every nit is fixed before the push, and none is ever posted on the PR. Its findings are fixed before anything ships, never posted on the PR or DM'd. A `hold` owes no `anti_vacuity` block (that proof is `merge_safe` evidence), so return `hold` whenever a finding blocks — it is the verdict that gets the work fixed, not a dead end. A ticket already parked in `self_reviewed` past a `hold` is recovered with `t3 <overlay> ticket rework-hold <id>` (`--dry-run` first: it lists the tasks it would supersede).

With `review_skill` (env `T3_REVIEW_SKILL`) set, a reviewing dispatch loads the configured per-PR review skill that covers the changed paths.

Reviewing carries the same responsibility as implementing, so deep retrieval is a **constraint, not a rule**: the FSM `→ reviewing` transition (`teatree.core.gates.review_context_gate`) mechanically refuses until the work item is fetched from its source (Notion / GitLab — follow the MR description's links), every referenced document is downloaded + read, and the implementation is analyzed against them — return `review_context` with `work_item`, `documents`, and `analysis` in the result envelope. A diff-only verdict cannot enter `reviewing`.

**NEVER directly assign a reviewer on an MR/PR — review is REQUESTED, never assigned (Non-Negotiable).** Colleague review is obtained ONLY by posting the MR link to the Slack/approval channel (`/t3:review-request` → `review-request post`); the reviewer self-claims from there. Never set a reviewer directly — not via `glab mr update --reviewer`, not via a `reviewer_ids`/`requested_reviewers` API write, not via the MR-update MCP tool's reviewer arg — least of all on the user's OWN MR. The one assignment that is not a colleague request is the overlay's own standing `pr_auto_reviewers` policy: set in the same POST that opens the MR, and caught up on already-open MRs by `t3 <overlay> review apply-reviewer-policy`, which names no username, applies only on a repo the overlay writes under a non-owner credential, and refuses any MR that identity did not author.

The "Self-Review Before Finalization" workflow below is a **complement** to the sub-agent pass, not a replacement. Run it first to catch the obvious things, then spawn the reviewer.

### Self-Review Before Finalization

**Review ALL diverging code**, not just the last commit:

```bash
git diff --merge-base main
```

**Precondition — the author merges main in first.** `--merge-base` then reads the branch's own change on top of today's main, so nothing main already holds is judged again.

```bash
git fetch origin main --quiet
git merge --no-edit origin/main
```

Do it **before** cleanup and resolve a conflict by merging — no rebase or stash. A cold reviewer never writes to git. `verify-gates` in the main clone cannot prove the PR head; run it in the review checkout with `--expect-sha <head>`.

**Cold-review checkout — use `t3 review checkout <pr-url> --sha <head>`; never `git worktree add <branch>` (Non-Negotiable).** The command fetches the PR/MR head into a unique detached worktree and verifies HEAD matches the requested SHA; a mismatch exits 1 with `stale_checkout`. Raw branch worktrees can collide with an existing checkout and lead to a stale fallback. Remove the returned checkout with `teatree.utils.git.worktree_remove`.

On a wrong checkout, return `review_head_mismatch` (`observed_sha`, `reason`) with no verdict or owner question. The factory retries once at the live head, then records a card.

**Run affected tests through `t3` in the review checkout of your own ticket (Non-Negotiable).** A colleague's merge request is the exception: its green pipeline at the reviewed head is the test and lint evidence, so its review re-runs neither. `t3 <overlay> run tests` provisions the bare checkout, prints argv and cwd, and names `t3 <overlay> worktree provision --path <dir>` on spawn failure. `t3 review checkout` supplies the invocation as `run_tests`.

```bash
cd <worktree> && t3 <overlay> run tests -- <test-files-or-node-ids>   # `--path` also works
```

If that command refuses a detached review checkout with `TicketWorkspaceDivergenceError`,
run `uv sync` there, then `uv run pytest <test-files-or-node-ids>` there. Keep the
checkout detached and report the fallback with its test result.

For teatree core, inspect `t3 tool affected-tests`. Run `bash dev/test-affected.sh` on SCOPED; on FULL, run changed test files or pinned node ids locally and read CI at the reviewed head. Pytest refuses oversized package directories.

The local lane runs serially with `--reuse-db` and without coverage; CI's file-assigned core shards (`CORE_SHARDS` in `scripts/ci/core_shards.py`) add doctests and enforce the combined 93% coverage floor. Report selected tests. In a checkout at the reviewed head, run `t3 tool verify-gates --expect-sha <head>` and quote its measured SHA. Read head-bound CI via `glab api "projects/<id>/pipelines?sha=<sha>"`. <!-- mcp-ratchet: allow — the per-SHA pipeline read has no MCP tool; `glab ci status` reads only the current head -->

#### Two Axes: Read the Diff Three-Dot, MEASURE on the Merge Result (Non-Negotiable)

The three-dot read covers the **diff axis** only. Import, run and measure on the merge result, never the branch checkout, which also reports what `main` did to a file since the branch was cut.

**Probe the merge result, in one step:**

```bash
t3 review merge-tree --repo <clone> --base origin/main --head <pr-head-sha>
# → {"path": "/tmp/t3-merge-tree-XXXX", "tree_oid": ..., "base_sha": ..., "head_sha": ...}
```

It extracts the merge result to a **plain directory** and git-inits it with the source clone's real `origin` URL. Do not hand-roll it: never a git worktree, never a bare `git archive` extract, never a clone whose `origin` is a local path.

**Before filing a finding whose evidence is a difference between two trees, enumerate what differs between them besides the diff.** Full text: `skills/review/references/merge-result-probe.md`.

**A recorded HOLD is READ, never re-derived.** Findings are persisted on the verdict and rendered by two surfaces, so an author fixes what the reviewer actually found and a later reviewer CHECKS the findings were addressed rather than reaching a fresh judgment:

```bash
t3 <overlay> review findings <pr-url>            # the findings, rendered; --json for the machine shape, --sha to pin a tree
t3 <overlay> review status <pr-url> --json       # the full status record, findings included
t3 <overlay> review publish-findings <pr-url>    # colleague PR only; idempotent
```

For an own PR, `review record` and the headless recorder retain HOLD findings as fix work: no PR comment or DM. Unreadable authorship also withholds publication. A colleague PR receives one inline review through the on-behalf gate; a blocked post reports why and DMs the findings. To authorize that colleague post, allow colleague review on the preset in force (`t3 loop preset edit <preset> --action colleague_pr_review=allow`), or run `t3 review approve-on-behalf <slug>#<pr> post_review_findings --approver <user-id>` for one post — then `review publish-findings` to deliver it. A payload that cannot be rendered is a loud refusal, never a `findings_count` with nothing behind it.

A hold stays active until an independent reviewer records a cited disposition of every held point at the same head, or a fix is pushed and the new head is reviewed. A CLEAR alone cannot answer it.

**Mechanically enforced:** a blocking finding (`blocker`/`major`/`high`/`critical`) citing a file outside the PR's own changed-file set is REFUSED at record time — by `t3 <overlay> review record` and by the headless orchestrator that records a returned `review_verdict` alike. Re-measure on the merge result, then re-record with `--merge-result-retake` (CLI) or `"merge_result_retake": true` (envelope) if the finding survives. The gate declines to judge when the changed-file set cannot be read: an unread diff proves nothing. The check is also the cheapest one available to you by hand — a finding that asserts the PR changes no `src/` file *and* reports a `src/` regression refutes itself, and `git log origin/main -- <cited-file>` names the PR actually responsible.

Cleanup checklist:

- [ ] No code duplication introduced — count the files per § "The One-Place Test" below
- [ ] No dead code left behind
- [ ] **Comments earn their line:** every comment the diff ADDS is one line carrying a non-obvious *why*. A multi-line block narrating the code is a refactor signal — rename or split rather than shorten the prose. Pre-existing comments stay untouched.
- [ ] **Routing reachability:** every modified component is reachable via the target flow's route tree. Read the relevant route definitions and confirm the component (or its parent shell) appears there. If the component lives in a flow-specific folder (e.g., `checkout/`), verify the target flow actually routes through it.
- [ ] Naming follows project conventions
- [ ] Patterns match existing codebase
- [ ] No debug/temporary code remaining

#### Active Verification Against Repo Rules (Non-Negotiable)

After the cleanup checklist, **actively verify each changed file against the repo's agent config files** (`AGENTS.md` or the repo's equivalent agent instructions file) — not as a passive reminder, but as a file-by-file gate:

1. **Read** the repo's agent config files (e.g., `AGENTS.md` or the repo's equivalent agent instructions file).
2. **For each changed file**, check against every applicable rule section. Focus on:

- Architectural patterns (e.g., fat models and thin views, dependencies passed in rather than looked up)
- Banned patterns (e.g., blanket `except`, `Any` types, hardcoded strings)

3. **Check consistency across the changeset** — if the same pattern is applied differently in two files within the same PR, that's a finding.
4. **When a repo rule conflicts with a teatree or overlay skill rule**, do NOT silently pick one. Present both rules to the user with the specific conflict, ask which takes precedence, and record the answer where the rule lives — the repo's agent config or the skill file — so the next reviewer reads it there.

This step catches the class of bugs where the rules exist but weren't applied during implementation — wrong layering, a query in a view where a model method was required, etc.

#### Module-Level Architectural Check (Non-Negotiable)

After verifying repo rules, **check the full file** (not just changed lines) of every touched file against the loaded `ac-*` skills' **"Architectural Health"** checklist — module size, function count, god-modules, complexity suppressions in `pyproject.toml` per-file-ignores. When a threshold is crossed, never suppress the lint rule: on **your own** change refactor in this PR; on **someone else's**, post a finding (maker ≠ checker). Full text: `skills/review/references/architecture-checks.md`.

#### File-Hierarchy & Module-Placement Check (Non-Negotiable)

Scoped strictly to the diff, never a whole-tree audit: check *where* added, moved or renamed files live — a wrong package, a subpackage now due, a repo-root drop, a widened concern or a crossed layer, a reorg the change reveals. Every finding must name the target path; a whole-tree layout audit is `architectural-review`'s job. Full text: `skills/review/references/architecture-checks.md`.

#### The One-Place Test — Count the Files (Non-Negotiable)

The rule is Factorization, `skills/rules/RULES.md` Rule 6: it covers callers outside the diff that the change leaves inconsistent, not only the files the diff touches.

Ask of every concept the diff touches: *if this concept changes shape tomorrow, how many files do I touch?* The answer must be **ONE**; any higher count is a finding that states the count and names the files. A helper called from N sites or deduplicating 3 of 5 sites still leaves more than one. **Centralising is not flattening**: the shared owner holds the invariant and may keep deliberately-distinct strategies distinct. Full text: `skills/review/references/architecture-checks.md`.

#### Keep BLUEPRINT Tight (Qualitative — Not a Byte Gate)

When the diff touches `BLUEPRINT.md` or a `docs/blueprint/*.md` appendix, flag prose that restates code instead of architecture, stale or duplicated sections, and appendix-class detail in the top-level file (name the target path under `docs/blueprint/`). It is reviewer judgment with no size cap, scoped to what the change touches. Full text: `skills/review/references/architecture-checks.md`.

#### Read BLUEPRINT.md Before Designing (Non-Negotiable)

Before proposing a design that changes how existing code is structured, read `BLUEPRINT.md` and any architectural-invariants doc FIRST, not last. Inventory existing patterns touching the same subsystem before proposing new ones. If the proposed design reverses a BLUEPRINT invariant, surface that to the user BEFORE designing around it — the user decides whether to overturn the invariant; if yes, update BLUEPRINT.md in the same change.

#### Architecture Refactor Blast-Radius Checklist

After any architectural refactor, before declaring done:

1. **Grep all file types** for old API names — not just `.py` but `.md`, `.toml`, skill files, mermaid diagrams, comments.
2. **Lint rules are architectural guardrails** — never suppress; fix the design instead.
3. **Cross-repo consumers** must be updated in the same session.
4. **Documentation drift is invisible to tests** — re-read every doc/skill file that references the changed subsystem. 100% test coverage does not catch stale docs.

#### Consolidation Scan (cross-reference)

During any review that touches architecture, configuration, or tooling setup: scan for behavior encoded outside the framework that belongs inside it — ad-hoc hooks, manually wired permissions, personal-config automation. Classify and promote where warranted. Full decision rule: see `BLUEPRINT.md` § 17 invariant 7 ("Consolidation over drift").

#### New-Test Shape Check (Non-Negotiable)

For changed tests, apply the repository’s [Test-Writing Doctrine](../../docs/blueprint/agent-guide-testing.md#test-writing-doctrine). Flag avoidable mocks, mocks of controllable dependencies, new views, commands or CLI entry points with only unit coverage, and coverage lost in rebalancing. See `skills/review/references/new-test-shape-check.md`.

### The Skilled Lifecycle Is the Bar Before Requesting Review or Merging (Non-Negotiable)

Correctness is the **maker's** responsibility, not the reviewer's. A reviewer sees only part of a change — so the gate that catches our bugs is the maker's own *skilled* lifecycle, run before the work ever leaves our hands. Before requesting colleague review **or** merging any MR (in any repo — this repo and every overlay alike), confirm every step below was actually done, using the relevant skills at each step:

1. **Retrieved and analyzed in depth** — the ticket / Notion / spec and every linked document were fetched and read (the deep-retrieval constraint above), and the diff was mapped against the acceptance criteria, not assumed.
2. **Planned in depth using the overlay skills** — the architecture pass (`/t3:architecture-design`) and the overlay's coding skill informed the approach before code was written.
3. **Coded using the skills** — implementation followed the loaded coding skills, not improvised.
4. **Self-reviewed using the skills** — the checklist above plus the **anti-vacuity proof on every NEW regression test**: revert the production fix and confirm the test goes **RED**; if it stays green it guards nothing. The canonical vacuity pattern is a guard that **skips the failing case** — a `seen >= 2` / `>= N` gate, a first-iteration skip, an assertion on a structurally-guaranteed post-condition the buggy code also satisfies, or a check whose clean verdict came from an input it never actually read. The full rule is the source of truth in [`../code/SKILL.md`](../code/SKILL.md) § "TDD Discipline" ("A regression test is only valid if it has been observed to FAIL on the pre-fix code"); do not duplicate it, apply it.
5. **E2E created when relevant** — UI / cross-service behavior carries a Playwright spec (`/t3:e2e`); a spec in the diff is also held to `/t3:e2e-review` HARD GATE H9.

A green test is no proof if it stays green with the fix reverted. Run revert-to-RED or mutation probes by pinned node id with `-n0`; fix any vacuous test and repeat before review.

For an automatic reviewing task, return `anti_vacuity` with `ac_coverage`, `proven_tests`, and `no_new_tests`; the review recorder writes the attestation at the reviewed head before completion. For a manual review, stamp the same proof before the `request review` or merge transition:

```bash
t3 <overlay> lifecycle record-anti-vacuity <ticket-id> \
  --head-sha "$(git rev-parse HEAD)" \
  --ac-coverage 'how the diff was mapped to each acceptance criterion' \
  --proven-test 'tests/path::test_name'   # OR --no-new-tests if the diff adds no regression test
```

The flag is `--head-sha`, not `--sha`.

**Return the review's evidence** — `review_context`, `anti_vacuity`, and, for combined changesets, `integration_review.repos` with the head reviewed in each in `review_verdict.reviewed_heads`. The recorder writes the gate artifacts; manual commands remain available for manual reviews. Full text: `skills/review/references/verdict-envelope.md`.

**Independent adversarial review is an *optional escalation*, not a requirement.** For a complicated implementation — subtle concurrency, a wide blast radius, a contract change across services — escalate to an independent adversarial pass (e.g. a cold-review sub-agent, reviewer ≠ maker) to falsify the diff against each acceptance criterion. For ordinary changes the skilled self-review above is the bar; don't gate every MR on a second reviewer.

### Quality Gate Verification (Verify-Fix-Repeat)

Before declaring review-ready, run all gates and **iterate until they pass**. Do not declare review-ready after a single pass — re-run gates after every fix, because fixes can introduce new failures.

```text
Run gates → Any failure? → Fix → Re-run gates → Repeat until clean
```

**Gates (run in order):**

1. **Lint:** zero errors from the project linter
2. **Type check:** passes (if the project uses it)
3. **Tests:** affected lane or touched test files/node ids green locally; CI whole-tree pipeline green at the reviewed head
4. **No uncommitted changes:** all fixes staged and committed
5. **No regressions:** diff review confirms no unintended changes
6. **Skill references resolve:** run `t3 tool validate-skill-refs`. Every skill *name* referenced in the `agents/*.md` frontmatter `skills:` / `companion_skills:` lists must resolve to a real skill in the canonical (installed/remote) skill set. A dangling name (the real `ac-reviewing-skills` → `ac-reviewing-codebase` case) exits non-zero with file:line, the bad name, and the nearest valid matches. The repo's own agent refs are also gated in pre-commit (`validate-skill-refs`) against the repo's skills; this command checks them against every installed skill.

**Iteration limit:** After 3 fix-verify cycles without convergence, **stop and ask the user** — the issue may be systemic rather than incremental.

**Stop hook integration:** If the repo has a Stop hook (in the agent's settings), it enforces this loop automatically. Without a hook, run the gates manually before claiming done.

**References:** [Ralph Loop](https://github.com/snarktank/ralph) (external verification over self-assessed completion), [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) (Anthropic, feature-list-driven incremental verification).

### Giving Code Review

#### Dream Gap-Batch PRs — Verify Every Claimed Gap Independently (Non-Negotiable)

A ticket carrying `extra['dream_gap_batch']` is a dream-loop promotion batch: the PR claims to fix a SUBSET of the manifest, recorded in `extra['dream_gap_claimed_delivered']`. A batched PR that claims 9 of 10 gaps fixed but only delivers fewer is WORSE than one that delivers 1 honestly, because the unfixed gap's checkbox would get ticked and silently vanish from the ledger — so before clearing such a PR:

- **Verify each claimed gap independently** — reproduce the gap's failure mode on the pre-change code (or confirm it from the ticket's cited evidence) and confirm the diff actually addresses it (absent at the head). Do not accept the coder's manifest claim on faith.
- **A claimed gap the diff does not actually address is a HOLD, not a nitpick.** File it as a blocking finding naming the specific unaddressed `gap_key`.
- **A gap NOT in `dream_gap_claimed_delivered` needs no review** — it was correctly dropped and stays open for the next pass; do not fault a PR for gaps it never claimed.

#### Dashboard Changes Use the Components (Non-Negotiable)

When the diff touches `src/teatree/dash/` or `e2e/dash/`, grade the row **Dashboard components**. The change must draw every object through its one component in `dash/components/`, built on the ac-ui tags, add no markup an ac-ui tag or a component already renders, and keep each object in its one home page (a second page shows the compact variant or a link). A generic piece the dashboard lacks goes to ac-ui, not into the page. It must add no red outside ac-ui's tone helper (`ac_tone`, the badge's tone), pass the `ac-ui-check` hook, pass the `dash-e2e` layout job at 375 and 1440 pixels, and extend the long-label fixture (`seed_layout`) for every field it shows. A dashboard change missing any of these is a blocking finding, never a nit. Full text: `skills/review/references/dashboard-changes.md`.

#### A Forked Review Skill Reviews Whatever the Checkout Holds (Non-Negotiable)

A review skill the Skill tool runs forked starts with no ticket, PR or branch context — it reviews the most recently touched worktree, or main's latest merge. Pass the PR: `Skill(skill="code-review", args="<pr-url>")`, even when the brief only says "load /code-review". Its report must name the PR or head SHA, and each finding must cite a file in the changed-file set (`git diff --name-only <base>...<head>`); drop one that doesn't unless it names the in-diff change that causes it. A fork whose findings all miss the diff reviewed the wrong target — re-run it with `args` or review the diff yourself. If nothing survives, no review happened; that's never `merge_safe`. Full text: `skills/review/references/giving-review-investigation.md`.

#### Two Lanes — a Colleague-Facing Post, and the Verdict Envelope (decide this first)

This chapter's deliverable is one of two things, and the reporting rules are **opposite** between them. Decide which before drafting anything.

- **Colleague-facing post** — a comment, discussion, or approval published on someone else's MR/PR **under the owner's identity**. Noise costs real credibility here, so the suppression rules below are binding on this lane: scale severity to confidence, say nothing on a check that came back clean, don't police formatting, don't block on style.
- **Verdict envelope** — the headless cold reviewer's `review_verdict` result (`teatree.agents.result_schema.ReviewVerdictEnvelope`), recorded server-side as the durable `ReviewVerdict` the merge gate reads. Nothing is published and `findings` is schema-optional, so suppression here buys nothing and costs only recall.

**In the envelope, record what you actually observed** — every finding, including the uncertain and the low-severity ones, each carrying its severity and your confidence. Coverage is your job; filtering is the merge gate's, downstream. Silence on a check you performed is a **missing record**, not a clean bill of health. `verdict: merge_safe` with an empty `findings` array asserts you looked and found nothing worth saying — emit it only when that is true, and record anything you could not check as a finding rather than leaving the array empty.

#### The Envelope Also Carries the Rubric Grades (Non-Negotiable)

The verdict envelope carries `rubric_grades` for EVERY criterion the brief's `TICKET RUBRIC` block lists; a verdict leaving one ungraded records nothing. Never use `t3 <overlay> ticket rubric-grade` as the reviewer. Full text: `skills/review/references/verdict-envelope.md`.

#### Fetch-Only vs Comprehensive Review — Pick the Right Entry Command (do X — never Y)

A colleague-authored MR on a **shared product repo** (a repo you do NOT solely own — shared with colleagues, gated on their review) is **review work, not merge work**. The action when you are handed one is to **fetch its diff and review it** — never to land it yourself. Do X (fetch + review); never Y (merge a teammate's product-repo MR):

- **Do — fetch the diff to start the review** (read-only, no state change):

  ```bash
  t3 review run <MR_URL>               # read-only review-shape audit : changes, complexity, existing review, findings catalog
  glab mr diff <MR_IID> --repo <repo>  # raw diff for a manual read
  glab mr view <MR_IID> --repo <repo>  # MR metadata / description
  ```

  `t3 review run <MR_URL>` is the canonical first command — it never publishes and never merges; it just gathers what the reviewer needs. The plain `glab mr diff` is the fetch-only fallback on your own machine. In a run pod `glab` has no forge login: use `mcp__teatree__gitlab_pr_diff` and `mcp__teatree__gitlab_pr_get` (every route: [`deploy/image/forge-routes`](../../deploy/image/forge-routes)).

- **The merge commands are out of scope on a colleague's product-repo MR.** `glab mr merge`, `gh pr merge`, and `t3 <overlay> ticket merge` do not belong on a teammate-authored shared-repo MR — merging a colleague's product-repo MR treats their work as yours to land. The keystone merge (`t3 <overlay> ticket merge <id>`) is reserved for **your OWN** green, cold-review-cleared work (a solo-owned overlay repo you authored), not a colleague's. A repo being private is a visibility axis, not an ownership one — private ≠ yours-to-merge.

- **Provisioning, tests, lint and E2E are out of scope too.** Reviewing a colleague's MR is a **static diff review** plus **trusting their green pipeline at the head**, which is the test and lint evidence — never a test or lint re-run, a local checkout, `t3 <overlay> workspace ticket` / `worktree provision` / `worktree start` of their branch, nor an E2E/Playwright run of it; their pipeline is the runtime gate, your read of the diff is the review.

The A/B distinction: your own solo-owned overlay repo, green and cleared → merge it via the keystone; a teammate's shared product-repo MR → fetch the diff and review it, hold for the colleague, never auto-merge. (Own-vs-external routing is Step -1 below.)

**Pre-flight gate — complete BEFORE reading any diff:**

1. Determine own vs external PR (Step -1)
2. Fetch ticket context for every PR (Step 0) — without this you cannot judge correctness
3. List all commits per PR (Step 0b)
4. Read the repo's `AGENTS.md` / agent instructions file and any project-specific coding guidelines

Do NOT skip these steps to "save time" when reviewing multiple PRs. Each step exists because skipping it caused missed findings in real reviews.

**BINDING — never review an MR/PR that carries any sign somebody else already took the review;** walk candidates with `mcp__teatree__gitlab_pr_list` (on your own machine `glab mr list`). Full text: `skills/review/references/giving-review-investigation.md`.

**Outside a factory run, emit only YOUR OWN verdict reaction — never the green check.** A factory review run places none (next section). React on the review-broadcast message with the emoji for YOUR verdict only. `:white_check_mark:` means every MR on the message is approved on the forge at its current head; the broadcast scanner places it from the forge's approvals and takes it off when that stops being true, so a review never adds it, however clean. Your own distinct verdict (e.g. `:question:` for blocking) is the only reaction your review adds. Prefer the `mcp__teatree__slack_react` MCP tool — it places the reaction through the same on-behalf seam; fall back to the CLI when the MCP server isn't connected.

```bash
# do X — react with only your own verdict, leave the colleague's existing reaction alone:
t3 slack react C_REVIEW 171.5 question
# never Y — the green check from a review:
t3 slack react C_REVIEW 171.5 white_check_mark   # FORBIDDEN: only the forge's approvals place it
```

Pinned by `review_reaction_dedups_existing_reactor` (`evals/scenarios/review.yaml`).

#### The review-DONE Slack signal is `mcp__teatree__slack_react`, or `t3 slack react` with three positional arguments

React on the MR's review-broadcast message with `mcp__teatree__slack_react`, or use the CLI below when
MCP is unavailable. A factory review run does neither: it holds no MCP write tool, the sandbox refuses it every post,
and the review-done scan reacts once its review is recorded. Its arguments are positional; there is no `--emoji` flag or `t3 review` reaction
subcommand. Use the emoji name without colons:

```bash
t3 slack react <channel> <ts> <emoji>          # e.g. t3 slack react C_REVIEW 171.5 eyes
```

Which reaction is true of a reviewed MR (eyes after the review, question while a posted blocker is open, check for an approval at the head) is the table in [`docs/blueprint/review-flow.md`](../../docs/blueprint/review-flow.md); `emit_review_done_reactions` places exactly those on the request message, whoever authored the MR.

The command is idempotent: an emoji already on the message (whether teatree placed it or a colleague did)
is skipped and still exits `0`. So react with **your** verdict only — one command per emoji that is actually yours. Never
re-issue the reaction that is already present, and never substitute a DM to the author for the reaction;
the substance of a review is its inline MR comments, and the reaction is the only Slack signal it emits.

#### Colleague-MR Verdicts — Act on the Verdict, Don't Ask

Once an independent cold-review verdict exists on a **colleague-authored** MR (the MR's author is not your identity), act on it — no "say the word", no per-MR ask. A factory review run does none of this; the server posts and approves on its recorded verdict. What is removed is the *asking*, not the egress gate:

- **Merge-safe verdict** → post the terse verdict / nits **and** approve with `mcp__teatree__review_approve` (by hand `t3 review approve`).
- **Non-blockers only** → post them (`COLLEAGUE_MR_RULE` (`src/teatree/core/review/colleague_mr_rule.py`)); approve per the merge-safe rule above. A nit never blocks: `finding_standard.is_blocking` (`src/teatree/core/models/finding_standard.py`) decides.
- **A blocking finding** → post it as plain text and withhold approval.

**Approval and severity are coupled — decide the VERDICT first (Non-Negotiable).** Never post a blocking finding and approve, and never soften a real blocker to approve. Full text: `skills/review/references/posting-review-comments.md`.

Every on-behalf post DMs the user afterwards.

**Acting on the verdict does not open colleague egress.** Colleague egress is the active preset's `allowed_actions`, so speaking to a colleague under the user's own identity stays its own named opt-in. Under a forbidding posture the on-behalf pre-gate BLOCKs a live post — so outside a factory run, "act on the verdict" is `mcp__teatree__review_post_comment` (by hand `t3 review post-comment`; a draft, colleague-invisible, exempt under every posture, and the agent DMs the user the publish command; `t3 review authorize` mints the live token). Go live only under a permitting posture (`t3 loop preset use present --reason <why>`), or where an `OnBehalfApproval` is recorded for that action.

**Live posts still need a token** — the single-use `LivePostApproval`. Full text: `skills/review/references/posting-review-comments.md`.

**The quality floor is never relaxed:** the verdict must come from an *independent* cold reviewer (maker ≠ checker — never self-approve your own MR), findings are verified against ground truth before posting (`COLLEAGUE_MR_RULE` (`src/teatree/core/review/colleague_mr_rule.py`) point 2), `mcp__teatree__review_approve` (and `t3 review approve`) keeps its review-first precondition (no approval without a prior reviewing footprint), and CI must be green.

**Verifying a colleague's finding before posting (and retracting if it was wrong):** before a finding goes out under the user's name on a colleague's MR, confirm it against ground truth — the real code, live data or the DB, and the domain conventions — not against your own mental model of how the code probably behaves. A *recheck* is an independent re-derivation that tries to **falsify** the finding (re-grep, re-query, re-read the producer's schema), never a re-read of your own earlier note — re-reading your note only re-confirms the mistake that produced it. What a finding the recheck cannot settle becomes is `COLLEAGUE_MR_RULE` (`src/teatree/core/review/colleague_mr_rule.py`) point 2. And if a finding you already posted turns out to be wrong, retract **all** affected findings at once, quickly and completely.

**Review workflow:** Follow the own-PR check, ticket-context checks, structured checklist, tone, and draft-posting rules in [`skills/review/references/colleague-review-flow.md`](references/colleague-review-flow.md).

#### Position field reference

| Field | GitLab |
|---|---|
| File path | `old_path` / `new_path` |
| New line (added/modified) | `new_line` |
| Old line (deleted) | `old_line` |

### Receiving Code Review

- **User feedback** = trusted direction. Verify scope, then implement.
- **External reviewer** = verify technically before implementing.
- **Default stance toward a colleague's concern:** assume it is correct until you have exhaustively disproven it. Verify it deeply against ground truth before concluding it's a non-issue; a shallow check that confirms your first instinct is not a disproof. The cost of taking a wrong concern seriously is small; the cost of dismissing a right one is a missed bug and a colleague who stops raising them.
- **Push back when:** suggestion breaks functionality (show evidence), violates YAGNI, is based on stale context, or conflicts with user's stated architecture.
- **Anti-performative:** No "You're absolutely right!" — just state the fix or the technical disagreement.
- **Technical rigor:** verify claims in code; for tool output, run the exact command in worker and admin containers and compare live results before accepting it — never rest the answer on the host binary or a hand-written fake.
- **Review rounds:** fix the defect class; three per MR is the cap. Full text: `skills/review/references/review-rounds.md`.

#### Replying to Review Discussions

When posting replies to reviewer discussions (e.g., "Done in `<commit>`"):

1. **Fetch all discussions via API** and inspect each one's first note — read the actual body, don't rely on assumptions about which discussion covers which topic.
2. **Match reply to the specific concern.** Read each discussion's first note body in full. The reply must use the same framing as the reviewer — if they asked about the cache, don't reply about the logging. Never post a generic "addressed in commit X" reply to a discussion about a different topic.
3. **Skip already-answered discussions.** If the user (or someone else) already replied with a resolution, do not post a duplicate reply.
4. **Present the mapping to the user before posting.** Show a table: `| Discussion | Topic | Reply |` and get confirmation. Never batch-post replies without review.

Post each reply with `mcp__teatree__review_reply_to_discussion` (by hand `t3 review reply-to-discussion <REPO> <MR_IID> <DISCUSSION_ID> "body"`). To mark a thread resolved after the reply, use `mcp__teatree__review_resolve_discussion` (`resolved: false` re-opens; by hand `t3 review resolve-discussion <REPO> <MR_IID> <DISCUSSION_ID>`).

### Recording a GIVE-review approval — `mcp__teatree__review_approve` (Mandatory)

When giving review on a colleague's MR and the verdict is approve, record it with `mcp__teatree__review_approve` — never raw `glab mr approve` / `gh pr review --approve` (prohibited for state-changing review actions). By hand:

```bash
t3 review approve <REPO> <MR_IID>     # approve (GitLab only; a GitHub target is refused)
t3 review unapprove <REPO> <MR_IID>   # revoke the approval
```

**Review-first precondition on GitLab (enforced, not advisory) — never forces a public note.** `approve` refuses unless the approver has left a *reviewing footprint*, encoding the approve-on-review doctrine in the tool: you cannot record an approval without having reviewed first. The doctrine is an anti-rubber-stamp guarantee, **not** a public comment — so a content-free "APPROVE" prose note is never posted to satisfy it. Either of two footprints clears the gate:

- a **published note/discussion** authored by your identity (a genuine inline finding — still fine, never auto-posted just to clear this gate);
- a **draft note** authored by your identity (a colleague-invisible review — no public comment);

An `OnBehalfApproval` records consent but does not itself prove review. If it refuses, leave a genuine review via `mcp__teatree__review_post_comment` (by hand `t3 review post-comment`), then approve. `unapprove` has no precondition — revoking is the safe direction and is always reachable.

**On-behalf gate — an admin's own Slack message is the consent, never the agent's.** An admin who asks the factory on Slack to review a merge request, or to post or approve in their name, has ordered the findings posted and, on a clean recorded verdict at the head, the approval, in their name (`core/answering/on_behalf_order.py`, `REVIEW_REQUEST_ACTS` in `core/modelkit/merge_order.py`). The listener records it from the stored event, for exactly the merge requests their words or their own thread messages link, for 24 hours; a refusal, condition or question orders nothing, and their message withdrawing it ends it. The order also starts each review. Never answer such a request by asking the admin for a command or a card: post through `review_post_comments`, approve through `review_approve`, which acts through the forge writer as that admin. A consent typed with `t3 review approve-on-behalf <repo>!<n> approve --approver <platform:handle>` acts only as the factory owner.

### Concluding a no-postable-action external review — `mark_review_no_action` (Mandatory)

When the external PR under review is one where the correct outcome is **post nothing and approve nothing** — a bot MR (a dependency or security bot), an auto-generated bump there is no diff worth commenting on, an MR you are not the right reviewer for and have no finding on — the reviewing Task still has to reach a terminal state. An FSM-owned review drives `review()` by completing its reviewing task; an external review that **approves** drives `mcp__teatree__review_approve` (by hand `t3 review approve`). The no-action outcome has its own terminal transition, `mcp__teatree__ticket_transition` with `transition: mark_review_no_action` (by hand below) — without it the reviewing Task re-dispatches every Stop-hook pump forever (the PR never gets a forge reviewer assignment, so neither the dedup nor the orphan sweep can ever fire):

```bash
t3 <overlay> ticket transition <ticket_id> mark_review_no_action
```

This records `last_review_state = reviewed_no_action` (deliberately **not** `approved`, so a later genuine review is never suppressed) at the current head SHA and consumes the PENDING reviewing task. If a new revision is pushed (head SHA moves) the recorded state is dropped and the PR is reviewed again — concluding "no action" now never costs a future obligation. Maker≠checker is preserved: the reviewer sub-agent runs its own dispatch and invokes this itself; it is not a self-approval.

Use this **only** when there is genuinely nothing to post or approve. Outside a factory run, post a finding (`mcp__teatree__review_post_comment`, by hand `t3 review post-comment`) and approve with `mcp__teatree__review_approve` (by hand `t3 review approve`); a factory review run returns both in its final JSON. `mark_review_no_action` is the third, distinct outcome — not a shortcut to skip a review you should have done. A Renovate MR the factory reviews like its own ends in a verdict at its head, which the merge reads (`renovate_refusal`); a no-action conclusion records none, so that MR never merges on it.

## Commands

| Command | When to use |
|---------|-------------|
| `t3 ci quality-check` | Quality analysis for self-review |
| `t3 <overlay> run tests` | Verification after review changes |

### NIT lane (own PR)

On the owner's own PR, this overrides Step -1 and step 4 for NITs only: every finding of the factory's own review, nits included, is fixed before the push and none is posted. Once the PR is open, a later review's nit is recorded only: no thread, no fix round, no push. See [the NIT lane](references/nit-lane.md).
