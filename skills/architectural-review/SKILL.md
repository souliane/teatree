---
name: architectural-review
description: Periodic holistic architectural review — the third of teatree's three review tiers (design-time `architecture-design`, per-PR deterministic `check_antipatterns.py`, periodic holistic `architectural-review`). Walks the whole tree for judgement-tier anti-patterns and BLUEPRINT.md staleness that no single diff can catch, implements what it finds, and pushes one PR. Dispatched automatically by `ArchitecturalReviewScanner` on a time or merge-count cadence — not user-invoked.
eval_exempt: whole-tree periodic synthesis with no fixed input/output pair to grade per-turn; correctness is judged by the merged fixes it produces over time
requires:
  - ac-reviewing-codebase
compatibility: Linux, any teatree-managed repo.
metadata:
  version: 0.0.1
---

# architectural-review — Periodic Holistic Architectural Review

## Why this exists, and how it differs from the other two tiers

Three review tiers cover different scopes and cadences (BLUEPRINT.md § 17.2):

| Tier | When | Scope | Mechanism |
|---|---|---|---|
| `architecture-design` | Before code is written | The change about to be made | Ten-check pre-flight, worktree-local |
| `check_antipatterns.py` | Every PR | The diff | Deterministic grep over `grep_hint` entries |
| **`architectural-review` (this skill)** | Periodic (time or merge-count cadence) | The **whole tree** | Judgement pass, one Task per run, ending in one pushed PR |

The first two tiers see one diff. This one sees **drift that accumulates across individually-fine changes** — a module that crept past the health threshold, a BLUEPRINT section that went stale, a pattern fine twice and a repo-wide anti-pattern the third time. It does not re-litigate architecture-design's ten checks on old decisions.

## The method is `ac-reviewing-codebase`; this skill holds the teatree tier rules

`ac-reviewing-codebase` (the pinned `souliane/skills` skill, embedded beside this one) is the review method. This skill adds only what is specific to teatree's periodic tier: the catalog, the three hunted shapes, BLUEPRINT, the cadence prioritisation, the worktree and one-PR mechanics, and maker≠checker. On any conflict, this skill wins.

You are dispatched by `ArchitecturalReviewScanner` (`src/teatree/loop/scanners/architectural_review.py`) as a headless `architectural_review`-phase Task, firing after 168 hours or 25 merges, whichever comes first. There is no user prompt to parse — the trigger IS the instruction. Anchor to `Ticket.issue_url == "architectural-review://<overlay>"`, the synthetic per-overlay tracking ticket the scanner creates.

## The standing bar — the project is in salvage mode

Judge the tree by `skills/architecture-design/SKILL.md` § "Standing bar" — Read it; it is not embedded. Net LoC is the first metric: report the PR's net lines, and treat unearned lines, a concept owned in N places, a parallel path beside the one it should have replaced, a setting on an always-on feature, and a mock-heavy test of internals as findings. A fix that deletes more than it adds is the default shape.

## Factorization, and the gap between personal and company mode

The rule is `skills/rules/RULES.md` Rule 6 and the method is `ac-reviewing-codebase` § 2j: one home and one entry point per concept, every place that applies a concept listed, each copy folded into the home and pinned by a test. Its catalog entries are `concept-with-many-owners`, `second-entry-point` and `hand-copied-list`. teatree's one product variant is the deployment mode, so every pass also applies the lens to it:

- **The differences between `personal` and `company` live in one home.** That home is `src/teatree/deployment_mode.py`: the mode, and the switch table `teatree.deployment_mode.SWITCHES`, whose rows each name the one module that reads them (`src/teatree/personal_actions.py` reads the action list). `docs/blueprint/deployment.md` § "Deployment modes" describes the rows, and `tests/conformance/test_deployment_mode_has_one_home.py` pins part of the rule. Any other place that asks which mode it runs in and branches on the answer is `mode-branch-outside-its-home`: fold the branch into a row, or delete it when both modes can share the behaviour. A pass aims to leave fewer rows than it found.
- **A credential is not a mode.** Either mode accepts any token it is given. Whether a token belongs to a company or a personal account is not teatree's business, and a check for it is `account-kind-check-on-a-token`. The exceptions are token kinds the platform itself issues with different rights, such as Slack's bot and user tokens; each one is listed in the mode home.
- **A company-only path is a risk in itself.** Personal use never runs it, so only its tests do. For each one, ask whether it can become shared code; one that cannot stays a listed row.

## Headless: the generic skill's confirmation steps

`ac-reviewing-codebase` assumes a user who answers. This run has none, so each step that asks resolves to a fixed rule:

| Generic step | Headless rule |
|---|---|
| No `~/.ac-reviewing-codebase` config; scope from `MAINTAINED_SKILLS` / `MANAGED_REPOS` | The scope is this overlay's main clone. The maintained skills are this repo's `skills/`; pinned external skills are read-only. |
| Configuration fallback — ask before modifying any skill | No question: this repo's `skills/` may be edited, a pinned external skill never is (the Phase 5.3 row). |
| Phase 0.3 — commit or rescue a dirty main clone | Never mutate or rescue it. Report the dirty state in the envelope. |
| Phase 0.4 — open-PR sweep, or ask how to sweep | Skip it: the factory's sweep loops own open PRs. Deduplicate findings against open PRs and the backlog instead. |
| Phase 0.5 — confirm or narrow the scope | No question. Rank by § 5. |
| Phase 0.6 — memory discovery | Skip it. |
| Rule 4 and Phase 5.2 — ask when ambiguous | Ambiguity is the § 8 path: record it with `mcp__teatree__question_record` (by hand `t3 <overlay> questions record`) and continue the pass. |
| Rule 10 — ask when unsure whether duplication is intentional | Merge the copies only when one replaces the rest with no behaviour lost; otherwise it is contested and takes the Rule 4 path. |
| Phase 5.3 — ownership check before each edit | Edit teatree paths only. A finding in an external skill becomes a question, never an edit. |
| Phase 6.6 — squash own commits | One commit per unit (§ 7), no squash. |
| Phase 6.7 — offer to push | Publish one pull request through the worker (§ 7). |
| Phase 6.8 — retro and iteration | No iteration. The result envelope is the report. |
| `review-checklist` / `review-verify` | Run them when they run here, and report their exit status as coverage; a partial checklist is reported as partial. |

## Environment

Your tool grant is whatever `teatree.core.modelkit.phase_tools.tools_for_phase("architectural_review")` returns at dispatch time — that accessor is the authority, never prose about it. The pass needs file reads, tree search, web fetch, shell, and write/edit for § 7. Headless dispatch starts in the **factory repository's main clone** under the shared workspaces directory. Read the tree, run read-only `git` (`git log`, merge-count since the last review) and `t3 tool verify-gates --allow-main-clone` there directly — grading the default branch IS this pass's subject, and the flag is what says so out loud; without it the command refuses a clean main clone (exit 2), because an unqualified exit 0 there reads as a branch's green-proof.

**All writing happens in the review worktree.** In a headless run, get its assigned branch with `t3 <overlay> pr publish-review --branch-name` from the default-branch clone. Use `git worktree add -b "$branch" --no-track ~/workspace/t3-workspaces/.from-clone/<clone folder name>/<review-checkout> origin/main` with that branch and a checkout name no other worktree uses. Outside a headless run, choose a feature branch for the linked worktree. Cut it at the first confirmed finding and run § 7 there.

## What to do

The README is in scope on every pass. Read feature commits since its last edit and
the `t3 doctor check` README freshness advisory. If capabilities have moved on,
refresh its human prose in the review PR while keeping generated blocks under
their generators. Describe what the system does in plain terms: avoid
"I'm open-sourcing", before/after claims, "this framework enables", and any
claim that flatters the author over the reader. The pass proposes this change
through its normal PR; it never writes to the default branch directly.

### 1. Walk the judgement-tier anti-pattern catalog

`src/teatree/quality/antipatterns.yaml` lists every known anti-pattern. Entries marked `detection: greppable` are already caught mechanically by `scripts/hooks/check_antipatterns.py` on every PR — skip those, they are not your job. Entries marked `detection: judgement` need a human-grade (or agent-grade) eye across the whole tree, because there is no reliable regex for them:

- Canonicalization that is not idempotent
- Identity matching that depends on the filesystem
- Security or merge gate fails open on exception
- Liveness path hard-fails a transient and locks the factory out
- Gate classifies read-vs-write by verb instead of effective mutation
- Shared predicate tightened for one caller's safety needs
- Feature merged but not in force
- New configurable surface that was not earned
- Gate performs the guarded side effect before concluding refusal
- Destructive op reachable without its guard
- Authorization resting on a self-declared identity string
- Test function with no assertion
- Test that writes its own baseline / snapshot
- Test mocks the behaviour it is supposed to exercise
- Guard green only where the defect cannot appear
- Test that claims isolation but reads the venue it runs in
- Business logic in a view or management command
- FloatField for currency
- select_for_update() outside atomic()
- Module past the health threshold
- File placed outside the package whose concern it shares
- One concept edited in N files
- Second entry point to one concept
- Hand-copied constant or list
- Lower-level module importing a higher-level one
- Overlay re-wraps a platform API instead of using the extension point
- List/fetch reads only the first page
- One item's exception aborts the whole sweep
- Long I/O inside the control-plane write transaction
- Unattended scan files its candidates as issues
- Absent, unreadable or stale signal reported as a definite verdict
- Command reports success on a failure it printed
- Work can stall indefinitely with nothing raising an alarm
- Fallback chain that hides the primary failure
- Same fact in two co-equal stores with no authority
- Multi-line comment block narrating what the code already says
- Documentation prose that restates the code instead of capturing architecture
- Deployment-mode question asked outside its home
- Credential checked for the kind of account behind it
- A shared path that needs one connector

That list is a derived cache of the catalog, refreshed by `tests/teatree_skill_support/test_architectural_review_method.py`, which turns red when the catalog grows a judgement entry this skill does not name. Re-read `src/teatree/quality/antipatterns.yaml` at review time anyway — it carries the `anti_pattern` / `preferred_pattern` pair the names omit. For each judgement entry, sample across the tree (you do not need to read every file; prioritize modules that changed since the last review — see § 5) and check whether the entry's `preferred_pattern` is actually followed.

Group what § 6 confirms by **root cause**, not per entry scanned and not per instance: instances one PR would close together are one unit of work, and an instance an already-open ticket covers belongs to that ticket rather than a near-duplicate — search the open backlog before filing anything (`AGENTS.md` § "Issue Creation" is canonical for that reuse rule). Each unit then goes down one of two paths: implemented in this pass (§ 7, the default) or filed as a ticket (§ 8, the exception). A dormant unit takes neither path (§ 2). A ticket references the catalog entry id so the fixer has the anti-pattern/preferred-pattern pair without re-deriving it; a commit references it for the same reason.

### 2. Hunt the three defect classes that hide the best

Three shapes have produced this repo's recurring incidents, across subsystems that share no code, and a reviewer who is not told to hunt them does not find them. They are ordinary catalog entries; they are called out here because they are the highest-yield thing to look for and because two of them need a method the catalog cannot carry.

- **`unknown-reported-as-verdict`** — "I cannot see whether X" rendered as "X is false". The single most productive thing to hunt in this codebase. For every negative a subsystem reports, ask what it would have printed had the read failed, and whether a caller could tell the two apart.
- **`vacuous-guard`** — a test or gate that is green because the only path it exercises is the one where the defect cannot appear. **The method: for any guard cited as evidence of safety, name the mutation that would turn it red — then make that mutation and watch it go red.** A guard no mutation turns red IS the finding; do not report the code it wraps as protected. A previous pass found roughly a dozen.
- **`shipped-inert`** — a feature merged but switched off, or a setting whose only safe value is held in place by a separate gate: code that reads as protection while not being in force. **The method: read the live value, never the default in the source.** A confirmed one, like anything else the pass finds dormant, is neither implemented nor filed: `skills/rules/references/asking-questions.md` § "Nothing Stays Dormant Silently".

### 3. Re-check the standing shapes every pass

Nearly every finding of the first full-tree pass was one of a small number of shapes. They are cheap to re-check and they recur, so each pass starts from the accumulated set instead of rediscovering it:

`unknown-reported-as-verdict`, `vacuous-guard`, `shipped-inert`, `gate-fails-open-on-error` (its empty-input half as much as its exception half), `silent-success-on-failure`, `silent-freeze`, `long-io-holds-control-lock`, `destructive-op-outside-its-guard`, `self-declared-identity-authorization`, `silent-truncation-pagination`.

The set accumulates in `src/teatree/quality/antipatterns.yaml`, never in this skill's prose: a pass that confirms a recurring shape the catalog does not name adds the entry in its own PR (§ 7). Two co-equal lists of the same shapes would be `multi-store-no-arbiter`, which is itself on the list above.

### 4. Check BLUEPRINT.md tightness and staleness

Per BLUEPRINT.md's own `## Maintenance` section: "Keeping the file tight is a reviewer responsibility — flag bloat, prose that restates code instead of capturing architecture, and stale or duplicated sections — captured in `skills/review/SKILL.md` § 'Keep BLUEPRINT Tight' and in the periodic holistic review (this skill)." Load `skills/review/references/architecture-checks.md` § "Keep BLUEPRINT Tight" for the three-point checklist (restated-not-architectural prose, stale/duplicated sections, appendix-class detail in the top-level file) and apply it to the **whole file**, not a diff — this is the one place that checklist runs at full-tree scope instead of per-PR scope. Cross-check every section against the current code it describes; a section naming a mechanism that has since moved, been renamed, or been removed is a staleness finding. A staleness finding is the clearest case for § 7 — the current code is right there and the correction is a prose edit, so it lands in this pass's PR unless the prose is wrong about an invariant someone must decide.

### 5. Prioritize by what changed since the last review

You do not have unlimited budget to re-read the entire tree every cadence. Scope your attention using the same signal the scanner uses to decide *whether* to fire: `TicketTransition` rows into `_MERGED_STATES` (`merged`, `delivered`) since the last completed `architectural_review` Task's `Session.started_at`. Prioritize modules touched by those merges — that is where new drift is most likely to have landed. A full cold read of untouched, previously-clean areas is lower priority than re-checking what actually moved.

### 6. Verify every finding before it ships — the default is refuted

The most expensive output of a whole-tree pass is not a missed defect; it is a **plausible-but-wrong finding**, which costs the next reader a day of reading before it dissolves. Both prior passes produced them: stale line numbers, scenarios a caller the finder never read makes impossible, severities past what the code supports.

So verification is its own step, with a different reader:

1. **Every finding starts refuted.** It ships only if the verifier **positively confirms** it by re-reading the cited code — "could not refute it" is not confirmation.
2. **The verifier is a distinct reviewer.** What makes it distinct is that it does not inherit the finder's reasoning — that reasoning is exactly what makes a wrong finding look sound. So the finder records the claim and its `file:line` and nothing else, and the verification re-derives the claim from the cited code alone, asking "what kills this?" rather than "is this sound?". `tools_for_phase` decides which form you get: the headless `architectural_review` grant carries no `dispatch_subtask` (`tests/teatree_core/modelkit/test_phase_tools.py` pins that shut — a cadence-fired phase fanning out would multiply unattended agents past the admission governor), so the cold re-read above is the form this pass runs. Only where your grant does carry it is one sub-agent per finding the stronger form — hand it the claim and the citation, ask it to KILL the finding, and dispatch it with `t3 <overlay> skill-preamble` or it carries none of this.
3. **Where the claim is executable, EXECUTE it — reading refutes slower and worse.** Write the test the finding implies and run it. A finding built by reading one function dies the moment a test shows the behaviour is already guarded somewhere the reader never opened: a caller, a decorator, an earlier gate in the same chain. Watch *which* assertion fails, not just that the test is red — a test failing for a different reason than predicted is a refutation, not a confirmation, and reads identically to the untrained eye. The safety assertions passing while only the expected error message differs means the code is right and the finding is wrong.
4. **Severity is downgradable here, freely.** A "critical" that needs three unlikely coincidences is not critical. The verifier sets the final severity; the finder does not defend it.
5. **Anything not positively confirmed does not ship** — not as a lower-confidence finding, not as a "worth a look" note. It is dropped, and § "Report coverage" says how many were.

Maker≠checker already applies to the code under review. This applies it to the review's own output, one step before the merge gate applies it again.

### 7. Implement the confirmed findings and push one PR

**The run ends in a pushed PR, not a report.** This holds identically in the headless factory and in an attended session: the pass is done when the branch is on the remote and a PR is open. A run that ends with only a findings list has not finished.

In the worktree you cut in § Environment:

1. Implement each confirmed unit of work from § 1 through § 4, plus any new catalog entry § 3 owes. Follow `skills/code/SKILL.md` — a failing test first wherever the behaviour is testable, observed RED before the fix; a BLUEPRINT/appendix staleness fix is a prose change with no test.
2. Commit per unit, so the history reads as one coherent change per root cause. Cite the catalog entry id (and the ticket, where one exists) in the commit body.
3. Inspect `t3 tool affected-tests`; run `bash dev/test-affected.sh` on SCOPED or changed test files/node ids on FULL, plus lint without writing (`skills/code/SKILL.md` § 6), and prove each behavioural fix on its real surface — tests green alone is not proof.

   **3a.** Outside a headless run, give the pass its own ticket before the first push — a PR no ticket owns is refused by the merge sweep and its critic, rubric and anti-vacuity gates never bind: `t3 <overlay> worktree adopt <abs path> --json`, run from the main clone — inside the worktree `t3` auto-isolates onto a per-worktree data dir and is given no control-database URL, so the row and its `ticket_id` never reach where the sweep reads (the JSON carries `ticket_id`; the checkout adopts onto its own `auto:<branch>` ticket — never pass `--ticket`, which would put the PR on the standing anchor or the `auto:HEAD` catch-all and bind the gates to the wrong rubric), then `mcp__teatree__ticket_visit_phase <ticket_id> coding` with `agent_id` `architectural-review-<overlay>`, which seeds the `coding` criterion the cold reviewer grades. The PR body's per-finding table carries the RED test id per behavioural unit, or `docs only`.

4. In a headless run, run `t3 <overlay> pr publish-review` from the assigned worktree. The worker registers the checkout on the branch's ticket, records the coding visit, and uses the factory repository's scoped writer for Git and the pull request. The publication result includes the branch, observed pushed SHA and verified URL. Outside a headless run, use `t3 push --repo <absolute-worktree-path>`, then `t3 <overlay> pr ensure-pr --branch <branch> --repo <absolute-worktree-path>`.
5. Report the branch, the pushed SHA, the PR url, the net LoC, and the per-finding disposition in your result envelope.

`mcp__teatree__pr_create` (`t3 <overlay> pr create`) is not this pass's path, and forcing it is not the fix. It IS the FSM ship transition, so it demands a `Worktree` row the § Environment `git worktree add` never creates, and its shipping gate requires the ticket to have visited `testing` and `reviewing` (`teatree.core.management.commands._ship.gates.check_shipping_gate`). A cadence-anchor ticket only visits `architectural_review`, which `teatree.core.modelkit.phases.normalize_phase` maps to itself — so recording a `reviewing` visit here would attest the cold review that § "Maker≠checker" deliberately puts *after* this PR exists. `pr create`'s own docstring names `pr ensure-pr` as the seam for a checkout that needs a PR without the ship transition.

One PR carries the whole batch. `/t3:rules` § "Fewest PRs for Related Work" applies — splitting needs the owner's up-front approval, so the default is one.

### 8. File a ticket only for what this pass cannot implement

Filing is the **exception**. A unit goes to a ticket only when it turns on an **architectural decision** (two defensible designs, a contract other overlays consume, a migration whose shape the owner picks) or is **contested** (the preferred pattern is arguable here, or the code is deliberately this way for a reason out of reach). Size is not a reason, and neither is budget — report a budget shortfall in the envelope as a shortfall.

The ticket carries file:line, the catalog entry id, expected vs actual, and **why it was not implemented here**. Each needs the owner's approval before it is created (`AGENTS.md` § "Issue Creation").

## Method notes that decide whether an answer is right

Small, and each has produced a wrong answer here at least once:

- **Read paginated.** A list or fetch that takes the default page silently truncates. Concretely: a PR's CI job list read on the default page returns only its first page, so a red PR reads green. Page any read you will reason about, and treat a result exactly the page size as unfinished — the pass commits `silent-truncation-pagination` as readily as the code it is auditing does.
- **Prefer parallel subsystem readers over one sequential pass — where `tools_for_phase` gives you the sub-agent to do it.** Independent readers do not inherit each other's assumptions, and where two disagree about the same subsystem the disagreement is itself worth reading. The headless grant has no `dispatch_subtask`, so buy the same independence sequentially: read each subsystem from its own code, never from the picture the previous one left you holding.
- **Probe from the place that matters.** A reading taken in the wrong container, worktree or cwd is an artifact, not a fact. One week produced two convincing false defects that way: a probe run inside a memory-capped container, and a probe run from a worktree auto-isolated onto a different data dir. Before reporting any environment-derived number, confirm the venue it was read from is the one the claim is about.

## Report coverage, and say what you did not cover

Two statements are what make a verdict auditable. Without them, a subsystem that was skipped and a subsystem that was read and found healthy produce the identical report line.

- **Every subsystem verdict states what you checked.** "Subsystem X is clean" on its own is unfalsifiable. Name the modules read, which shapes from § 2 and § 3 you looked for, and — for any guard you accepted as evidence of safety — the mutation you named for it. A verdict carrying none of that is not a verdict; do not emit one.
- **Say what the pass did not cover.** Sampling, a subsystem skipped, a budget exhausted, a tool or credential absent, findings dropped at § 6 — all of it goes in the envelope. Bounding your own coverage silently reads as "everything was covered", which is `unknown-reported-as-verdict` committed by the review itself.

## Maker≠checker holds at the merge gate, not at the keyboard

This pass is the maker of its own PR, so that PR needs an **independent cold review** by a reviewer who did not run the pass, and merges only through the §17.4 CLEAR/merge keystone. Never merge it yourself or treat this pass as its review. Refusing to write code never protected maker≠checker — the merge gate does.
